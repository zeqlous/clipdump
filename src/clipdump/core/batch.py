"""Run the whole pipeline over a library: scan -> encode -> verify -> commit -> report.

UI-free. Callers observe a run through optional `BatchHooks` callbacks, and get a
`BatchResult` back. One file failing never stops the batch; Ctrl+C ends it cleanly.

An existing output counts as done only if its mtime matches the source's and so does its
duration. Any other existing file is a conflict, which is reported and left untouched.

An optional vault (see `vault.py`) caches probes, remembers files whose output came out
larger, and logs outcomes. It is never asked whether a file is done: that is always the
final output file existing on disk. Any vault error turns the vault off for the rest of the
run, which then behaves exactly as it would with no vault.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from clipdump.core.cancel import Cancelled, CancelToken, check
from clipdump.core.encoder import (
    EncodeError,
    EncodeOptions,
    Progress,
    cfr_rate,
    commit_output,
    discard_partial,
    encode,
    partial_path,
)
from clipdump.core.lock import output_lock
from clipdump.core.outputs import OutputExistsError
from clipdump.core.presets import estimate_output_size, skip_reason
from clipdump.core.probe import MediaInfo, ProbeError, parse_probe_output, run_ffprobe
from clipdump.core.quarantine import QuarantineError, replacements, taken
from clipdump.core.scan import SkippedLink, VideoFile, output_path, scan_layout
from clipdump.core.sources import Kind, Layout, Scope, SourcesError, resolve_scope, save_layout
from clipdump.core.vault import (
    Fingerprint,
    GameSnapshot,
    Outcome,
    Vault,
    VaultError,
    fingerprint,
    path_key,
    settings_key,
)
from clipdump.core.verify import VerifyOptions, check_duration, verify_output
from clipdump.core.volume import timestamp_tolerance_ns


class BatchError(Exception):
    """The batch could not start (for example, output and source directories are the same)."""


class Status(StrEnum):
    COMPRESSED = "compressed"  # encoded, verified, committed
    SKIPPED = "skipped"  # skip-smart: already efficient, left alone
    RESUMED = "resumed"  # a verified output already exists
    CONFLICT = "conflict"  # a different file is where the output goes: left untouched
    LARGER = "larger"  # output was bigger than the source: discarded, original kept
    LARGER_KNOWN = "larger-known"  # the vault remembers LARGER for this file and settings
    FAILED = "failed"  # see `detail`; the source is untouched
    PLANNED = "planned"  # dry run: would be compressed


# Outcomes worth a ledger entry: something was actually attempted. Skips are recomputed
# cheaply from the (cached) probe, and RESUMED/LARGER_KNOWN did no work.
_RECORDED = frozenset({Status.COMPRESSED, Status.LARGER, Status.FAILED})


@dataclass(frozen=True, slots=True)
class BatchOptions:
    encode: EncodeOptions
    verify: VerifyOptions = field(default_factory=VerifyOptions)
    dry_run: bool = False
    retry_larger: bool = False  # ignore the vault's memory of "output was larger"


@dataclass(frozen=True, slots=True)
class FileResult:
    video: VideoFile
    status: Status
    detail: str = ""
    output: Path | None = None
    # Real size when COMPRESSED/RESUMED/LARGER, an estimate when PLANNED.
    output_bytes: int | None = None
    elapsed: float = 0.0
    ssim_scores: tuple[float, ...] = ()  # when verification got as far as measuring SSIM
    # For a file that clipdump put in place of its original: the size that original had.
    replaced_original_bytes: int | None = None

    @property
    def saved_bytes(self) -> int:
        """Bytes saved (estimated for PLANNED). Zero for anything that left the file as-is."""
        if self.status in (Status.COMPRESSED, Status.PLANNED) and self.output_bytes is not None:
            return self.video.size_bytes - self.output_bytes
        return 0


@dataclass(slots=True)
class BatchResult:
    dry_run: bool
    results: list[FileResult] = field(default_factory=list)
    interrupted: bool = False
    vault_warning: str | None = None  # set if the vault failed and was turned off mid-run
    links: list[SkippedLink] = field(default_factory=list[SkippedLink])  # not looked into

    def count(self, status: Status) -> int:
        return sum(1 for r in self.results if r.status is status)

    @property
    def failures(self) -> list[FileResult]:
        return [r for r in self.results if r.status is Status.FAILED]

    @property
    def conflicts(self) -> list[FileResult]:
        return [r for r in self.results if r.status is Status.CONFLICT]

    @property
    def saved_bytes(self) -> int:
        return sum(r.saved_bytes for r in self.results)

    @property
    def processed_bytes(self) -> int:
        """Total source size of the files that were (or would be) compressed."""
        wanted = (Status.COMPRESSED, Status.PLANNED)
        return sum(r.video.size_bytes for r in self.results if r.status in wanted)


@dataclass(slots=True)
class BatchHooks:
    """Optional callbacks so a UI can follow along, and an optional cancel token so it can
    stop the run like Ctrl+C does (see `cancel.py`). All default to doing nothing."""

    on_file: Callable[[int, int, VideoFile], None] | None = None  # (index, total, file) starts
    on_encode: Callable[[VideoFile, MediaInfo], None] | None = None  # probed; encoding begins
    on_progress: Callable[[Progress], None] | None = None  # ffmpeg progress snapshots
    on_verify: Callable[[VideoFile], None] | None = None  # encode done; verifying
    on_result: Callable[[FileResult], None] | None = None  # file finished
    cancel: CancelToken | None = None


def _megabytes(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


class VaultSession:
    """A run's guarded link to the vault.

    Every vault call goes through `call`. The first database or disk error records a warning
    and drops the vault for the rest of the run, so a broken vault can slow a run down (no
    cache, no memory) but never fail a file or stop the batch.
    """

    def __init__(self, vault: Vault | None, *, dry_run: bool) -> None:
        self._vault = vault
        self._dry_run = dry_run
        self.warning: str | None = None
        self.run_id: int | None = None

    @property
    def writable(self) -> bool:
        """Dry runs never write, even when handed a writable vault."""
        return self._vault is not None and not self._vault.readonly and not self._dry_run

    def call[T](self, action: Callable[[Vault], T]) -> T | None:
        if self._vault is None:
            return None
        try:
            return action(self._vault)
        except (sqlite3.Error, VaultError, OSError) as exc:
            self.warning = f"vault turned off for the rest of this run: {exc}"
            self._vault = None
            return None

    def write(self, action: Callable[[Vault], object]) -> None:
        if self.writable:
            self.call(action)


def _probe(path: Path, fp: Fingerprint, session: VaultSession, ffprobe: str) -> MediaInfo:
    """Probe through the vault's cache. Raises ProbeError like `probe.probe` does."""
    cached = session.call(lambda v: v.cached_probe(fp))
    if cached is not None:
        try:
            return parse_probe_output(cached, path)
        except ProbeError:
            pass  # an unusable cache entry: probe again and overwrite it
    data = run_ffprobe(path, ffprobe=ffprobe)
    info = parse_probe_output(data, path)  # only cache probes that parse
    session.write(lambda v: v.store_probe(fp, data))
    return info


def _larger_detail(when: str, preset: str, encoder: str) -> str:
    return f"output was not smaller last time ({when}, {preset}/{encoder}); kept the original"


def _conflict(video: VideoFile, final: Path, why: str) -> FileResult:
    detail = (
        f"{final} already exists but {why}. Nothing was changed; "
        "move or delete that file to compress this one."
    )
    return FileResult(video, Status.CONFLICT, detail)


def _check_existing(
    video: VideoFile,
    fp: Fingerprint,
    final: Path,
    tolerance: float,
    session: VaultSession,
    ffprobe: str,
    source: MediaInfo | None = None,
) -> FileResult:
    """Is the file already at `final` this source's output? RESUMED or CONFLICT (or FAILED
    if the source itself can't be read). Never modifies anything.

    `commit_output` gives every output its source's mtime, so a different mtime means another
    source's output or a source edited since. Duration guards against equal mtimes.
    """
    stat = final.stat()
    # mtime first: it is cheap, and a mismatch needs no ffprobe at all.
    if abs(stat.st_mtime_ns - video.mtime_ns) > timestamp_tolerance_ns(final):
        return _conflict(video, final, "its modified time does not match the source's")
    try:
        source = source or _probe(video.path, fp, session, ffprobe)
    except ProbeError as exc:
        return FileResult(video, Status.FAILED, str(exc))
    output_fp = Fingerprint(path_key(final), stat.st_size, stat.st_mtime_ns)
    try:
        output = _probe(final, output_fp, session, ffprobe)
    except ProbeError:
        return _conflict(video, final, "it cannot be read as a video")
    check = check_duration(source.duration, output.duration, tolerance)
    if not check.passed:
        return _conflict(video, final, f"its length differs ({check.detail})")
    return FileResult(
        video,
        Status.RESUMED,
        "verified output already exists",
        output=final,
        output_bytes=stat.st_size,
    )


def existing_output(
    video: VideoFile,
    out_dir: Path,
    *,
    source: MediaInfo | None = None,
    duration_tolerance: float = 0.5,
    ffprobe: str = "ffprobe",
) -> FileResult | None:
    """The resume check on its own, for UIs: None if `video` has no output yet, else RESUMED
    (a verified output exists), CONFLICT (another file is in the way) or FAILED (the source
    can't be read). Exactly the check `process_file` makes; reads only, changes nothing.

    `source` is what a probe of the clip as it is now found, if the caller has it. The copy is
    always probed afresh."""
    if video.problem:
        return FileResult(video, Status.CONFLICT, video.problem)
    final = output_path(video, Path(out_dir).resolve())
    if not final.exists():
        return None
    session = VaultSession(None, dry_run=True)
    fp = fingerprint(video)
    return _check_existing(video, fp, final, duration_tolerance, session, ffprobe, source)


def process_file(
    video: VideoFile,
    out_dir: Path,
    options: BatchOptions,
    hooks: BatchHooks | None = None,
    *,
    session: VaultSession | None = None,
    replaced: Mapping[str, int] | None = None,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> FileResult:
    """Handle one file end to end. Ctrl+C and Cancelled propagate (after the partial is
    removed).

    `replaced` holds the files that `clipdump replace` put in place of their originals, by path
    key, with the size of the original: those are compressed already and never re-encoded.
    """
    hooks = hooks or BatchHooks()
    session = session or VaultSession(None, dry_run=options.dry_run)
    fp = fingerprint(video)
    if replaced is not None and fp.path_key in replaced:
        detail = "replaced by clipdump (original in quarantine)"
        original = replaced[fp.path_key]
        return FileResult(video, Status.SKIPPED, detail, replaced_original_bytes=original)
    # An excluded clip that has its copy already still counts as done, below.
    if video.excluded and (video.problem or not output_path(video, out_dir).exists()):
        return FileResult(video, Status.SKIPPED, video.excluded)

    if video.problem:  # another clip has, or wants, its output path (invariant 13)
        return FileResult(video, Status.CONFLICT, video.problem)

    # Whether a file is done is read from the filesystem on purpose: the vault is never asked
    # (it only caches the probes this check needs).
    final = output_path(video, out_dir)
    if final.exists():
        tolerance = options.verify.duration_tolerance
        return _check_existing(video, fp, final, tolerance, session, ffprobe)

    # Checked before probing: a remembered "larger" needs no probe and no encode.
    enc = options.encode
    if not options.retry_larger:
        key = settings_key(enc.preset, enc.encoder, enc.audio)
        record = session.call(lambda v: v.larger_before(fp, key))
        if record is not None:
            when = record.recorded_at.astimezone().strftime("%Y-%m-%d")
            detail = _larger_detail(when, record.preset, record.encoder)
            return FileResult(video, Status.LARGER_KNOWN, detail)

    try:
        info = _probe(video.path, fp, session, ffprobe)
    except ProbeError as exc:
        return FileResult(video, Status.FAILED, str(exc))

    reason = skip_reason(info, options.encode.preset)
    if reason is not None:
        return FileResult(video, Status.SKIPPED, reason)

    if options.dry_run:
        estimate = estimate_output_size(info, options.encode.preset)
        return FileResult(video, Status.PLANNED, "estimated", output=final, output_bytes=estimate)

    check(hooks.cancel)
    if hooks.on_encode is not None:
        hooks.on_encode(video, info)

    started = time.monotonic()
    partial = partial_path(final)
    # Decided once and handed to both encode and verify, so they always agree on it.
    cfr = cfr_rate(info, options.encode.encoder)
    try:
        encoded = encode(
            video.path,
            final,
            options.encode,
            on_progress=hooks.on_progress,
            ffmpeg=ffmpeg,
            cfr=cfr,
            cancel=hooks.cancel,
        )

        if encoded.size_bytes >= video.size_bytes:
            discard_partial(partial)
            detail = (
                f"output {_megabytes(encoded.size_bytes)} is not smaller than "
                f"source {_megabytes(video.size_bytes)}; kept the original"
            )
            return FileResult(
                video,
                Status.LARGER,
                detail,
                output_bytes=encoded.size_bytes,
                elapsed=time.monotonic() - started,
            )

        if hooks.on_verify is not None:
            hooks.on_verify(video)
        report = verify_output(
            info,
            encoded.partial,
            options.verify,
            audio=options.encode.audio,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            cfr_rate=cfr,
            cancel=hooks.cancel,
        )
        if not report.passed:
            discard_partial(partial)
            detail = f"verification failed: {report.summary()}"
            return FileResult(
                video,
                Status.FAILED,
                detail,
                elapsed=time.monotonic() - started,
                ssim_scores=report.ssim_scores,  # logged: useful when calibrating presets
            )

        # The commit stamps the source's *current* mtime, so a source that changed while we
        # worked would make an output of the old content look up to date.
        current = video.path.stat()
        if (current.st_size, current.st_mtime_ns) != (video.size_bytes, video.mtime_ns):
            discard_partial(partial)
            detail = "the source changed while it was being compressed; run again"
            return FileResult(video, Status.FAILED, detail, elapsed=time.monotonic() - started)
        try:
            # The commit itself refuses an existing file. Checking `final.exists()` first would
            # leave a moment in which a file that appears could be overwritten.
            commit_output(encoded.partial, final, video.path)
        except OutputExistsError:
            discard_partial(partial)
            return _conflict(video, final, "it appeared while this file was being compressed")
    except EncodeError as exc:
        return FileResult(video, Status.FAILED, str(exc), elapsed=time.monotonic() - started)
    except BaseException:  # includes Ctrl+C/Cancelled: never leave a partial, then re-raise
        discard_partial(partial)
        raise

    return FileResult(
        video,
        Status.COMPRESSED,
        output=final,
        output_bytes=final.stat().st_size,
        elapsed=time.monotonic() - started,
        ssim_scores=report.ssim_scores,
    )


def snapshot_rows(result: BatchResult) -> list[GameSnapshot]:
    """Per-game storage from a run's results, in the order games first appear.

    Built from what the run saw on disk (RESUMED counts as compressed, with the real size of
    its output), so a snapshot is correct even if the vault was deleted before the run.
    """
    grouped: dict[Path, list[FileResult]] = {}
    for r in result.results:
        grouped.setdefault(r.video.game_folder, []).append(r)

    rows: list[GameSnapshot] = []
    for folder, items in grouped.items():
        swapped = [r for r in items if r.replaced_original_bytes is not None]
        done = [r for r in items if r.status in (Status.COMPRESSED, Status.RESUMED)]
        rows.append(
            GameSnapshot(
                game=items[0].video.game,
                files=len(items),
                source_bytes=sum(r.video.size_bytes for r in items),
                compressed_files=len(done),
                compressed_source_bytes=sum(r.video.size_bytes for r in done),
                output_bytes=sum(r.output_bytes or 0 for r in done),
                skipped=sum(1 for r in items if r.status is Status.SKIPPED) - len(swapped),
                larger=sum(1 for r in items if r.status in (Status.LARGER, Status.LARGER_KNOWN)),
                failed=sum(1 for r in items if r.status in (Status.FAILED, Status.CONFLICT)),
                replaced_files=len(swapped),
                replaced_source_bytes=sum(r.replaced_original_bytes or 0 for r in swapped),
                replaced_bytes=sum(r.video.size_bytes for r in swapped),
                folder=str(folder),
            )
        )
    return rows


def _outcome(result: FileResult, options: BatchOptions) -> Outcome:
    enc = options.encode
    return Outcome(
        fingerprint=fingerprint(result.video),
        game=result.video.game,
        relative=result.video.relative.as_posix(),
        status=result.status.value,
        preset=enc.preset.name,
        encoder=enc.encoder.value,
        settings_key=settings_key(enc.preset, enc.encoder, enc.audio),
        detail=result.detail,
        output_path=str(result.output) if result.output is not None else None,
        output_bytes=result.output_bytes,
        ssim_scores=result.ssim_scores,
        elapsed=result.elapsed,
        source_path=result.video.path,
        game_folder=result.video.game_folder,
    )


def check_scope(
    out_dir: Path | str,
    targets: Path | str | Iterable[Path | str] | None = None,
    kind: Kind | None = None,
) -> Scope:
    """Work out what a run would cover (see `sources.resolve_scope`), writing nothing.

    Public so a caller can check *before* creating anything under `out_dir` (such as the
    vault), which would otherwise land inside a source folder.
    """
    try:
        return resolve_scope(out_dir, targets, kind=kind)
    except SourcesError as exc:
        raise BatchError(str(exc)) from exc


def run_batch(
    targets: Path | str | Iterable[Path | str] | None,
    out_dir: Path | str,
    options: BatchOptions,
    hooks: BatchHooks | None = None,
    *,
    vault: Vault | None = None,
    kind: Kind | None = None,
    only: Collection[Path] | None = None,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> BatchResult:
    """Compress the clips of `targets` (files and folders; None: every source folder) into
    `out_dir`, each at `<out>/<its game>/<path inside the game folder>`.

    A failure in one file is recorded and the run continues. Ctrl+C (or cancelling
    `hooks.cancel`) stops the run and returns what was done so far with `interrupted=True`.

    A target that no source folder contains yet is added to the output folder's list, as `kind`
    or as what it looks like (see `sources.py`). Where a clip goes does not depend on how it
    was reached, so neither `targets` nor `only` (a further limit to these files and folders)
    changes an output path.

    With a `vault`, probes are cached, outcomes are logged, files that came out larger last
    time (same file, same settings) are not retried unless `options.retry_larger`, and a
    complete run stores a storage snapshot of every game it saw all clips of. The caller owns
    the vault (opens and closes it); a dry run only reads from it.

    A real run holds the output folder's lock (see `lock.py`): raises LockError, with nothing
    written, if another run is using that folder.
    """
    hooks = hooks or BatchHooks()
    if targets is not None and not isinstance(targets, str | Path):
        targets = list(targets)
    # Absolute from here on: output paths end up in the vault and the quarantine manifest,
    # which are read later from whatever folder the user happens to be in.
    out = Path(out_dir).resolve()
    check_scope(out, targets, kind)  # before the lock creates anything under a bad output folder

    # A dry run only reads, so it may run next to anything.
    with nullcontext() if options.dry_run else output_lock(out, "compress"):
        scope = check_scope(out, targets, kind)  # again: now nobody else can change the list
        layout = scope.layout
        try:
            entries = replacements(layout.quarantine_homes())
        except QuarantineError as exc:
            raise BatchError(str(exc)) from exc
        links: list[SkippedLink] = []
        kept = taken(layout, entries.values())
        files = scan_layout(layout, scope.targets, taken=kept, on_link=links.append)
        if only is not None:
            files = select_files(files, only, layout)
        replaced = {key: e.original_bytes for key, e in entries.items()}
        if files and not options.dry_run:
            # On record before the first file is written, so these games keep their names.
            named = layout.with_recorded(dict.fromkeys(v.game_folder for v in files))
            if scope.added or named != layout:
                try:
                    save_layout(named)
                except SourcesError as exc:
                    raise BatchError(str(exc)) from exc
        result = BatchResult(dry_run=options.dry_run, links=links)
        session = VaultSession(vault, dry_run=options.dry_run)
        complete: set[Path] = set()
        if session.writable:
            complete = complete_games(files, scan_layout(layout))
            enc = options.encode
            session.run_id = session.call(
                lambda v: v.start_run(
                    out_dir=out,
                    preset=enc.preset.name,
                    encoder=enc.encoder.value,
                    audio=enc.audio,
                )
            )

        try:
            for index, video in enumerate(files, start=1):
                check(hooks.cancel)
                if hooks.on_file is not None:
                    hooks.on_file(index, len(files), video)
                try:
                    file_result = process_file(
                        video,
                        out,
                        options,
                        hooks,
                        session=session,
                        replaced=replaced,
                        ffmpeg=ffmpeg,
                        ffprobe=ffprobe,
                    )
                except Exception as exc:  # a bug or odd I/O error in one file must not end the run
                    file_result = FileResult(video, Status.FAILED, f"{type(exc).__name__}: {exc}")
                result.results.append(file_result)
                # Logged only once the file is finished (for COMPRESSED: after the commit).
                _record(session, file_result, options)
                if hooks.on_result is not None:
                    hooks.on_result(file_result)
        except (KeyboardInterrupt, Cancelled):
            result.interrupted = True

        _finish_run(session, result, complete)
        result.vault_warning = session.warning
        return result


def complete_games(files: Iterable[VideoFile], everything: Iterable[VideoFile]) -> set[Path]:
    """The game folders whose clips are all in `files`. Only these may get a snapshot: a run
    on part of a game would record a misleadingly small size for it."""
    chosen = {v.path for v in files}
    touched = {v.game_folder for v in files}
    return touched - {v.game_folder for v in everything if v.path not in chosen}


def select_files(files: list[VideoFile], only: Collection[Path], layout: Layout) -> list[VideoFile]:
    """The clips named in `only`, and every clip of the game folders named in it (order kept).

    A game folder stands for its own clips, not for all that lies below it: a collection with
    loose clips is a game folder itself, and the other games are inside it. That is decided by
    the layout and not by the clips found, so a game whose clips are gone selects nothing. Any
    other folder stands for everything inside it.
    """
    wanted = {Path(p).resolve() for p in only}
    games = {w for w in wanted if layout.game_folder(w) == w}
    below = wanted - games

    def chosen(video: VideoFile) -> bool:
        path = video.path.resolve()
        return video.game_folder in games or any(path.is_relative_to(w) for w in below)

    return [video for video in files if chosen(video)]


def _record(session: VaultSession, result: FileResult, options: BatchOptions) -> None:
    run_id = session.run_id
    if run_id is None or result.status not in _RECORDED:
        return
    outcome = _outcome(result, options)
    session.write(lambda v: v.record_outcome(run_id, outcome))


def _finish_run(session: VaultSession, result: BatchResult, complete: set[Path]) -> None:
    """Close the run's log entry, and snapshot the games the run saw completely.

    No snapshot after Ctrl+C: the clips that were not reached would be missing from it.
    """
    run_id = session.run_id
    if run_id is None:
        return
    session.write(lambda v: v.finish_run(run_id, interrupted=result.interrupted))
    if not result.interrupted:
        rows = [row for row in snapshot_rows(result) if Path(row.folder) in complete]
        if rows:
            session.write(lambda v: v.add_snapshot(run_id, rows))
