"""Move finished copies inside an output folder when their addresses change.

Two things change addresses: the one-time update of an output folder made by clipdump 0.4 or
older (whose paths followed a "library root"), and an edit of the source folders that splits or
joins games. Both work the same way:

1. `plan_*` works out which files move. It changes nothing.
2. The client shows the plan and asks. Nothing here asks; `apply` is only called after a yes.
3. `apply` writes a journal, moves the files, records the new layout, removes the journal.

The rules (invariant 2): every move is a rename inside the output folder that refuses an
existing target (`outputs.move_new`), so nothing is copied, overwritten or deleted, and the
modified time, which the resume check needs, stays. Sources and quarantines are never touched.

**Crash safety.** The journal lists every move with the file's size and modified time, and is
on disk before the first move. Each file is therefore either at its old path or at its new one,
and the journal says which file it is, so `resume` can finish the job and `rollback` can undo
it however far it got. Until one of them is done, compress, replace and purge are off. The
identity matters: with a game folder that contains a folder of its own name, one file's old
path is another file's new path, and "something exists there" would not say which one it is.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from clipdump.core.cancel import CancelToken, check
from clipdump.core.lock import output_lock
from clipdump.core.outputs import OUTPUT_TAG, move_new
from clipdump.core.paths import (
    SKIP_DIRS,
    VIDEO_EXTENSIONS,
    is_video,
    output_filename,
    path_key,
    write_json_atomically,
)
from clipdump.core.probe import ProbeError, probe
from clipdump.core.quarantine import QuarantineError, legacy_retention
from clipdump.core.sources import (
    Detection,
    Kind,
    Layout,
    SourcesError,
    detect_kind,
    journal_path,
    layout_from_json,
    layout_to_json,
    load_layout,
    marker_path,
    read_marker,
    save_layout,
    sources_path,
)
from clipdump.core.vault import Vault, VaultError, default_vault_path
from clipdump.core.volume import timestamp_tolerance_ns

_FORMAT_VERSION = 1


class MigrationError(Exception):
    """The move cannot be planned, or its journal cannot be used. Says what was changed."""


@dataclass(frozen=True, slots=True)
class Move:
    """One finished copy, from its old to its new path (both relative to the output folder)."""

    old: Path
    new: Path
    size: int
    mtime_ns: int


@dataclass(frozen=True, slots=True)
class Left:
    """A video that stays where it is, and why."""

    path: Path
    reason: str


@dataclass(frozen=True, slots=True)
class MovePlan:
    out_dir: Path
    layout: Layout  # what is recorded once the files have moved
    moves: tuple[Move, ...]  # in an order in which no target is taken by a later move's file
    left: tuple[Left, ...] = ()
    before: dict[str, Any] = field(default_factory=dict)  # what is recorded now, for an undo

    @property
    def bytes(self) -> int:
        return sum(m.size for m in self.moves)


@dataclass(frozen=True, slots=True)
class MoveReport:
    moved: int  # files now at their new path (for a rollback: back at their old one)
    problems: tuple[Left, ...]  # files that stayed, and why


# --- Planning ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OldLayout:
    """What an output folder made by clipdump 0.4 or older was made from."""

    root: Path
    found: Detection  # what the old library root looks like
    connected: bool  # False: the root is not there, so `found` was guessed from the copies


def old_layout(out_dir: Path | str, root: Path | None = None) -> OldLayout | None:
    """The old library root of an output folder that needs the update, or None. `root` names
    it for a folder made by v0.1, which did not record one."""
    out = Path(out_dir).resolve()
    layout = _load(out)
    if root is None:
        root = layout.legacy_root
    elif layout.sources and layout.legacy_root is None:
        raise MigrationError(f"{out} already has the new layout. Nothing was changed.")
    if root is None:
        return None
    root = Path(root).resolve()
    if root.is_dir():
        return OldLayout(root, detect_kind(root, exclude=out), True)
    # Copies of a game folder's own clips lie directly in the output folder.
    found = detect_kind(out)
    kind = Kind.GAME if found.loose else Kind.COLLECTION
    return OldLayout(root, replace(found, kind=kind, sure=False), False)


def plan_update(
    out_dir: Path | str,
    kind: Kind,
    *,
    root: Path | None = None,
    name: str | None = None,
    cancel: CancelToken | None = None,
) -> MovePlan:
    """The one-time update: what moves if the old library root is listed as `kind`. `name` is
    the output name of the root's own game, if it should not be the folder's name."""
    old = old_layout(out_dir, root)
    if old is None:
        raise MigrationError(f"{out_dir} does not need an update. Nothing was changed.")
    out = Path(out_dir).resolve()
    if journal_path(out).exists():
        raise MigrationError("an earlier update was interrupted: finish or undo that first")
    try:
        days = legacy_retention(old.root)
    except QuarantineError as exc:
        raise MigrationError(str(exc)) from exc
    layout = Layout(out, retention_days=days).with_source(old.root, kind)
    if name is not None:
        try:
            layout = layout.with_name(old.root, name)
        except SourcesError as exc:
            raise MigrationError(str(exc)) from exc
    return _plan(layout, lambda relative: old.root / relative, cancel)


def plan_edit(new: Layout, *, cancel: CancelToken | None = None) -> MovePlan:
    """What moves if `new` replaces the recorded layout of its output folder."""
    old = _load(new.out_dir)
    if old.needs_update:
        raise MigrationError("this output folder has to be updated first. Nothing was changed.")
    # The names in use now, so that an edit cannot hand one to another folder.
    folders = {old.name_of(f).name.casefold(): f for f in old.game_folders()}
    folders |= {g.output.casefold(): g.folder for g in old.games}

    def clip_of(relative: Path) -> Path | None:
        folder = folders.get(relative.parts[0].casefold()) if len(relative.parts) > 1 else None
        return None if folder is None else folder.joinpath(*relative.parts[1:])

    return _plan(new, clip_of, cancel)


def _plan(
    layout: Layout, clip_of: Callable[[Path], Path | None], cancel: CancelToken | None
) -> MovePlan:
    """`clip_of` says which clip a copy at a relative path was made from in the old layout
    (apart from the extension, which the copy may have changed)."""
    out = layout.out_dir
    wanted: dict[Path, Move] = {}
    left: list[Left] = []
    folders: set[Path] = set()
    for relative in _videos(out):
        check(cancel)
        clip = clip_of(relative)
        folder = None if clip is None else layout.game_folder(clip.parent)
        if clip is None or folder is None:
            continue  # nothing says it belongs anywhere else
        name = layout.name_of(folder)
        inside = clip.relative_to(folder)
        new = Path(name.name) / inside.with_name(output_filename(inside.name))
        if new == relative and not name.problem:
            folders.add(folder)
            continue
        if not _is_copy(out / relative, clip):
            left.append(Left(relative, "clipdump did not make it"))
        elif name.problem:
            left.append(Left(relative, name.problem))
        else:
            folders.add(folder)
            stat = (out / relative).stat()
            wanted[relative] = Move(relative, new, stat.st_size, stat.st_mtime_ns)
    moves, blocked = _in_order(wanted, out)
    recorded = layout.with_recorded(sorted(folders))
    return MovePlan(out, recorded, tuple(moves), tuple(left + blocked), _recorded(out))


def _recorded(out: Path) -> dict[str, Any]:
    """What the output folder says about its layout right now."""
    try:
        root = read_marker(out)
        has_sources = sources_path(out).exists()
        return {
            "library_root": None if root is None else str(root),
            "layout": layout_to_json(load_layout(out)) if has_sources else None,
        }
    except SourcesError as exc:
        raise MigrationError(str(exc)) from exc


def _record_again(out: Path, before: dict[str, Any]) -> None:
    """Put back what `_recorded` returned."""
    if before["layout"] is not None:
        write_json_atomically(sources_path(out), before["layout"])
    if before["library_root"] is not None:
        marker = {"version": 1, "library_root": before["library_root"]}
        write_json_atomically(marker_path(out), marker)
    if before["layout"] is None:  # last: until here the folder must not look up to date
        if before["library_root"] is None:
            marker_path(out).unlink(missing_ok=True)
        sources_path(out).unlink(missing_ok=True)


def _videos(out: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(out):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in SKIP_DIRS)
        for name in sorted(filenames):
            if is_video(name):
                yield Path(dirpath, name).relative_to(out)


def _is_copy(output: Path, clip: Path) -> bool:
    """Is this video the compressed copy of the clip at `clip` (whatever its extension)? By
    the modified time that compress gives every copy, or, if the original is gone, by the tag."""
    mtime = output.stat().st_mtime_ns
    for suffix in (clip.suffix, *sorted(VIDEO_EXTENSIONS)):
        candidate = clip.with_suffix(suffix)
        if output_filename(candidate.name).casefold() != output_filename(output.name).casefold():
            continue
        try:
            if abs(candidate.stat().st_mtime_ns - mtime) <= timestamp_tolerance_ns(output):
                return True
        except OSError:
            continue
    try:
        return probe(output).tags.get(OUTPUT_TAG, "").startswith("compress")
    except ProbeError:
        return False


def _in_order(wanted: dict[Path, Move], out: Path) -> tuple[list[Move], list[Left]]:
    """Order the moves so each target is free by the time it is needed: if a file that moves
    away itself is in the way, it goes first. A target that stays taken keeps the file out."""
    by_key = {path_key(out / old): move for old, move in wanted.items()}
    state: dict[str, bool | None] = {}  # None: being looked at; True: moves; False: stays
    moves: list[Move] = []
    left: list[Left] = []

    def visit(move: Move) -> bool:
        key = path_key(out / move.old)
        if key in state:
            return state[key] is True
        state[key] = None
        target = path_key(out / move.new)
        ok = visit(by_key[target]) if target in by_key else not (out / move.new).exists()
        if ok and target not in taken:
            taken.add(target)
            moves.append(move)
            state[key] = True
        else:
            left.append(Left(move.old, f"{move.new} already exists"))
            state[key] = False
        return state[key] is True

    taken: set[str] = set()
    for move in wanted.values():
        visit(move)
    return moves, left


# --- Moving -----------------------------------------------------------------------------------


OnMove = Callable[[int, int, Move], None]


def apply(plan: MovePlan, *, on_move: OnMove | None = None) -> MoveReport:
    """Carry out a plan the user said yes to. Cannot be cancelled: renames take moments, and a
    half-moved folder would have to be finished anyway."""
    out = plan.out_dir
    with output_lock(out, "update"):
        if journal_path(out).exists():
            raise MigrationError("an earlier update was interrupted: finish or undo that first")
        if _recorded(out) != plan.before:
            raise MigrationError("the folders were changed since this was planned; try again")
        if not plan.moves:
            _finish(out, plan.layout)
            return MoveReport(0, ())
        journal = {
            "version": _FORMAT_VERSION,
            "moves": [
                {"old": str(m.old), "new": str(m.new), "size": m.size, "mtime_ns": m.mtime_ns}
                for m in plan.moves
            ],
            "layout": layout_to_json(plan.layout),
            "before": plan.before,
        }
        try:
            write_json_atomically(journal_path(out), journal)
        except OSError as exc:
            raise MigrationError(
                f"could not write the journal ({exc}). Nothing was moved."
            ) from exc
        return _forward(out, list(plan.moves), plan.layout, on_move)


def is_interrupted(out_dir: Path | str) -> bool:
    return journal_path(Path(out_dir).resolve()).exists()


def resume(out_dir: Path | str, *, on_move: OnMove | None = None) -> MoveReport:
    """Finish an interrupted move. The user said yes to it before it started."""
    out = Path(out_dir).resolve()
    with output_lock(out, "update"):
        moves, layout, _before = _read_journal(out)
        return _forward(out, moves, layout, on_move)


def rollback(out_dir: Path | str) -> MoveReport:
    """Undo an interrupted move: every file back to its old path, and the old layout stays."""
    out = Path(out_dir).resolve()
    with output_lock(out, "update"):
        moves, _layout, before = _read_journal(out)
        back = [Move(m.new, m.old, m.size, m.mtime_ns) for m in reversed(moves)]
        moved, problems = _move_all(out, back, None)
        # The new layout may be on disk already if the crash came at the very end.
        try:
            _record_again(out, before)
            journal_path(out).unlink()
        except OSError as exc:
            raise MigrationError(
                f"the files are back, but the old layout could not be recorded ({exc}); try again"
            ) from exc
        return MoveReport(moved, problems)


def _forward(out: Path, moves: list[Move], layout: Layout, on_move: OnMove | None) -> MoveReport:
    moved, problems = _move_all(out, moves, on_move)
    _finish(out, layout)
    return MoveReport(moved, problems)


def _move_all(out: Path, moves: list[Move], on_move: OnMove | None) -> tuple[int, tuple[Left, ...]]:
    moved = 0
    problems: list[Left] = []
    for index, move in enumerate(moves, start=1):
        if on_move is not None:
            on_move(index, len(moves), move)
        why = _move_one(out, move)
        if why is None:
            moved += 1
        else:
            problems.append(Left(move.old, why))
    for folder in {m.old.parent for m in moves}:
        _remove_empty(out, folder)
    return moved, tuple(problems)


def _move_one(out: Path, move: Move) -> str | None:
    """None if the file is at its new path now (or was already), else why not."""
    old, new = out / move.old, out / move.new
    if _is_file_of(new, move):
        return None
    if not _is_file_of(old, move):
        return "it is gone, or was changed since the plan"
    try:
        new.parent.mkdir(parents=True, exist_ok=True)
        move_new(old, new)
    except FileExistsError:
        return f"{move.new} already exists"
    except OSError as exc:
        return f"could not be moved ({exc})"
    return None


def _is_file_of(path: Path, move: Move) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    return (stat.st_size, stat.st_mtime_ns) == (move.size, move.mtime_ns)


def _remove_empty(out: Path, folder: Path) -> None:
    """Tidy folders that the move emptied. Only ever removes empty ones, never `out`."""
    while folder.parts:
        try:
            (out / folder).rmdir()
        except OSError:
            return
        folder = folder.parent


def _finish(out: Path, layout: Layout) -> None:
    """Record the new layout, then drop the journal. In this order: if the computer stops in
    between, the journal is still there and the next run goes through it again."""
    try:
        save_layout(replace(layout, legacy_root=None, interrupted=False))
        journal_path(out).unlink(missing_ok=True)
    except (SourcesError, OSError) as exc:
        raise MigrationError(f"the files have moved, but: {exc}. Run the update again.") from exc
    # Old vaults are read-only for the Overview and Savings pages until something opens them
    # for writing, which upgrades them. A vault problem never matters to the files.
    path = default_vault_path(out)
    if path.is_file():
        with contextlib.suppress(VaultError):
            Vault.open(path).close()


def _read_journal(out: Path) -> tuple[list[Move], Layout, dict[str, Any]]:
    path = journal_path(out)
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != _FORMAT_VERSION:
            raise ValueError(f"unknown version {data['version']}")
        moves = [
            Move(_inside(m["old"]), _inside(m["new"]), int(m["size"]), int(m["mtime_ns"]))
            for m in data["moves"]
        ]
        before = {key: data["before"][key] for key in ("library_root", "layout")}
        return moves, layout_from_json(out, data["layout"], str(path)), before
    except FileNotFoundError:
        raise MigrationError("there is no interrupted update to finish or undo") from None
    except (OSError, ValueError, KeyError, TypeError, SourcesError) as exc:
        raise MigrationError(
            f"{path} is damaged ({exc}). Nothing was changed. The copies are all in the output "
            "folder, at their old or new path; after moving them back by hand, delete that file."
        ) from exc


def _inside(text: Any) -> Path:
    """A journal path must stay inside the output folder, whatever the file says."""
    path = Path(str(text))
    if path.is_absolute() or path.drive or not path.parts or ".." in path.parts:
        raise ValueError(f"not a path inside the output folder: {text!r}")
    return path


def _load(out: Path) -> Layout:
    try:
        return load_layout(out)
    except SourcesError as exc:
        raise MigrationError(str(exc)) from exc
