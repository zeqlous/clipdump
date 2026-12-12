"""Replace originals with their verified compressed outputs, keeping each original in a
quarantine folder until the user's retention period (if any) runs out.

This is the only part of clipdump that moves or deletes the user's originals, so it follows
invariants 7 and 8 exactly:
- Replacing only happens through `confirm_and_replace`, which asks through the client's
  confirmation callback on every call and goes ahead only if the user typed the word
  `replace`. Without a callback it refuses. The CLI's callback (`terminal_confirmation`)
  refuses without an interactive terminal; the GUI's is a modal dialog. Nothing skips it.
- Nothing is deleted by replacing: the original *moves* into
  `<library root>/.clipdump-quarantine/<same relative path>`, on the same drive (a move to
  another drive would be a copy plus a delete, so it is refused).
- Purging deletes quarantined originals only when the user has set a retention period, only
  once it has passed, and only while the replacement still passes the resume check (the
  original's modified time, a duration within 0.5 s) and carries clipdump's tag.
- `restore` puts originals back, and never purges.

The source of truth is the filesystem plus `manifest.json` in the quarantine folder (written
atomically). The vault only logs what happened.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, TextIO

from clipdump.core.lock import LOCK_FILENAME, folder_lock
from clipdump.core.outputs import is_clipdump_output, move_new
from clipdump.core.probe import ProbeError, probe
from clipdump.core.scan import QUARANTINE_DIRNAME
from clipdump.core.vault import CompressedOutput, Fingerprint, Outcome, Vault, path_key
from clipdump.core.verify import check_duration
from clipdump.core.volume import timestamp_tolerance_ns

MANIFEST_NAME = "manifest.json"
SETTINGS_NAME = "settings.json"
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


def quarantine_root(library_root: Path) -> Path:
    return Path(library_root) / QUARANTINE_DIRNAME


def _locked(library_root: Path, action: str) -> contextlib.AbstractContextManager[None]:
    """Held by everything that moves or deletes originals. The manifest is read once, changed
    in memory and saved after each file, so two runs at once would lose each other's entries.
    Clients hold the output folder's lock too, but two output folders can share one library."""
    folder = quarantine_root(library_root)
    return folder_lock(folder / LOCK_FILENAME, folder, action)


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _write_json_atomically(path: Path, data: dict[str, Any]) -> None:
    """Write to a temp file, flush it to disk, then swap it in: a crash leaves either the
    old file or the new one, never half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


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


def load_manifest(library_root: Path) -> list[Entry]:
    """Every entry ever recorded, oldest first. Empty if there is no quarantine yet."""
    path = quarantine_root(library_root) / MANIFEST_NAME
    data = _read_json(path)
    if data is None:
        return []
    try:
        return [Entry(**raw) for raw in data["entries"]]
    except (KeyError, TypeError) as exc:
        raise QuarantineError(
            f"{path} is damaged (bad entry: {exc}). Nothing was changed."
        ) from exc


def save_manifest(library_root: Path, entries: Sequence[Entry]) -> None:
    path = quarantine_root(library_root) / MANIFEST_NAME
    _write_json_atomically(
        path, {"version": _FORMAT_VERSION, "entries": [asdict(e) for e in entries]}
    )


def load_retention(library_root: Path) -> int | None:
    """The retention period in days, or None (the default: never purge)."""
    path = quarantine_root(library_root) / SETTINGS_NAME
    data = _read_json(path)
    if data is None:
        return None
    days = data.get("retention_days")
    if days is None:
        return None
    if not isinstance(days, int) or isinstance(days, bool) or days < 0:
        raise QuarantineError(f"{path}: retention_days must be a whole number of days or null")
    return days


def save_retention(library_root: Path, days: int | None) -> None:
    if days is not None and days < 0:
        raise ValueError("retention days must not be negative")
    path = quarantine_root(library_root) / SETTINGS_NAME
    _write_json_atomically(path, {"version": _FORMAT_VERSION, "retention_days": days})


def replaced_paths(library_root: Path) -> frozenset[str]:
    """Path keys of files that are clipdump replacements (replaced, purged or mid-replace),
    so compress never re-encodes them. Raises QuarantineError if the manifest is damaged."""
    live = (State.PENDING, State.REPLACED, State.PURGED)
    return frozenset(
        path_key(e.replacement) for e in load_manifest(library_root) if e.state in live
    )


# --- Planning a replace -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Candidate:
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
    library_root: Path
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
        """What the library shrinks by once the quarantined originals are purged."""
        return self.source_bytes - self.output_bytes


def _same_volume(a: Path, b: Path) -> bool:
    return a.stat().st_dev == b.stat().st_dev


def _durations_match(source: Path, output: Path) -> str | None:
    """None if both probe and their durations are within 0.5 s, else why not."""
    try:
        src, out = probe(source), probe(output)
    except ProbeError as exc:
        return f"could not be read ({exc})"
    check = check_duration(src.duration, out.duration, 0.5)
    return None if check.passed else f"lengths differ ({check.detail})"


def _check_record(record: CompressedOutput, root: Path, q_root: Path) -> Candidate | str:
    """A Candidate if this vault record can be replaced right now, else the reason not."""
    source = Path(record.source_root) / record.relative
    output = Path(record.output_path)
    if not output.is_absolute():
        # Recorded before 0.4.0 made every stored path absolute. Reading it from the current
        # folder could pick a different file, or store a path that restore cannot follow.
        return (
            f"its output was recorded as a relative path ({output}); to replace it, delete "
            "that output and compress the file again"
        )
    try:
        relative = source.resolve().relative_to(root)
    except ValueError:
        return f"it is outside the library root {root}"
    if path_key(source) != record.fingerprint.path_key:
        return "its recorded path does not match"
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
    if out_stat.st_size >= src_stat.st_size:
        return "the output is not smaller"
    if not _same_volume(source, output):
        return "the output is on a different drive (moving it would mean copying)"
    if not _same_volume(source, root if not q_root.exists() else q_root):
        return "the quarantine folder would be on a different drive"
    replacement = source.with_suffix(output.suffix)
    if path_key(replacement) != path_key(source) and replacement.exists():
        return f"{replacement} already exists"
    quarantined = q_root / relative
    if quarantined.exists():
        return f"{quarantined} already exists in the quarantine"
    why = _durations_match(source, output)
    if why is not None:
        return why
    return Candidate(
        source=source,
        output=output,
        replacement=replacement,
        quarantined=quarantined,
        source_bytes=src_stat.st_size,
        output_bytes=out_stat.st_size,
        source_mtime_ns=src_stat.st_mtime_ns,
    )


def plan_replace(library_root: Path, records: Iterable[CompressedOutput]) -> ReplacePlan:
    """Which vault-recorded outputs could replace their originals right now. Changes nothing.

    A record qualifies only if its original still has the size and mtime it had when it was
    compressed, its output still passes the resume check (the original's mtime, a duration
    within 0.5 s) and is smaller, both are on the library root's drive, and neither the
    quarantine slot nor the replacement path is taken.
    """
    root = Path(library_root).resolve()
    q_root = quarantine_root(root)
    already = replaced_paths(root)
    candidates: list[Candidate] = []
    skipped: list[Skipped] = []
    seen: set[str] = set()
    for record in records:  # newest first; only the newest record per file counts
        key = record.fingerprint.path_key
        if key in seen:
            continue
        seen.add(key)
        source = Path(record.source_root) / record.relative
        if key in already:
            continue  # this path is itself a replacement (or being replaced)
        if not source.exists() and not Path(record.output_path).exists():
            continue  # both gone: nothing to say
        result = _check_record(record, root, q_root)
        if isinstance(result, str):
            skipped.append(Skipped(source, result))
        else:
            candidates.append(result)
    return ReplacePlan(root, tuple(candidates), tuple(skipped))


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
        f"Type {CONFIRM_WORD!r} to move {len(plan.candidates)} original(s) into "
        f"{quarantine_root(plan.library_root)} and put the compressed files in their place: "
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
    with _locked(plan.library_root, "replace"):
        return _replace_all(plan, now or _now(), on_result)


def _replace_all(
    plan: ReplacePlan, now: datetime, on_result: Callable[[MoveResult], None] | None
) -> list[MoveResult]:
    root = plan.library_root
    entries = load_manifest(root)
    results: list[MoveResult] = []
    for candidate in plan.candidates:
        try:
            result = _replace_one(candidate, root, entries, now)
        except OSError as exc:
            # The manifest could not be written mid-way. Stop: every file moved so far is
            # recorded (at worst as "pending"), and `restore` can put any of them back.
            result = MoveResult(
                candidate.source,
                False,
                f"stopped: could not update the manifest ({exc}); run `clipdump restore` "
                "for this file if it is not in place",
            )
            results.append(result)
            if on_result is not None:
                on_result(result)
            break
        results.append(result)
        if on_result is not None:
            on_result(result)
    return results


def _replace_one(c: Candidate, root: Path, entries: list[Entry], now: datetime) -> MoveResult:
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
        save_manifest(root, entries)
    except OSError as exc:
        entries.pop()
        return MoveResult(c.source, False, f"skipped: could not write the manifest ({exc})")

    try:
        move_new(c.source, c.quarantined)
    except OSError as exc:
        entries.pop()
        save_manifest(root, entries)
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
                f"{c.quarantined}. Run `clipdump restore` to put it back.",
                entry,
            )
        entries.pop()
        save_manifest(root, entries)
        return MoveResult(c.source, False, f"rolled back: could not move the output ({exc})")

    # The output already carries the source's mtime (compress set it); set it again so the
    # replacement keeps it whatever happened to the output since.
    with contextlib.suppress(OSError):  # the swap itself succeeded either way
        os.utime(c.replacement, ns=(stat.st_atime_ns, c.source_mtime_ns))
    done = replace(entry, state=State.REPLACED)
    entries[-1] = done
    save_manifest(root, entries)
    return MoveResult(c.source, True, "replaced", done)


# --- Restoring --------------------------------------------------------------------------------


def _keys(entry: Entry) -> set[str]:
    return {path_key(entry.original), path_key(entry.replacement)}


def restore(
    library_root: Path,
    targets: Sequence[Path] | None = None,
    *,
    now: datetime | None = None,
) -> list[MoveResult]:
    """Put quarantined originals back. `targets` are original or replacement paths; None
    restores everything. Each replacement moves back to where the output came from (never
    over an existing file), then the original moves back to its own path. Never purges
    anything. Raises LockError if another run is using the quarantine."""
    root = Path(library_root).resolve()
    wanted = None if targets is None else {path_key(t) for t in targets}
    if not quarantine_root(root).is_dir():  # nothing was ever replaced: create nothing
        return _restore_all(root, [], wanted, now or _now())
    with _locked(root, "restore"):
        return _restore_all(root, load_manifest(root), wanted, now or _now())


def _restore_all(
    root: Path, entries: list[Entry], wanted: set[str] | None, moment: datetime
) -> list[MoveResult]:
    results: list[MoveResult] = []
    matched: set[str] = set()
    for index, entry in enumerate(entries):
        if wanted is not None:
            hits = wanted & _keys(entry)
            if not hits:
                continue
            matched |= hits
        if entry.state not in (State.REPLACED, State.PENDING):
            if wanted is not None and entry.state == State.PURGED:
                results.append(MoveResult(Path(entry.original), False, "the original was purged"))
            continue
        result = _restore_one(entry, moment)
        if result.entry is not None:
            entries[index] = result.entry
            save_manifest(root, entries)
        results.append(result)
    if wanted is not None:
        for key in sorted(wanted - matched):
            results.append(MoveResult(Path(key), False, "not found in the quarantine manifest"))
    return results


def _restore_one(entry: Entry, now: datetime) -> MoveResult:
    original, quarantined = Path(entry.original), Path(entry.quarantined)
    replacement, output = Path(entry.replacement), Path(entry.output)
    restored = replace(entry, state=State.RESTORED, restored_at=_stamp(now))
    if not quarantined.exists():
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
            return MoveResult(
                original, False, f"not restored: cannot move the replacement aside, {output} exists"
            )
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
    library_root: Path,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    only: frozenset[str] | None = None,
) -> PurgeReport:
    """Permanently delete quarantined originals older than the retention period.

    Does nothing at all unless the user set a retention period. An original is only deleted
    while its replacement is still good (see `_replacement_problem`), and only from inside the
    quarantine folder. `only` (entry ids) limits it to those entries:
    after a confirmation, exactly the files the user was shown. Raises LockError if another
    run is using the quarantine (never for a dry run, which only reads).
    """
    root = Path(library_root).resolve()
    if not quarantine_root(root).is_dir():
        return PurgeReport(None, (), dry_run)
    with contextlib.nullcontext() if dry_run else _locked(root, "purge"):
        return _purge(root, load_retention(root), now=now, dry_run=dry_run, only=only)


def retention_preview(
    library_root: Path, days: int | None, *, now: datetime | None = None
) -> PurgeReport:
    """A dry-run purge as if `days` were the retention period, without saving it: what
    setting that period would make due at once."""
    root = Path(library_root).resolve()
    if not quarantine_root(root).is_dir():
        return PurgeReport(days, (), True)
    return _purge(root, days, now=now, dry_run=True, only=None)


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
    root: Path,
    days: int | None,
    *,
    now: datetime | None,
    dry_run: bool,
    only: frozenset[str] | None,
) -> PurgeReport:
    """`purge` with the retention period given instead of read from the settings file."""
    q_root = quarantine_root(root)
    if days is None:
        return PurgeReport(None, (), dry_run)
    moment = now or _now()
    cutoff = moment - timedelta(days=days)
    entries = load_manifest(root)
    results: list[MoveResult] = []
    for index, entry in enumerate(entries):
        if entry.state != State.REPLACED or entry.replaced_time > cutoff:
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
        why = _replacement_problem(entry)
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
        save_manifest(root, entries)
        results.append(MoveResult(path, True, f"deleted {quarantined}", done))
    return PurgeReport(days, tuple(results), dry_run)


class PurgeRefused(QuarantineError):
    """The user did not confirm a purge (or could not be asked). Nothing was deleted."""


def purge_prompt(preview: PurgeReport) -> str:
    return (
        f"Type {PURGE_WORD!r} to permanently delete these {len(preview.removed)} quarantined "
        "original(s) now: "
    )


def confirm_and_purge(
    library_root: Path,
    preview: PurgeReport,
    *,
    confirm: Confirm | None,
    now: datetime | None = None,
) -> PurgeReport:
    """Ask, then purge exactly the files `preview` (a dry run) listed as deletable.

    Used when setting a retention period would delete files at once: refuses (PurgeRefused,
    nothing deleted) unless `confirm` returns the word `purge`, and when no `confirm`
    callback is given at all.
    """
    _require_purge_confirmation(preview, confirm)
    return purge(library_root, now=now, only=_ids(preview))


def confirm_and_set_retention(
    library_root: Path,
    days: int | None,
    preview: PurgeReport,
    *,
    confirm: Confirm | None,
    now: datetime | None = None,
) -> PurgeReport:
    """Set a new retention period, asking first if it makes originals due at once.

    `preview` is `retention_preview(library_root, days)`. If it would delete nothing, the
    period is simply saved. Otherwise the user must type `purge`; only then is the period
    saved and exactly the previewed files deleted. Refused or cancelled: PurgeRefused, and
    the previous period stays in place (nothing saved, nothing deleted).
    """
    if preview.removed:
        _require_purge_confirmation(preview, confirm)
    with _locked(Path(library_root).resolve(), "purge"):
        save_retention(library_root, days)
        if not preview.removed:
            return PurgeReport(days, (), dry_run=False)
        return purge(library_root, now=now, only=_ids(preview))


def _require_purge_confirmation(preview: PurgeReport, confirm: Confirm | None) -> None:
    if confirm is None:
        raise PurgeRefused("no way to ask for confirmation was given, so nothing was purged")
    if not _confirmed(purge_request(preview), confirm):
        raise PurgeRefused(f"you did not type {PURGE_WORD!r}, so nothing was purged")


def _ids(preview: PurgeReport) -> frozenset[str]:
    return frozenset(r.entry.id for r in preview.removed if r.entry is not None)


# --- Logging ----------------------------------------------------------------------------------


def log_to_vault(
    vault: Vault, library_root: Path, action: str, results: Sequence[MoveResult]
) -> str | None:
    """Log replace/restore/purge results in the vault, as a run of their own with one outcome
    per file (status `replaced`, `restored`, `purged` or `<action>-failed`). The vault is only a
    log here: returns a warning instead of raising if it cannot be written.
    """
    if not results:
        return None
    root = Path(library_root).resolve()
    status = {"replace": "replaced", "restore": "restored", "purge": "purged"}[action]
    try:
        run_id = vault.start_run(
            source_root=root, out_dir=root, preset=action, encoder="-", audio="-"
        )
        for r in results:
            entry = r.entry
            try:
                relative = r.path.resolve().relative_to(root)
            except ValueError:
                relative = Path(r.path.name)
            vault.record_outcome(
                run_id,
                Outcome(
                    fingerprint=Fingerprint(
                        path_key(r.path),
                        entry.original_bytes if entry else 0,
                        entry.original_mtime_ns if entry else 0,
                    ),
                    game=relative.parts[0] if len(relative.parts) > 1 else root.name,
                    relative=relative.as_posix(),
                    status=status if r.ok else f"{action}-failed",
                    preset=action,
                    encoder="-",
                    settings_key="quarantine",
                    detail=r.detail + (f" (quarantine: {entry.quarantined})" if entry else ""),
                    output_path=entry.replacement if entry else None,
                    output_bytes=entry.replacement_bytes if entry else None,
                ),
            )
        vault.finish_run(run_id, interrupted=False)
    except Exception as exc:  # the log must never turn a done move into an error
        return f"could not log to the vault: {exc}"
    return None
