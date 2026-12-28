"""Replace originals with their verified compressed outputs, keeping each original in a
quarantine folder until the user's retention period (if any) runs out.

This is the only part of clipdump that moves or deletes the user's originals, so it follows
invariants 7 and 8 exactly:
- Replacing only happens through `confirm_and_replace`, which asks through the client's
  confirmation callback on every call and goes ahead only if the user typed the word
  `replace`. Without a callback it refuses. The CLI's callback (`terminal_confirmation`)
  refuses without an interactive terminal; the GUI's is a modal dialog. Nothing skips it.
- Nothing is deleted by replacing: the original *moves* into
  `<game folder>/.clipdump-quarantine/<path inside the game folder>`, on the same drive (a
  move to another drive would be a copy plus a delete, so it is refused). A game that has
  several source folders has a quarantine in each, so every original stays on its own drive.
- Purging deletes quarantined originals only when the user has set a retention period for the
  output folder, only originals that were replaced from that output folder, only
  once it has passed, and only while the replacement still passes the resume check (the
  original's modified time, a duration within 0.5 s) and carries clipdump's tag.
- `restore` puts originals back, and never purges.

The source of truth is the filesystem plus `manifest.json` in each quarantine folder (written
atomically). The vault only logs what happened.

Clients name an output folder; its list of source folders (`sources.py`) says which folders
have a quarantine. A folder that has one is called a *home* here. Homes made by clipdump 0.4
lie in the library root instead of the game folder; they are read like any other, stay where
they are, and nothing new is put in them (unless the two are the same folder).
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, TextIO

from clipdump.core.cancel import CancelToken, check
from clipdump.core.claims import Claims, Taken, slot
from clipdump.core.lock import LOCK_FILENAME, folder_lock
from clipdump.core.outputs import is_clipdump_output, move_new
from clipdump.core.paths import (
    QUARANTINE_DIRNAME,
    path_key,
    write_json_atomically,
)
from clipdump.core.probe import ProbeError, probe
from clipdump.core.sources import (
    UPDATE_FIRST,
    Layout,
    SourcesError,
    load_layout,
    save_layout,
    undo_journal_path,
)
from clipdump.core.vault import CompressedOutput, Fingerprint, Outcome, Vault
from clipdump.core.verify import check_duration
from clipdump.core.volume import timestamp_tolerance_ns

MANIFEST_NAME = "manifest.json"
SETTINGS_NAME = "settings.json"  # clipdump 0.4 kept the retention period here
CONFIRM_WORD = "replace"
PURGE_WORD = "purge"
_FORMAT_VERSION = 1


class QuarantineError(Exception):
    """The quarantine folder's records are damaged or cannot be written. Nothing was moved."""


class ReplaceRefused(QuarantineError):
    """The user did not confirm (or could not be asked). Nothing was changed."""


class State(StrEnum):
    PENDING = "pending"  # being replaced right now; after a crash, `restore` sorts it out
    REPLACED = "replaced"  # original in quarantine, output in its place
    RESTORED = "restored"  # original back in place, output moved back where it came from
    PURGED = "purged"  # original deleted after the retention period


@dataclass(frozen=True, slots=True)
class Entry:
    """One replaced original, as recorded in the manifest. Paths are absolute."""

    id: str
    original: str  # where the original lived (and lives again after a restore)
    quarantined: str  # where the original is kept until restored or purged
    replacement: str  # where the output now lives: the original's path, maybe a new extension
    output: str  # where the output came from; a restore moves it back there
    original_bytes: int
    replacement_bytes: int
    original_mtime_ns: int
    replaced_at: str  # ISO 8601, UTC
    state: str
    restored_at: str | None = None
    purged_at: str | None = None

    @property
    def replaced_time(self) -> datetime:
        return datetime.fromisoformat(self.replaced_at)


# --- The quarantine folder and its records ----------------------------------------------------


def quarantine_root(home: Path) -> Path:
    return Path(home) / QUARANTINE_DIRNAME


@contextlib.contextmanager
def _locked(homes: Iterable[Path], action: str) -> Iterator[None]:
    """Held by everything that moves or deletes originals. The manifest is read once, changed
    in memory and saved after each file, so two runs at once would lose each other's entries.
    Clients hold the output folder's lock too, but two output folders can share a game.

    All locks are taken before anything moves, so a busy one means nothing was changed; always
    in the same order, so two runs can never each wait for the other."""
    folders = sorted({path_key(h): quarantine_root(h) for h in homes}.items())
    with contextlib.ExitStack() as stack:
        for _, folder in folders:
            stack.enter_context(folder_lock(folder / LOCK_FILENAME, folder, action))
        yield


def _layout(out_dir: Path | str) -> Layout:
    try:
        return load_layout(out_dir)
    except SourcesError as exc:
        raise QuarantineError(str(exc)) from exc


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise QuarantineError(f"{path}: could not read it ({exc})") from exc
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except ValueError as exc:
        raise QuarantineError(
            f"{path} is damaged ({exc}). Nothing was changed; restore it from a backup, or "
            "fix it by hand: the quarantined originals are all still in that folder."
        ) from exc
    return data


def load_manifest(home: Path) -> list[Entry]:
    """Every entry ever recorded in one folder's quarantine, oldest first."""
    path = quarantine_root(home) / MANIFEST_NAME
    data = _read_json(path)
    if data is None:
        return []
    try:
        return [Entry(**raw) for raw in data["entries"]]
    except (KeyError, TypeError) as exc:
        raise QuarantineError(
            f"{path} is damaged (bad entry: {exc}). Nothing was changed."
        ) from exc


def save_manifest(home: Path, entries: Sequence[Entry]) -> None:
    path = quarantine_root(home) / MANIFEST_NAME
    write_json_atomically(
        path, {"version": _FORMAT_VERSION, "entries": [asdict(e) for e in entries]}
    )


def load_entries(out_dir: Path | str) -> list[Entry]:
    """Every entry in every quarantine this output folder's source folders have, oldest first."""
    found = [e for home in _layout(out_dir).quarantine_homes() for e in load_manifest(home)]
    return sorted(found, key=lambda e: e.replaced_at)


def legacy_retention(library_root: Path) -> int | None:
    """The retention period clipdump 0.4 kept in the quarantine folder; the update of an old
    output folder carries it over to `sources.json`."""
    path = quarantine_root(library_root) / SETTINGS_NAME
    data = _read_json(path)
    days = None if data is None else data.get("retention_days")
    if days is None:
        return None
    if not isinstance(days, int) or isinstance(days, bool) or days < 0:
        raise QuarantineError(f"{path}: retention_days must be a whole number of days or null")
    return days


def load_retention(out_dir: Path | str) -> int | None:
    """The output folder's retention period in days, or None (the default: never purge)."""
    layout = _layout(out_dir)
    if layout.legacy_root is not None:
        return legacy_retention(layout.legacy_root)
    return layout.retention_days


def save_retention(out_dir: Path | str, days: int | None) -> None:
    if days is not None and days < 0:
        raise ValueError("retention days must not be negative")
    try:
        save_layout(replace(_layout(out_dir), retention_days=days))
    except SourcesError as exc:
        raise QuarantineError(str(exc)) from exc


def replacements(homes: Iterable[Path]) -> dict[str, Entry]:
    """The files that are clipdump replacements (replaced, purged or mid-replace) by path key,
    so compress never re-encodes them. Raises QuarantineError if a manifest is damaged."""
    live = (State.PENDING, State.REPLACED, State.PURGED)
    return {
        path_key(e.replacement): e for home in homes for e in load_manifest(home) if e.state in live
    }


def taken(layout: Layout, entries: Iterable[Entry]) -> Taken:
    """What these entries (from `replacements`) mean for output paths: which files are copies that
    are in their original's place, and which paths a restore will need."""
    live = list(entries)
    return Taken(
        frozenset(path_key(e.replacement) for e in live),
        {
            path_key(_copy_address(e, layout)): Path(e.original)
            for e in live
            if e.state != State.PURGED and _replaced_from(e, layout.out_dir)
        },
    )


# --- Planning a replace -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Candidate:
    home: Path  # the game folder: its quarantine gets the original
    game: str
    source: Path
    output: Path
    replacement: Path  # the source's path, with the output's extension
    quarantined: Path
    source_bytes: int
    output_bytes: int
    source_mtime_ns: int


@dataclass(frozen=True, slots=True)
class Skipped:
    path: Path
    reason: str


@dataclass(frozen=True, slots=True)
class ReplacePlan:
    out_dir: Path
    candidates: tuple[Candidate, ...]
    skipped: tuple[Skipped, ...]

    @property
    def source_bytes(self) -> int:
        return sum(c.source_bytes for c in self.candidates)

    @property
    def output_bytes(self) -> int:
        return sum(c.output_bytes for c in self.candidates)

    @property
    def freed_bytes(self) -> int:
        """What the source folders shrink by once the quarantined originals are purged."""
        return self.source_bytes - self.output_bytes

    def limited_to(self, games: Iterable[str]) -> ReplacePlan:
        """The part of the plan for these games (output names), with every folder they have."""
        wanted = {name.casefold() for name in games}
        return replace(
            self, candidates=tuple(c for c in self.candidates if c.game.casefold() in wanted)
        )


def _same_volume(a: Path, b: Path) -> bool:
    return a.stat().st_dev == b.stat().st_dev


def _not_the_same_clip(source: Path, output: Path) -> str | None:
    """None if the output is clipdump's and as long as the source, else why not."""
    try:
        src, out = probe(source), probe(output)
    except ProbeError as exc:
        return f"could not be read ({exc})"
    check = check_duration(src.duration, out.duration, 0.5)
    if not check.passed:
        return f"lengths differ ({check.detail})"
    if not is_clipdump_output(out):
        return "the output does not carry clipdump's tag, so it is not the file that was verified"
    return None


def _game_name(layout: Layout, clip: Path) -> str | None:
    """The output name (casefolded) of the game a clip belongs to, if it has a usable one."""
    folder = layout.game_folder(clip.parent)
    name = None if folder is None else layout.name_of(folder)
    return None if name is None or name.problem else name.name.casefold()


def _check_record(record: CompressedOutput, layout: Layout, claims: Claims) -> Candidate | str:
    """A Candidate if this vault record can be replaced right now, else the reason not."""
    source = record.source
    if not source.is_absolute() or not Path(record.output_path).is_absolute():
        # Recorded before 0.4.0 made every stored path absolute. Reading it from the current
        # folder could pick a different file, or store a path that restore cannot follow.
        return (
            f"its output was recorded as a relative path ({record.output_path}); to replace it, "
            "delete that output and compress the file again"
        )
    if path_key(source) != record.fingerprint.path_key:
        return "its recorded path does not match"
    home = layout.game_folder(source.parent)
    if home is None:
        return "it is not in any of the source folders"
    name = layout.name_of(home)
    if name.problem:
        return f"its game folder has no name of its own yet: {name.problem}"
    # Where the copy belongs now. Not the recorded path: the layout may have changed since.
    output = layout.place_of(source)
    assert output is not None  # it has a game folder with a name
    problem = claims.problem(source)
    if problem:  # the copy at that path is another clip's, or nobody's
        return problem
    try:
        src_stat = source.stat()
    except OSError:
        return "the original is gone"
    if (src_stat.st_size, src_stat.st_mtime_ns) != (
        record.fingerprint.size_bytes,
        record.fingerprint.mtime_ns,
    ):
        return "the original changed since it was compressed"
    try:
        out_stat = output.stat()
    except OSError:
        return f"its output {output} is gone"
    # The resume check: the output carries the source's mtime and the same duration.
    if abs(out_stat.st_mtime_ns - src_stat.st_mtime_ns) > timestamp_tolerance_ns(output):
        return "the output's modified time does not match the original's"
    if record.output_bytes is not None and out_stat.st_size != record.output_bytes:
        return "the output is not the file that was verified (its size changed)"
    if out_stat.st_size >= src_stat.st_size:
        return "the output is not smaller"
    if not _same_volume(source, output):
        return "the output is on a different drive (moving it would mean copying)"
    q_root = quarantine_root(home)
    if not _same_volume(source, q_root if q_root.exists() else home):
        return "the quarantine folder would be on a different drive"
    replacement = source.with_suffix(output.suffix)
    if path_key(replacement) != path_key(source) and replacement.exists():
        return f"{replacement} already exists"
    quarantined = q_root / source.relative_to(home)
    if quarantined.exists():
        return f"{quarantined} already exists in the quarantine"
    why = _not_the_same_clip(source, output)
    if why is not None:
        return why
    return Candidate(
        home=home,
        game=name.name,
        source=source,
        output=output,
        replacement=replacement,
        quarantined=quarantined,
        source_bytes=src_stat.st_size,
        output_bytes=out_stat.st_size,
        source_mtime_ns=src_stat.st_mtime_ns,
    )


def plan_replace(
    out_dir: Path | str,
    records: Iterable[CompressedOutput],
    *,
    games: Iterable[str] | None = None,
    on_record: Callable[[int, int], None] | None = None,
    cancel: CancelToken | None = None,
) -> ReplacePlan:
    """Which vault-recorded outputs could replace their originals right now. Changes nothing.

    A record qualifies only if its original still has the size and mtime it had when it was
    compressed; its output still passes the resume check (the original's mtime, a duration
    within 0.5 s), has the size it was verified with, carries clipdump's tag and is smaller; no
    other clip has a better claim to that output (see `claims.py`); both are on one drive; and
    neither the quarantine slot nor the replacement path is taken.

    `games` limits the plan to the games with these output names, each with every folder it has.
    By name and not by folder, because a game folder can contain another game. Checking runs
    ffprobe on every copy: `on_record` gets how many of how many are done.
    """
    layout = _layout(out_dir)
    if layout.needs_update:
        raise QuarantineError(UPDATE_FIRST)
    wanted = None if games is None else {name.casefold() for name in games}
    already = replacements(layout.quarantine_homes())
    claims = Claims(layout, taken(layout, already.values()))
    candidates: list[Candidate] = []
    skipped: list[Skipped] = []
    seen: set[str] = set()
    everything = list(records)
    for number, record in enumerate(everything):  # newest first; only the newest per file counts
        check(cancel)
        if on_record is not None:
            on_record(number, len(everything))
        key = record.fingerprint.path_key
        if key in seen:
            continue
        seen.add(key)
        if wanted is not None and _game_name(layout, record.source) not in wanted:
            continue
        if key in already:
            continue  # this path is itself a replacement (or being replaced)
        if not record.source.exists() and not Path(record.output_path).exists():
            continue  # both gone: nothing to say
        result = _check_record(record, layout, claims)
        if isinstance(result, str):
            skipped.append(Skipped(record.source, result))
        else:
            candidates.append(result)
    return ReplacePlan(layout.out_dir, tuple(candidates), tuple(skipped))


# --- Replacing --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MoveResult:
    """One file's result for replace, restore or purge."""

    path: Path  # the original's path
    ok: bool
    detail: str
    entry: Entry | None = None


def is_interactive() -> bool:
    """Whether a person can be asked: stdin is a terminal (not a pipe, file or scheduler)."""
    stdin = sys.stdin
    return stdin is not None and stdin.isatty() and _is_console(stdin)


def _is_console(stream: TextIO) -> bool:
    """On Windows, `isatty` is also True for `NUL`, which is what a script or scheduled task
    often has as its input. Only a real console has a console mode."""
    if sys.platform != "win32":
        return True
    import ctypes
    import msvcrt

    try:
        handle = msvcrt.get_osfhandle(stream.fileno())
    except (OSError, ValueError):  # closed, or not a real file
        return False
    mode = ctypes.c_uint32()
    kernel32 = ctypes.windll.kernel32
    return bool(kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))


# --- Confirmation (invariant 7) ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ConfirmRequest:
    """What a client shows the user before a replace or purge, and the word they must type."""

    action: str  # "replace" or "purge"
    word: str  # the exact word the user must type: CONFIRM_WORD or PURGE_WORD
    files: int
    total_bytes: int  # size of the originals involved
    freed_bytes: int  # space freed (for replace: once the quarantined originals are purged)
    prompt: str  # a one-line prompt, for a terminal


# Shows the request to the user and returns what they typed; None if they cancelled.
# The core, not the client, compares the answer with `request.word`.
Confirm = Callable[[ConfirmRequest], str | None]


def replace_request(plan: ReplacePlan) -> ConfirmRequest:
    return ConfirmRequest(
        action="replace",
        word=CONFIRM_WORD,
        files=len(plan.candidates),
        total_bytes=plan.source_bytes,
        freed_bytes=plan.freed_bytes,
        prompt=confirmation_prompt(plan),
    )


def purge_request(preview: PurgeReport) -> ConfirmRequest:
    size = sum(r.entry.original_bytes for r in preview.removed if r.entry is not None)
    return ConfirmRequest(
        action="purge",
        word=PURGE_WORD,
        files=len(preview.removed),
        total_bytes=size,
        freed_bytes=size,
        prompt=purge_prompt(preview),
    )


def terminal_confirmation(ask: Callable[[str], str], *, interactive: bool) -> Confirm:
    """The CLI's confirmation: refuses without an interactive terminal (nobody to ask), else
    asks with `ask` (normally `input`). End of input counts as no answer."""

    def confirm(request: ConfirmRequest) -> str | None:
        if not interactive:
            if request.action == "purge":
                raise PurgeRefused("no interactive terminal to confirm, so nothing was purged")
            raise ReplaceRefused(
                "replacing originals needs an interactive terminal to confirm; nothing was changed"
            )
        try:
            return ask(request.prompt)
        except EOFError:
            return ""

    return confirm


def _confirmed(request: ConfirmRequest, confirm: Confirm | None) -> bool:
    """Ask through `confirm`; True only if the user typed exactly the request's word."""
    if confirm is None:
        return False
    answer = confirm(request)
    return answer is not None and answer.strip() == request.word


def confirmation_prompt(plan: ReplacePlan) -> str:
    return (
        f"Type {CONFIRM_WORD!r} to move {len(plan.candidates)} original(s) into the "
        f"{QUARANTINE_DIRNAME} folder of their game and put the compressed files in their place: "
    )


def confirm_and_replace(
    plan: ReplacePlan,
    *,
    confirm: Confirm | None,
    now: datetime | None = None,
    on_result: Callable[[MoveResult], None] | None = None,
) -> list[MoveResult]:
    """Ask, then replace. The only way in: refuses (ReplaceRefused, nothing changed) unless
    `confirm` returns the word `replace`, and when no `confirm` callback is given at all.
    Asked on every call. Raises LockError if another run is using the quarantine."""
    if confirm is None:
        raise ReplaceRefused("no way to ask for confirmation was given; nothing was changed")
    if not _confirmed(replace_request(plan), confirm):
        raise ReplaceRefused(f"you did not type {CONFIRM_WORD!r}; nothing was changed")
    with _locked((c.home for c in plan.candidates), "replace"):
        return _replace_all(plan, now or _now(), on_result)


def _replace_all(
    plan: ReplacePlan, now: datetime, on_result: Callable[[MoveResult], None] | None
) -> list[MoveResult]:
    # All manifests are read before the first move: a damaged one must not stop half-way.
    manifests = {c.home: load_manifest(c.home) for c in plan.candidates}
    results: list[MoveResult] = []
    for candidate in plan.candidates:
        try:
            result = _replace_one(candidate, manifests[candidate.home], now)
        except OSError as exc:
            # The manifest could not be written mid-way. Stop: every file moved so far is
            # recorded (at worst as "pending"), and `restore` can put any of them back.
            result = MoveResult(
                candidate.source,
                False,
                f"stopped: could not update the manifest ({exc}); if this file is not in "
                "place, restore it: under Free up space, or with `clipdump restore`",
            )
            results.append(result)
            if on_result is not None:
                on_result(result)
            break
        results.append(result)
        if on_result is not None:
            on_result(result)
    return results


def _replace_one(c: Candidate, entries: list[Entry], now: datetime) -> MoveResult:
    """Quarantine one original and move its output into its place, or roll back."""
    # Re-check right before moving: the plan may be minutes old.
    try:
        stat = c.source.stat()
        out_size = c.output.stat().st_size
    except OSError as exc:
        return MoveResult(c.source, False, f"skipped: {exc}")
    if (stat.st_size, stat.st_mtime_ns) != (c.source_bytes, c.source_mtime_ns):
        return MoveResult(c.source, False, "skipped: the original changed since the plan")
    if out_size != c.output_bytes:
        return MoveResult(c.source, False, "skipped: the output changed since the plan")

    try:
        c.quarantined.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return MoveResult(
            c.source, False, f"skipped: could not create the quarantine folder ({exc})"
        )
    if not _same_volume(c.source, c.quarantined.parent):
        return MoveResult(c.source, False, "skipped: the quarantine folder is on another drive")

    entry = Entry(
        id=uuid.uuid4().hex,
        original=str(c.source),
        quarantined=str(c.quarantined),
        replacement=str(c.replacement),
        output=str(c.output),
        original_bytes=c.source_bytes,
        replacement_bytes=c.output_bytes,
        original_mtime_ns=c.source_mtime_ns,
        replaced_at=_stamp(now),
        state=State.PENDING,
    )
    # Recorded before anything moves, so a crash midway leaves a trail `restore` can follow.
    entries.append(entry)
    try:
        save_manifest(c.home, entries)
    except OSError as exc:
        entries.pop()
        return MoveResult(c.source, False, f"skipped: could not write the manifest ({exc})")

    try:
        move_new(c.source, c.quarantined)
    except OSError as exc:
        entries.pop()
        save_manifest(c.home, entries)
        return MoveResult(
            c.source, False, f"not replaced: could not quarantine the original ({exc})"
        )

    try:
        move_new(c.output, c.replacement)
    except OSError as exc:
        try:
            move_new(c.quarantined, c.source)
        except OSError as back:
            # Leave the entry PENDING: `restore` knows how to finish putting it back.
            return MoveResult(
                c.source,
                False,
                f"FAILED and could not roll back ({back}); the original is safe at "
                f"{c.quarantined}. Restore it under Free up space, or with `clipdump restore`.",
                entry,
            )
        entries.pop()
        save_manifest(c.home, entries)
        return MoveResult(c.source, False, f"rolled back: could not move the output ({exc})")

    # The output already carries the source's mtime (compress set it); set it again so the
    # replacement keeps it whatever happened to the output since.
    with contextlib.suppress(OSError):  # the swap itself succeeded either way
        os.utime(c.replacement, ns=(stat.st_atime_ns, c.source_mtime_ns))
    done = replace(entry, state=State.REPLACED)
    entries[-1] = done
    save_manifest(c.home, entries)
    return MoveResult(c.source, True, "replaced", done)


# --- Restoring --------------------------------------------------------------------------------


def _keys(entry: Entry) -> set[str]:
    return {path_key(entry.original), path_key(entry.replacement)}


def restore(
    out_dir: Path | str,
    targets: Sequence[Path] | None = None,
    *,
    now: datetime | None = None,
) -> list[MoveResult]:
    """Put quarantined originals back, from every quarantine of this output folder's source
    folders. `targets` are original or replacement paths; None restores everything that was
    replaced from this output folder. Each replacement moves back into the output folder (never
    over an existing file), then the original moves back to its own path. Never purges
    anything. Raises LockError if another run is using one of the quarantines."""
    layout = _layout(out_dir)
    if layout.interrupted:  # half of the copies have moved: neither address is right
        raise QuarantineError(UPDATE_FIRST)
    homes = layout.quarantine_homes()
    wanted = None if targets is None else {path_key(t) for t in targets}
    moment = now or _now()
    with _locked(homes, "restore"):
        manifests = [(home, load_manifest(home)) for home in homes]
        results: list[MoveResult] = []
        matched: set[str] = set()
        for home, entries in manifests:
            results += _restore_from(home, entries, layout, wanted, matched, moment)
    if wanted is not None:
        for key in sorted(wanted - matched):
            results.append(MoveResult(Path(key), False, "not found in the quarantine manifest"))
    return results


def _restore_from(
    home: Path,
    entries: list[Entry],
    layout: Layout,
    wanted: set[str] | None,
    matched: set[str],
    moment: datetime,
) -> list[MoveResult]:
    results: list[MoveResult] = []
    for index, entry in enumerate(entries):
        if wanted is None:
            if Path(entry.output).is_absolute() and not _replaced_from(entry, layout.out_dir):
                continue  # another output folder's; naming the file still restores it
        else:
            hits = wanted & _keys(entry)
            if not hits:
                continue
            matched |= hits
        if entry.state not in (State.REPLACED, State.PENDING):
            if wanted is not None and entry.state == State.PURGED:
                results.append(MoveResult(Path(entry.original), False, "the original was purged"))
            continue
        result = _restore_one(entry, layout, moment)
        if result.entry is not None:
            entries[index] = result.entry
            save_manifest(home, entries)
        results.append(result)
    return results


def _replaced_from(entry: Entry, out_dir: Path) -> bool:
    """Was this original replaced by a copy from `out_dir`? Says no when unsure."""
    output = Path(entry.output)
    return output.is_absolute() and Path(path_key(output)).is_relative_to(path_key(out_dir))


def deletion_time(entry: Entry, out_dir: Path, days: int | None) -> datetime | None:
    """From when a purge with this retention period may delete a held original. None: never
    (it is not held, there is no period, or it was replaced from another output folder)."""
    if days is None or entry.state != State.REPLACED or not _replaced_from(entry, out_dir):
        return None
    return entry.replaced_time + timedelta(days=days)


def _copy_address(entry: Entry, layout: Layout) -> Path:
    """Where a restore puts the compressed copy: where this clip's copy belongs today, so that
    it counts as compressed again. The recorded path if that cannot be said."""
    recorded, original = Path(entry.output), Path(entry.original)
    if layout.legacy_root is not None or not _replaced_from(entry, layout.out_dir):
        return recorded
    return layout.place_of(original) or recorded


def _place_is_taken(entry: Entry, output: Path, layout: Layout) -> str:
    """Why an original cannot be restored while another file has its copy's place, and what the
    user can do. clipdump cannot decide it: that file may be the only copy of another clip."""
    original = Path(entry.original)
    folder = layout.game_folder(original.parent)
    name = None if folder is None else layout.name_of(folder)
    holder, way_out = "another file", "Move or rename that file"
    if layout.legacy_root is None and _replaced_from(entry, layout.out_dir):
        if folder is None or name is None or name.problem:
            way_out = (
                "Give its game folder a name that no other game has (`clipdump sources add "
                f'<game folder> --as game --name <name> --out "{layout.out_dir}"`)'
            )
        else:
            claims = Claims(layout)
            # Not the replacement of this very entry: it may have another extension.
            others = [r for r in claims.rivals(original) if slot(r) != slot(original)]
            owners = claims.owners(output, others)
            if owners:
                holder = f"the compressed copy of {owners[0]}"
            if len(layout.folders_called(name.name)) > 1:
                way_out = (
                    "Give its game folder a place of its own, by separating it from the other "
                    f'folders of {name.name} (`clipdump sources separate "{folder}" --out '
                    f'"{layout.out_dir}"`, or a new name for it on the Manage folders page)'
                )
    return (
        f"not restored: its compressed copy has to go to {output}, but {holder} is there. "
        f"{way_out}, then restore again. Nothing was changed: the original is safe in "
        f"quarantine at {entry.quarantined}"
    )


def _restore_one(entry: Entry, layout: Layout, now: datetime) -> MoveResult:
    output = _copy_address(entry, layout)
    original, quarantined = Path(entry.original), Path(entry.quarantined)
    replacement = Path(entry.replacement)
    restored = replace(entry, state=State.RESTORED, restored_at=_stamp(now))
    if not quarantined.exists():
        # A crash after the original went back, before the manifest said so.
        if _is_original(entry, original):
            return MoveResult(original, True, "restored", restored)
        if entry.state == State.PENDING and original.exists():
            return MoveResult(original, True, "nothing to undo (it was never moved)", restored)
        return MoveResult(original, False, f"the quarantined original {quarantined} is missing")

    # Move the replacement out of the way, back to where the output came from.
    moved_aside = False
    if _is_replacement(entry, replacement):
        if not output.is_absolute():  # recorded before 0.4.0: relative to an unknown folder
            return MoveResult(
                original,
                False,
                f"not restored: the manifest records the output as a relative path ({output}). "
                f"Change it to the full path in {MANIFEST_NAME} and try again; the original is "
                f"safe at {quarantined}",
            )
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            move_new(replacement, output)
            moved_aside = True
        except FileExistsError:
            return MoveResult(original, False, _place_is_taken(entry, output, layout))
        except OSError as exc:
            return MoveResult(original, False, f"not restored: cannot move the replacement ({exc})")
    elif original.exists():
        return MoveResult(original, False, f"not restored: a different file is now at {original}")

    try:
        original.parent.mkdir(parents=True, exist_ok=True)
        move_new(quarantined, original)
    except OSError as exc:
        if moved_aside:
            try:
                move_new(output, replacement)
            except OSError:
                return MoveResult(
                    original,
                    False,
                    f"FAILED ({exc}); the replacement is at {output} and the original is "
                    f"still safe at {quarantined}",
                )
        return MoveResult(original, False, f"not restored: could not move the original ({exc})")
    _remove_empty_parents(quarantined.parent)
    return MoveResult(original, True, "restored", restored)


def _is_original(entry: Entry, path: Path) -> bool:
    """Is the file at `path` the original (same size and modified time)?"""
    try:
        stat = path.stat()
    except OSError:
        return False
    return (stat.st_size, stat.st_mtime_ns) == (entry.original_bytes, entry.original_mtime_ns)


def _is_replacement(entry: Entry, path: Path) -> bool:
    """Is the file at `path` still the replacement this entry put there (same size)?"""
    try:
        return path.is_file() and path.stat().st_size == entry.replacement_bytes
    except OSError:
        return False


def _remove_empty_parents(folder: Path) -> None:
    """Tidy empty folders left in the quarantine after a file leaves it. Stops at (and never
    removes) the quarantine folder itself, and only ever removes empty folders."""
    current = folder
    while current.name and current.name != QUARANTINE_DIRNAME:
        try:
            current.rmdir()  # fails unless empty
        except OSError:
            return
        current = current.parent


# --- Purging ----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PurgeReport:
    retention_days: int | None
    results: tuple[MoveResult, ...]  # ok=True: removed (or would be, in a dry run)
    dry_run: bool

    @property
    def removed(self) -> tuple[MoveResult, ...]:
        return tuple(r for r in self.results if r.ok)


def purge(
    out_dir: Path | str,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    only: frozenset[str] | None = None,
) -> PurgeReport:
    """Permanently delete quarantined originals older than the output folder's retention period.

    Does nothing at all unless the user set a retention period. Only originals that were
    replaced from this output folder: another one sharing a game may keep its own for longer. An
    original is only deleted while its replacement is still good (see `_replacement_problem`),
    and only from inside the quarantine folder. `only` (entry ids) limits it to those entries:
    after a confirmation, exactly the files the user was shown. Raises LockError if another
    run is using a quarantine (never for a dry run, which only reads).
    """
    layout = _layout(out_dir)
    if layout.needs_update:  # the period and the addresses are about to move: wait for that
        return PurgeReport(None, (), dry_run)
    homes = layout.quarantine_homes()
    days = layout.retention_days
    if days is None or not homes:
        return PurgeReport(days, (), dry_run)
    with contextlib.nullcontext() if dry_run else _locked(homes, "purge"):
        return _purge(layout, homes, days, now=now, dry_run=dry_run, only=only)


def retention_preview(
    out_dir: Path | str, days: int | None, *, now: datetime | None = None
) -> PurgeReport:
    """A dry-run purge as if `days` were the retention period, without saving it: what
    setting that period would make due at once."""
    layout = _layout(out_dir)
    if layout.needs_update:
        raise QuarantineError(UPDATE_FIRST)
    if days is None:
        return PurgeReport(None, (), True)
    return _purge(layout, layout.quarantine_homes(), days, now=now, dry_run=True, only=None)


def _replacement_problem(entry: Entry) -> str | None:
    """Why this entry's original must be kept, or None if its replacement is still good.

    Purging is the one thing clipdump cannot undo, so the replacement has to prove itself
    again first: the size it had when it was put in place, then what the resume check asks of
    a finished output (the original's modified time, a duration within 0.5 s of the original's,
    so both must be readable), and the clipdump tag. Cheapest first. Anything odd means "keep".
    """
    replacement = Path(entry.replacement)
    try:
        stat = replacement.stat()
    except OSError:
        return "the replacement is missing"
    if stat.st_size != entry.replacement_bytes:
        return "the replacement changed since it was put in place"
    if abs(stat.st_mtime_ns - entry.original_mtime_ns) > timestamp_tolerance_ns(replacement):
        return "the replacement's modified time does not match the original's"
    try:
        original, current = probe(entry.quarantined), probe(replacement)
    except ProbeError as exc:
        return f"it and its replacement could not be compared ({exc})"
    if not is_clipdump_output(current):
        return "the replacement does not carry clipdump's tag"
    check = check_duration(original.duration, current.duration, 0.5)
    return None if check.passed else f"the replacement's length differs ({check.detail})"


def _purge(
    layout: Layout,
    homes: Sequence[Path],
    days: int,
    *,
    now: datetime | None,
    dry_run: bool,
    only: frozenset[str] | None,
) -> PurgeReport:
    """`purge` with the retention period given instead of read from the settings."""
    moment = now or _now()
    manifests = [(home, load_manifest(home)) for home in homes]  # a damaged one stops it here
    results: list[MoveResult] = []
    undoing = _being_undone(layout.out_dir)
    for home, entries in manifests:
        results += _purge_home(home, entries, layout.out_dir, moment, days, dry_run, only, undoing)
    return PurgeReport(days, tuple(results), dry_run)


def _being_undone(out_dir: Path) -> frozenset[str]:
    """Entry ids of an unfinished Undo: the user asked for those originals back."""
    data = _read_json(undo_journal_path(out_dir))
    if data is None:
        return frozenset()
    try:
        return frozenset(str(row["entry_id"]) for row in data["items"])
    except (KeyError, TypeError) as exc:
        raise QuarantineError(
            f"{undo_journal_path(out_dir)} is damaged ({exc}); nothing was purged"
        ) from exc


def _purge_home(
    home: Path,
    entries: list[Entry],
    out_dir: Path,
    moment: datetime,
    days: int,
    dry_run: bool,
    only: frozenset[str] | None,
    undoing: frozenset[str],
) -> list[MoveResult]:
    q_root = quarantine_root(home)
    cutoff = moment - timedelta(days=days)
    results: list[MoveResult] = []
    for index, entry in enumerate(entries):
        if entry.state != State.REPLACED or entry.replaced_time > cutoff:
            continue
        if not _replaced_from(entry, out_dir):
            continue
        if only is not None and entry.id not in only:
            continue
        path, quarantined = Path(entry.original), Path(entry.quarantined)
        if not quarantined.resolve().is_relative_to(q_root.resolve()):
            results.append(MoveResult(path, False, "kept: not inside the quarantine folder", entry))
            continue
        if not quarantined.is_file():
            results.append(MoveResult(path, False, "kept: the quarantined file is missing", entry))
            continue
        undone = "an Undo of it was not finished" if entry.id in undoing else None
        why = undone or _replacement_problem(entry)
        if why is not None:
            results.append(MoveResult(path, False, f"kept: {why}", entry))
            continue
        if dry_run:
            results.append(MoveResult(path, True, f"would delete {quarantined}", entry))
            continue
        try:
            quarantined.unlink()
        except OSError as exc:
            results.append(
                MoveResult(path, False, f"could not delete {quarantined} ({exc})", entry)
            )
            continue
        _remove_empty_parents(quarantined.parent)
        done = replace(entry, state=State.PURGED, purged_at=_stamp(moment))
        entries[index] = done
        save_manifest(home, entries)
        results.append(MoveResult(path, True, f"deleted {quarantined}", done))
    return results


class PurgeRefused(QuarantineError):
    """The user did not confirm a purge (or could not be asked). Nothing was deleted."""


def purge_prompt(preview: PurgeReport) -> str:
    return (
        f"Type {PURGE_WORD!r} to permanently delete these {len(preview.removed)} quarantined "
        "original(s) now: "
    )


def confirm_and_set_retention(
    out_dir: Path | str,
    days: int | None,
    preview: PurgeReport,
    *,
    confirm: Confirm | None,
    now: datetime | None = None,
) -> PurgeReport:
    """Set a new retention period, asking first if it makes originals due at once.

    `preview` is `retention_preview(out_dir, days)`. If it would delete nothing, the
    period is simply saved. Otherwise the user must type `purge`; only then is the period
    saved and exactly the previewed files deleted. Refused or cancelled: PurgeRefused, and
    the previous period stays in place (nothing saved, nothing deleted).
    """
    if preview.removed:
        _require_purge_confirmation(preview, confirm)
    with _locked(_layout(out_dir).quarantine_homes(), "purge"):
        save_retention(out_dir, days)
        if not preview.removed:
            return PurgeReport(days, (), dry_run=False)
        return purge(out_dir, now=now, only=_ids(preview))


def _require_purge_confirmation(preview: PurgeReport, confirm: Confirm | None) -> None:
    if confirm is None:
        raise PurgeRefused("no way to ask for confirmation was given, so nothing was purged")
    if not _confirmed(purge_request(preview), confirm):
        raise PurgeRefused(f"you did not type {PURGE_WORD!r}, so nothing was purged")


def _ids(preview: PurgeReport) -> frozenset[str]:
    return frozenset(r.entry.id for r in preview.removed if r.entry is not None)


# --- Logging ----------------------------------------------------------------------------------


# What an action is logged as: the run's `preset`, and the status of a clip it worked for. The
# vault takes a run with any other preset for a compress run (`Vault.compress_runs`), also in older
# versions, so giving up an Undo is an "undo" run whose clips have a status of their own.
_LOGGED = {
    "replace": ("replace", "replaced"),
    "restore": ("restore", "restored"),
    "purge": ("purge", "purged"),
    "undo": ("undo", "undone"),
    "undo --cancel": ("undo", "undo-given-up"),
}


def log_to_vault(
    vault: Vault, out_dir: Path | str, action: str, results: Sequence[MoveResult]
) -> str | None:
    """Log replace/restore/purge/undo results in the vault, as a run of their own with one outcome
    per file (status as in `_LOGGED`, or `<preset>-failed`). The vault is only a log here: returns
    a warning instead of raising if it cannot be written.
    """
    if not results:
        return None
    preset, status = _LOGGED[action]
    try:
        layout = load_layout(out_dir)
        run_id = vault.start_run(out_dir=out_dir, preset=preset, encoder="-", audio="-")
        for r in results:
            entry = r.entry
            home = layout.game_folder(r.path.parent) or r.path.parent
            game = layout.name_of(home).name
            vault.record_outcome(
                run_id,
                Outcome(
                    fingerprint=Fingerprint(
                        path_key(r.path),
                        entry.original_bytes if entry else 0,
                        entry.original_mtime_ns if entry else 0,
                    ),
                    game=game,
                    relative=(Path(game) / r.path.relative_to(home)).as_posix(),
                    status=status if r.ok else f"{preset}-failed",
                    preset=preset,
                    encoder="-",
                    settings_key="quarantine",
                    detail=r.detail + (f" (quarantine: {entry.quarantined})" if entry else ""),
                    output_path=entry.replacement if entry else None,
                    output_bytes=entry.replacement_bytes if entry else None,
                    source_path=r.path,
                    game_folder=home,
                ),
            )
        vault.finish_run(run_id, interrupted=False)
    except Exception as exc:  # the log must never turn a done move into an error
        return f"could not log to the vault: {exc}"
    return None
