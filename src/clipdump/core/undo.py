"""Undo compressing: the original is in its place again, and clipdump's copy is removed.

This is the only part of clipdump that removes a finished file it made (invariant 14):
- only after the caller's `confirm` callback said yes;
- only while the original is in its place, as it was. A replaced original is put back first;
- only a file that is provably `compress`'s copy of that clip;
- to the Recycle Bin. Where there is none, only after a second yes.
An original is never deleted, and it is only ever moved from quarantine back to its place.

Restoring and removing are one action with a journal, `<out>/.clipdump/undo.json`, written before
anything moves. After a crash, `resume_undo` finishes it and `cancel_undo` gives it up. Giving up
removes nothing and never puts an original back into quarantine: that would be replacing it, which
needs the typed word (invariant 7).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from clipdump.core import recycle
from clipdump.core.claims import Claims
from clipdump.core.lock import output_lock
from clipdump.core.outputs import is_compress_output, move_new
from clipdump.core.paths import path_key, write_json_atomically
from clipdump.core.probe import ProbeError, probe
from clipdump.core.quarantine import (
    Entry,
    MoveResult,
    QuarantineError,
    Skipped,
    State,
    _copy_address,
    _is_replacement,
    _locked,
    _replaced_from,
    _restore_one,
    load_manifest,
    save_manifest,
    taken,
)
from clipdump.core.scan import scan_layout
from clipdump.core.sources import (
    UPDATE_FIRST,
    Layout,
    SourcesError,
    load_layout,
    undo_journal_path,
)
from clipdump.core.verify import check_duration
from clipdump.core.volume import timestamp_tolerance_ns

_FORMAT_VERSION = 1
UNFINISHED = (
    "an Undo was not finished; finish it with `clipdump undo --resume` or give it up with "
    "`clipdump undo --cancel`"
)


class UndoError(Exception):
    """Undo cannot start. Nothing was changed."""


class UndoRefused(UndoError):
    """The user did not say yes (or could not be asked). Nothing was changed."""


@dataclass(frozen=True, slots=True)
class UndoItem:
    """One clip to undo. Paths are absolute."""

    original: Path
    copy: Path | None  # where the copy lies when it is removed; None: there is none to remove
    copy_bytes: int
    copy_mtime_ns: int
    original_bytes: int
    original_mtime_ns: int
    entry_id: str | None = None  # the manifest entry, if the original was replaced
    home: Path | None = None  # its game folder, whose quarantine holds the original
    no_bin: str = ""  # why the copy would be deleted for good
    permanent: bool = False  # the user said yes to that
    note: str = ""  # why a file is left where it is


@dataclass(frozen=True, slots=True)
class UndoPlan:
    out_dir: Path
    items: tuple[UndoItem, ...]
    skipped: tuple[Skipped, ...]

    @property
    def copy_bytes(self) -> int:
        return sum(i.copy_bytes for i in self.items if i.copy is not None)

    @property
    def replaced(self) -> int:
        return sum(1 for i in self.items if i.entry_id is not None)


Confirm = Callable[[UndoPlan], bool]
ConfirmPermanent = Callable[[Sequence[UndoItem]], bool]
OnResult = Callable[[MoveResult], None]


def is_unfinished(out_dir: Path | str) -> bool:
    return undo_journal_path(out_dir).exists()


# --- Planning ---------------------------------------------------------------------------------


def _layout(out_dir: Path | str) -> Layout:
    try:
        layout = load_layout(out_dir)
    except SourcesError as exc:
        raise UndoError(str(exc)) from exc
    if layout.needs_update:
        raise UndoError(UPDATE_FIRST)
    return layout


def _matches(path: Path, size: int, mtime_ns: int) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    return (stat.st_size, stat.st_mtime_ns) == (size, mtime_ns)


def _not_our_copy(original: Path, copy: Path, mtime_ns: int) -> str:
    """Why `copy` is not provably the copy `compress` made of `original`, or "" if it is."""
    try:
        stat = copy.stat()
        if abs(stat.st_mtime_ns - mtime_ns) > timestamp_tolerance_ns(copy):
            return "its modified time does not match the original's"
        if os.path.samefile(original, copy):
            return "it is the original itself"
        source, made = probe(original), probe(copy)
    except (OSError, ProbeError) as exc:
        return f"it could not be compared with the original ({exc})"
    if not is_compress_output(made):
        return "it does not carry the tag of a compressed copy"
    check = check_duration(source.duration, made.duration, 0.5)
    return "" if check.passed else f"its length differs ({check.detail})"


def _not_replacement(entry: Entry, copy: Path) -> str:
    """The same for the copy of a replaced original, which is in quarantine."""
    try:
        if abs(copy.stat().st_mtime_ns - entry.original_mtime_ns) > timestamp_tolerance_ns(copy):
            return "its modified time does not match the original's"
        made = probe(copy)
    except (OSError, ProbeError) as exc:
        return f"it could not be read ({exc})"
    return "" if is_compress_output(made) else "it does not carry the tag of a compressed copy"


_ONLY_FILE = "so the compressed copy is the only file left and is kept"


def _plan_replaced(entry: Entry, home: Path, layout: Layout) -> UndoItem | str:
    original, quarantined = Path(entry.original), Path(entry.quarantined)
    if not quarantined.is_file() and not _matches(
        original, entry.original_bytes, entry.original_mtime_ns
    ):
        return f"the quarantined original {quarantined} is missing, {_ONLY_FILE}"
    replacement, output = Path(entry.replacement), Path(entry.output)
    copy: Path | None = None
    note = ""
    found: Path | None = None
    if _is_replacement(entry, replacement):
        found, copy = replacement, _copy_address(entry, layout)
    elif output.is_file():  # a replace that was cut short before the copy moved
        found = copy = output
    elif replacement.is_file() and replacement != original:
        note = f"{replacement} changed since it was put in place, so it is kept"
    size = mtime = 0
    if found is not None:
        note = _not_replacement(entry, found)
        if note:
            copy, note = None, f"the copy is kept: {note}"
        else:
            stat = found.stat()
            size, mtime = stat.st_size, stat.st_mtime_ns
    no_bin = "" if copy is None else recycle.bin_problem(copy, size)
    return UndoItem(
        original,
        copy,
        size,
        mtime,
        entry.original_bytes,
        entry.original_mtime_ns,
        entry.id,
        home,
        no_bin,
        note=note,
    )


def _plan_in_place(original: Path, layout: Layout, claims: Claims) -> UndoItem | str | None:
    """None: the clip has no compressed copy."""
    place = layout.place_of(original) if layout.game_folder(original.parent) else None
    if place is None:
        return "it is not in any of the source folders, or its game has no name of its own"
    if not place.is_file():
        return None
    if not original.is_file():
        return f"the original is not there, {_ONLY_FILE}"
    problem = claims.problem(original)
    if problem:  # the file at that place is another clip's, or nobody's
        return problem
    stat = original.stat()
    why = _not_our_copy(original, place, stat.st_mtime_ns)
    if why:
        return f"{place} is kept: {why}"
    made = place.stat()
    return UndoItem(
        original,
        place,
        made.st_size,
        made.st_mtime_ns,
        stat.st_size,
        stat.st_mtime_ns,
        no_bin=recycle.bin_problem(place, made.st_size),
    )


def _game_folders(layout: Layout, games: Iterable[str]) -> set[Path]:
    folders: set[Path] = set()
    for name in games:
        found = layout.folders_called(name)
        if not found:
            raise UndoError(f"no game is called {name!r}")
        folders.update(found)
    return folders


def plan_undo(
    out_dir: Path | str,
    files: Sequence[Path] | None = None,
    games: Sequence[str] | None = None,
) -> UndoPlan:
    """What undoing these clips (original or replacement paths), or all clips of these games,
    would do. Changes nothing. Raises UndoError or QuarantineError."""
    layout = _layout(out_dir)
    if is_unfinished(layout.out_dir):
        raise UndoError(UNFINISHED)
    manifests = [(home, load_manifest(home)) for home in layout.quarantine_homes()]
    live = [
        (home, e)
        for home, entries in manifests
        for e in entries
        if e.state in (State.PENDING, State.REPLACED, State.PURGED)
    ]
    by_path: dict[str, tuple[Path, Entry]] = {}
    for home, entry in sorted(live, key=lambda pair: pair[1].replaced_at):
        by_path[path_key(entry.original)] = by_path[path_key(entry.replacement)] = (home, entry)
    claims = Claims(layout, taken(layout, [e for _, e in live]))

    targets = [Path(f).resolve() for f in files or ()]
    if games:
        folders = _game_folders(layout, games)
        targets += [v.path for v in scan_layout(layout) if v.game_folder in folders]
        targets += [
            Path(e.original)
            for _, e in live
            if _replaced_from(e, layout.out_dir)
            and layout.game_folder(Path(e.original).parent) in folders
        ]
    named = {path_key(f) for f in files or ()}
    items: list[UndoItem] = []
    skipped: list[Skipped] = []
    seen: set[str] = set()
    for target in targets:
        found = by_path.get(path_key(target))
        key = found[1].id if found else path_key(target)
        if key in seen:
            continue
        seen.add(key)
        result: UndoItem | str | None
        if found is None:
            result = _plan_in_place(target, layout, claims)
        elif not _replaced_from(found[1], layout.out_dir):
            result = "it was replaced from another output folder; use that one"
        elif found[1].state == State.PURGED:
            result = f"its original was deleted from quarantine, {_ONLY_FILE}"
        else:
            result = _plan_replaced(found[1], found[0], layout)
        if isinstance(result, UndoItem):
            items.append(result)
        elif result is not None:
            skipped.append(Skipped(target, result))
        elif path_key(target) in named:
            missing = "" if target.is_file() else " (and the file is not there)"
            skipped.append(Skipped(target, f"it has no compressed copy{missing}"))
    return UndoPlan(layout.out_dir, tuple(items), tuple(skipped))


# --- The journal ------------------------------------------------------------------------------


def _write_journal(out: Path, items: Sequence[UndoItem]) -> None:
    rows = [
        {k: str(v) if isinstance(v, Path) else v for k, v in asdict(item).items()} for item in items
    ]
    try:
        write_json_atomically(undo_journal_path(out), {"version": _FORMAT_VERSION, "items": rows})
    except OSError as exc:
        raise UndoError(f"could not write the journal ({exc}). Nothing was changed.") from exc


def _read_journal(out: Path) -> list[UndoItem]:
    path = undo_journal_path(out)
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != _FORMAT_VERSION:
            raise ValueError(f"unknown version {data['version']}")
        items: list[UndoItem] = []
        for row in data["items"]:
            for name in ("original", "copy", "home"):
                if row[name] is not None:
                    row[name] = Path(row[name])
                    if not row[name].is_absolute():
                        raise ValueError(f"not a full path: {row[name]}")
            items.append(UndoItem(**row))
        return items
    except FileNotFoundError:
        raise UndoError("there is no unfinished Undo") from None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UndoError(
            f"{path} is damaged ({exc}). Nothing was changed. Every original is in its place or "
            "still in quarantine; `clipdump restore` puts it back. Then delete that file."
        ) from exc


# --- Doing it ---------------------------------------------------------------------------------


def undo(
    plan: UndoPlan,
    *,
    confirm: Confirm | None,
    confirm_permanent: ConfirmPermanent | None = None,
    on_result: OnResult | None = None,
) -> list[MoveResult]:
    """Ask, then undo. Refuses (UndoRefused, nothing changed) unless `confirm` says yes. Copies
    on drives without a Recycle Bin are asked about once more; if that answer is no, those clips
    are not undone at all. Both questions come before anything moves. Raises LockError."""
    if confirm is None or not confirm(plan):
        raise UndoRefused("nothing was changed")
    items = list(plan.items)
    declined: list[MoveResult] = []
    without = [i for i in items if i.no_bin and i.copy is not None]
    if without:
        if confirm_permanent is not None and confirm_permanent(without):
            items = [replace(i, permanent=True) if i in without else i for i in items]
        else:
            items = [i for i in items if i not in without]
            declined = [
                MoveResult(i.original, False, f"not undone: {i.no_bin}; nothing was changed")
                for i in without
            ]
    if on_result is not None:
        for result in declined:
            on_result(result)
    if not items:
        return declined
    with output_lock(plan.out_dir, "undo"):
        layout = _layout(plan.out_dir)
        if is_unfinished(plan.out_dir):
            raise UndoError(UNFINISHED)
        _write_journal(plan.out_dir, items)
        return declined + _run(layout, items, on_result)


def resume_undo(out_dir: Path | str, *, on_result: OnResult | None = None) -> list[MoveResult]:
    """Finish an Undo that was cut short. The user said yes to it before it started."""
    out = Path(out_dir).resolve()
    with output_lock(out, "undo"):
        layout = _layout(out)
        return _run(layout, _read_journal(out), on_result)


def _homes(items: Iterable[UndoItem]) -> list[Path]:
    return [i.home for i in items if i.home is not None]


def _run(layout: Layout, items: Sequence[UndoItem], on_result: OnResult | None) -> list[MoveResult]:
    results: list[MoveResult] = []
    now = datetime.now(UTC)
    with _locked(_homes(items), "undo"):
        for item in items:
            try:
                result = _undo_one(item, layout, now)
            except (OSError, QuarantineError) as exc:
                # The journal stays, so it can be finished once the problem is gone.
                result = MoveResult(item.original, False, f"stopped: {exc}. {UNFINISHED}")
                results.append(result)
                if on_result is not None:
                    on_result(result)
                return results
            results.append(result)
            if on_result is not None:
                on_result(result)
        undo_journal_path(layout.out_dir).unlink(missing_ok=True)
    return results


def _entry_of(item: UndoItem) -> tuple[list[Entry], int]:
    assert item.home is not None
    entries = load_manifest(item.home)
    for index, entry in enumerate(entries):
        if entry.id == item.entry_id:
            return entries, index
    raise QuarantineError(f"the record of {item.original} is no longer in the quarantine")


def _undo_one(item: UndoItem, layout: Layout, now: datetime) -> MoveResult:
    done: Entry | None = None
    if item.entry_id is not None:
        assert item.home is not None
        entries, index = _entry_of(item)
        entry = entries[index]
        if entry.state in (State.REPLACED, State.PENDING):
            restored = _restore_one(entry, layout, now)
            if restored.entry is not None:
                entries[index] = restored.entry
                save_manifest(item.home, entries)
            if not restored.ok:
                return MoveResult(item.original, False, restored.detail)
            done = restored.entry
        elif entry.state == State.PURGED:
            return MoveResult(
                item.original, False, f"the original was deleted from quarantine, {_ONLY_FILE}"
            )
        else:
            done = entry
    back = "original put back; " if item.entry_id is not None else ""
    if item.copy is None:
        return MoveResult(item.original, True, back + (item.note or "no copy to remove"), done)
    ok, detail = _remove_copy(item, item.copy, layout.out_dir)
    return MoveResult(item.original, ok, back + detail, done)


def _remove_copy(item: UndoItem, copy: Path, out: Path) -> tuple[bool, str]:
    """The only place that removes a file clipdump made. Every check is made again here, right
    before it: the plan may be minutes (or a crash) old."""
    if not copy.exists():
        return True, "the copy is already gone"
    if not copy.resolve().is_relative_to(out):
        return False, f"{copy} is kept: it is not inside the output folder"
    if not _matches(item.original, item.original_bytes, item.original_mtime_ns):
        return False, f"{copy} is kept: the original is not in its place as it was"
    if os.path.samefile(item.original, copy):
        return False, f"{copy} is kept: it is the original itself"
    if not _matches(copy, item.copy_bytes, item.copy_mtime_ns):
        return False, f"{copy} is kept: it changed since you were asked"
    try:
        if item.permanent:
            copy.unlink()
            done = "copy deleted permanently"
        else:
            problem = recycle.bin_problem(copy, item.copy_bytes)
            if problem:
                return False, f"{copy} is kept: {problem}"
            recycle.send_to_bin(copy)
            done = "copy moved to the Recycle Bin"
    except OSError as exc:
        return False, f"{copy} is kept: {exc}"
    _remove_empty(copy.parent, out)
    return True, done


def _remove_empty(folder: Path, out: Path) -> None:
    """Tidy folders of the output folder that are empty now. Never the output folder itself."""
    while folder != out and folder.is_relative_to(out):
        try:
            folder.rmdir()  # fails unless empty
        except OSError:
            return
        folder = folder.parent


# --- Giving up --------------------------------------------------------------------------------


def cancel_undo(out_dir: Path | str) -> list[MoveResult]:
    """Give up an unfinished Undo. Removes nothing. A clip whose original is still in quarantine
    stays replaced (its copy goes back into place); one whose original is back stays back. What
    was removed already stays removed. Raises LockError.

    The results are the clips that were replaced, each with its record: see `still_replaced`."""
    out = Path(out_dir).resolve()
    with output_lock(out, "undo"):
        items = _read_journal(out)
        results: list[MoveResult] = []
        with _locked(_homes(items), "undo"):
            for item in items:
                if item.entry_id is not None:
                    results.append(_give_up(item))
            undo_journal_path(out).unlink(missing_ok=True)
        return results


def still_replaced(result: MoveResult) -> bool:
    """After `cancel_undo`: the original is still in quarantine, not back in its place."""
    entry = result.entry
    return entry is not None and entry.state in (State.REPLACED, State.PENDING)


def _give_up(item: UndoItem) -> MoveResult:
    assert item.home is not None
    entries, index = _entry_of(item)
    entry = entries[index]
    original, replacement = Path(entry.original), Path(entry.replacement)
    if entry.state not in (State.REPLACED, State.PENDING):
        return MoveResult(original, True, "the original is in its place and stays there", entry)
    if not Path(entry.quarantined).is_file():  # it went back just before the crash
        entries[index] = replace(entry, state=State.RESTORED)
        save_manifest(item.home, entries)
        back = "the original is in its place and stays there"
        return MoveResult(original, True, back, entries[index])
    moved = (
        item.copy is not None
        and not replacement.exists()
        and _matches(item.copy, item.copy_bytes, item.copy_mtime_ns)
    )
    if moved:
        assert item.copy is not None
        try:
            move_new(item.copy, replacement)
        except OSError as exc:
            return MoveResult(
                original, False, f"the original is safe in quarantine; {item.copy}: {exc}", entry
            )
    return MoveResult(original, True, "still replaced, as before", entry)
