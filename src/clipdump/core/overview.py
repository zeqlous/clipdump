"""Where your clips stand: every file's status, and totals per game, over all source folders.
Backs the GUI's Overview page. UI-free and read-only: it writes nothing.

Each file's status comes from, in order of authority:
1. The quarantine manifest: the file is a clipdump replacement (its original is held).
2. The filesystem: the resume check that `compress` uses (`batch.existing_output`) decides
   whether a verified output exists, or another file is in the way. The vault is never asked
   whether a file is done (invariant 10).
3. The probe: unreadable, or left alone by skip-smart.
4. The vault, as history only: the last attempt on this exact file version came out larger,
   or failed. With no vault (or a broken one), those files simply show as not compressed yet.

`decide` is the pure rule; `build_overview` gathers the facts and applies it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from clipdump.core.analyze import FileAnalysis, analyze_file, judge
from clipdump.core.batch import BatchError, FileResult, Status, existing_output
from clipdump.core.cancel import CancelToken, check
from clipdump.core.paths import path_key
from clipdump.core.presets import Preset
from clipdump.core.quarantine import Entry, State, replacements, taken
from clipdump.core.scan import EXCLUDED, SkippedLink, VideoFile, output_path, scan_layout
from clipdump.core.sources import Layout, SourcesError, load_layout
from clipdump.core.vault import LastOutcome, Vault, VaultError, fingerprint


class FileState(StrEnum):
    COMPRESSED = "compressed"  # a verified output exists
    REPLACED = "replaced"  # clipdump put its output here; the original is in quarantine
    TO_DO = "not compressed"  # compress would encode it
    SKIPPED = "skipped"  # skip-smart leaves it alone
    EXCLUDED = "excluded"  # the user said not to compress it
    LARGER = "larger"  # last time, the output was not smaller (vault)
    FAILED = "failed"  # last time, it failed (vault), or the source can't be checked
    CONFLICT = "conflict"  # a different file is where its output goes
    UNREADABLE = "unreadable"  # ffprobe could not read it


# What `compress` would work on: new clips, and another try at those that failed last time.
WORK = (FileState.TO_DO, FileState.FAILED)


@dataclass(frozen=True, slots=True)
class FileStatus:
    analysis: FileAnalysis
    state: FileState
    detail: str = ""
    output: Path | None = None  # the verified output, when COMPRESSED
    output_bytes: int | None = None
    original_bytes: int | None = None  # when REPLACED: the size the original had
    original_deleted: bool = False  # when REPLACED: it is no longer in quarantine either

    @property
    def saved_bytes(self) -> int:
        """The original minus its compressed copy, whether or not it is replaced yet."""
        if self.state is FileState.COMPRESSED and self.output_bytes is not None:
            return self.video.size_bytes - self.output_bytes
        if self.state is FileState.REPLACED and self.original_bytes is not None:
            return self.original_bytes - self.video.size_bytes
        return 0

    @property
    def video(self) -> VideoFile:
        return self.analysis.video

    @property
    def codec(self) -> str | None:
        info = self.analysis.info
        return info.video.codec_name if info is not None else None

    @property
    def bitrate(self) -> int | None:
        """Overall bitrate in bits per second, from size and duration."""
        info = self.analysis.info
        if info is None or info.duration <= 0:
            return None
        return int(self.video.size_bytes * 8 / info.duration)

    @property
    def estimated_saving(self) -> int:
        """What compressing it might still save: only for files not compressed yet."""
        return self.analysis.estimated_saving if self.state is FileState.TO_DO else 0


@dataclass(frozen=True, slots=True)
class GameOverview:
    """One game, with every game folder that has its name."""

    game: str
    folders: tuple[Path, ...]
    files: int
    size_bytes: int  # what the game's files take on disk now
    estimated_saving: int  # from files not compressed yet
    compressed: int  # files with a verified output, or already replaced by one
    compressed_bytes: int  # disk size of those files (for replaced ones, the replacement)
    to_do: int
    larger: int
    failed: int  # failed, conflict or unreadable
    skipped: int
    saved_bytes: int = 0  # originals minus their copies, replaced or not
    replaced: int = 0  # of `compressed`: the original was replaced
    name_problem: str = ""  # the game needs an output name before it can be compressed
    excluded: int = 0  # without a copy, and the user said not to compress them

    @property
    def folder(self) -> Path:
        """Its first folder: what a list can know the game by."""
        return self.folders[0]

    @property
    def compressed_share(self) -> float:
        """Fraction of the game's size whose files are compressed (0 to 1)."""
        return self.compressed_bytes / self.size_bytes if self.size_bytes > 0 else 0.0


@dataclass(frozen=True, slots=True)
class LibraryOverview:
    layout: Layout
    out_dir: Path
    files: tuple[FileStatus, ...]
    games: tuple[GameOverview, ...]
    vault_warning: str | None = None  # the vault could not be read; history is missing
    scanned_at: datetime | None = None  # when the files were looked at
    # The one the clips are judged by.
    preset: Preset | None = field(default=None, compare=False)
    links: tuple[SkippedLink, ...] = ()  # linked folders and clips that were not looked into

    def game_with(self, folder: Path | None) -> GameOverview | None:
        """The game that this game folder belongs to."""
        return next((g for g in self.games if folder in g.folders), None)

    def files_of(self, game: GameOverview) -> list[FileStatus]:
        return [f for f in self.files if f.video.game_folder in game.folders]

    def pick(self, targets: Iterable[Path]) -> list[FileStatus]:
        """The clips of these game folders, and these single clips."""
        wanted = set(targets)
        return [f for f in self.files if f.video.game_folder in wanted or f.video.path in wanted]

    def for_preset(self, preset: Preset) -> LibraryOverview:
        """The same scan judged by another preset: what it would skip, and the estimates."""
        files = tuple(for_preset(self.files, preset))
        return replace(self, files=files, games=games_of(files, self.layout), preset=preset)

    def with_exclusions(self, layout: Layout) -> LibraryOverview:
        """The same scan with what `layout` excludes now, which may have changed since."""
        files: list[FileStatus] = []
        changed = False
        for status in self.files:
            video = status.video
            reason = EXCLUDED[layout.exclusion(video.path)]
            if reason != video.excluded:
                changed = True
                analysis = replace(status.analysis, video=replace(video, excluded=reason))
                status = replace(status, analysis=analysis)
                if self.preset is not None:
                    status = for_preset([status], self.preset)[0]
            files.append(status)
        if not changed:
            return self
        return replace(self, files=tuple(files), games=games_of(files, self.layout))


@dataclass(frozen=True, slots=True)
class Work:
    """What compressing some clips comes down to."""

    clips: int
    size_bytes: int
    saving: int  # an estimate


def work_in(files: Iterable[FileStatus], *, retry_larger: bool = False) -> Work:
    """`retry_larger`: also count the clips that did not get smaller last time."""
    states = (*WORK, FileState.LARGER) if retry_larger else WORK
    todo = [f for f in files if f.state in states]
    return Work(
        len(todo),
        sum(f.video.size_bytes for f in todo),
        sum(f.analysis.estimated_saving for f in todo),
    )


# --- Pure ---------------------------------------------------------------------------------------


def decide(
    analysis: FileAnalysis,
    *,
    replaced: Entry | None,
    existing: FileResult | None,
    last: LastOutcome | None,
) -> FileStatus:
    """A file's status from the facts about it. `existing` is the resume check's result (None:
    no output yet); `last` is the vault's newest outcome for this path, if any."""
    if replaced is not None:
        gone = replaced.state == State.PURGED
        detail = "original deleted from quarantine" if gone else "original held in quarantine"
        return FileStatus(
            analysis,
            FileState.REPLACED,
            detail,
            original_bytes=replaced.original_bytes,
            original_deleted=gone,
        )
    excluded = analysis.video.excluded
    if existing is not None and existing.status is Status.RESUMED:
        return FileStatus(
            analysis,
            FileState.COMPRESSED,
            "verified output exists",
            existing.output,
            existing.output_bytes,
        )
    # The user's "don't compress" says more than what else is wrong with a clip without a copy.
    if excluded:
        return FileStatus(analysis, FileState.EXCLUDED, excluded)
    if existing is not None:
        state = FileState.CONFLICT if existing.status is Status.CONFLICT else FileState.FAILED
        return FileStatus(analysis, state, existing.detail)
    if analysis.error is not None:
        return FileStatus(analysis, FileState.UNREADABLE, analysis.error)
    if analysis.skip is not None:
        return FileStatus(analysis, FileState.SKIPPED, analysis.skip)
    if last is not None and last.fingerprint == fingerprint(analysis.video):
        when = last.recorded_at.astimezone().strftime("%Y-%m-%d")
        settings = f"{last.preset}/{last.encoder}"
        if last.status == "larger":
            return FileStatus(
                analysis, FileState.LARGER, f"output was not smaller ({when}, {settings})"
            )
        if last.status == "failed":
            return FileStatus(analysis, FileState.FAILED, f"{last.detail} ({when}, {settings})")
    return FileStatus(analysis, FileState.TO_DO)


def for_preset(files: Iterable[FileStatus], preset: Preset) -> list[FileStatus]:
    """The same clips judged by another preset (and by what is excluded now). Only "not
    compressed" and "skipped" depend on the preset; "excluded" on the list of exclusions.
    Everything else is about what happened already."""
    judged: list[FileStatus] = []
    done = (FileState.COMPRESSED, FileState.REPLACED)
    for status in files:
        info = status.analysis.info
        if info is not None:
            status = replace(status, analysis=judge(status.video, info, preset))
        analysis = status.analysis
        if status.video.excluded and status.state not in done:
            status = replace(status, state=FileState.EXCLUDED, detail=status.video.excluded)
        elif info is None:
            if status.state is FileState.EXCLUDED:
                why = analysis.error or ""
                status = replace(status, state=FileState.UNREADABLE, detail=why)
        elif status.state in (FileState.TO_DO, FileState.SKIPPED, FileState.EXCLUDED):
            state = FileState.TO_DO if analysis.skip is None else FileState.SKIPPED
            status = replace(status, state=state, detail=analysis.skip or "")
        judged.append(status)
    return judged


def summarize(
    files: Iterable[FileStatus], unnamed: Collection[Path] = frozenset()
) -> list[GameOverview]:
    """One row per game, in the order games first appear. Folders with one output name are one
    game, apart from the `unnamed`: what those are called here is not an output name."""
    grouped: dict[Path | str, list[FileStatus]] = {}
    for status in files:
        folder = status.video.game_folder
        key = folder if folder in unnamed else status.video.game.casefold()
        grouped.setdefault(key, []).append(status)
    done = (FileState.COMPRESSED, FileState.REPLACED)
    bad = (FileState.FAILED, FileState.CONFLICT, FileState.UNREADABLE)
    rows: list[GameOverview] = []
    for items in grouped.values():
        compressed = [f for f in items if f.state in done]
        rows.append(
            GameOverview(
                game=items[0].video.game,
                folders=tuple(dict.fromkeys(f.video.game_folder for f in items)),
                files=len(items),
                size_bytes=sum(f.video.size_bytes for f in items),
                estimated_saving=sum(f.estimated_saving for f in items),
                compressed=len(compressed),
                compressed_bytes=sum(f.video.size_bytes for f in compressed),
                to_do=sum(1 for f in items if f.state is FileState.TO_DO),
                larger=sum(1 for f in items if f.state is FileState.LARGER),
                failed=sum(1 for f in items if f.state in bad),
                skipped=sum(1 for f in items if f.state is FileState.SKIPPED),
                saved_bytes=sum(f.saved_bytes for f in items),
                excluded=sum(1 for f in items if f.state is FileState.EXCLUDED),
                replaced=sum(1 for f in items if f.state is FileState.REPLACED),
            )
        )
    return rows


def games_of(files: Iterable[FileStatus], layout: Layout) -> tuple[GameOverview, ...]:
    files = list(files)
    folders = dict.fromkeys(f.video.game_folder for f in files)
    problems = {f: problem for f in folders if (problem := layout.name_of(f).problem)}
    return tuple(
        replace(game, name_problem=problems.get(game.folder, ""))
        for game in summarize(files, problems)
    )


# --- Runner -------------------------------------------------------------------------------------


def _vault_history(vault: Vault | None) -> tuple[dict[str, LastOutcome], str | None]:
    if vault is None:
        return {}, None
    try:
        return vault.latest_outcomes(), None
    except (sqlite3.Error, VaultError) as exc:
        return {}, f"could not read the vault ({exc}); past results are not shown"


def _unchanged(old: VideoFile, new: VideoFile) -> bool:
    return (old.size_bytes, old.mtime_ns) == (new.size_bytes, new.mtime_ns)


def build_overview(
    out_dir: Path | str,
    preset: Preset,
    *,
    layout: Layout | None = None,
    vault: Vault | None = None,
    known: LibraryOverview | None = None,
    on_file: Callable[[int, int, VideoFile], None] | None = None,
    cancel: CancelToken | None = None,
    ffprobe: str = "ffprobe",
) -> LibraryOverview:
    """Probe every clip in the source folders of `out_dir` (or of `layout`, to look at folders
    that are not recorded yet) and work out where each one stands.

    `known` is an earlier result: clips that have not changed since (same path, size and
    modified time) are not probed again. Copies are always checked afresh.

    An output folder that still needs the update is shown as it is, with its old paths.

    Raises BatchError for a damaged list of folders, QuarantineError for a damaged quarantine
    manifest, and Cancelled if `cancel` is cancelled (checked before each file). Writes nothing.
    """
    if layout is None:
        try:
            layout = load_layout(out_dir)
        except SourcesError as exc:
            raise BatchError(str(exc)) from exc
    out = layout.out_dir
    replaced = replacements(layout.quarantine_homes())
    links: list[SkippedLink] = []
    files = scan_layout(layout, taken=taken(layout, replaced.values()), on_link=links.append)
    history, warning = _vault_history(vault)

    probed = {f.video.path: f.analysis for f in known.files} if known is not None else {}
    statuses: list[FileStatus] = []
    for index, video in enumerate(files, start=1):
        check(cancel)
        if on_file is not None:
            on_file(index, len(files), video)
        old = probed.get(video.path)
        if old is not None and old.info is not None and _unchanged(old.video, video):
            analysis = judge(video, old.info, preset)
        else:
            analysis = analyze_file(video, preset, ffprobe=ffprobe)
        key = path_key(video.path)
        existing = None
        if key not in replaced and (video.problem or output_path(video, out).exists()):
            existing = existing_output(video, out, source=analysis.info, ffprobe=ffprobe)
        statuses.append(
            decide(analysis, replaced=replaced.get(key), existing=existing, last=history.get(key))
        )
    return LibraryOverview(
        layout=layout,
        out_dir=out,
        files=tuple(statuses),
        games=games_of(statuses, layout),
        vault_warning=warning,
        scanned_at=datetime.now().astimezone(),
        preset=preset,
        links=tuple(links),
    )
