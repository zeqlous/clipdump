"""Move finished copies inside an output folder when their addresses change.

Two things change addresses: the one-time update of an output folder made by clipdump 0.4 or
older (whose paths followed a "library root"), and an edit of the source folders, such as
merging or separating games. Both work the same way:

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

**Games with several folders.** A copy in their shared folder can be from any of them. It goes
where the clip it belongs to goes (`Claims.owners`); if that cannot be told, it stays. A copy also
stays if another clip wants its new path: it could take a place that a later restore needs. Both
are listed in `MovePlan.left`, and separating the folders again makes such a copy count as before.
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
from clipdump.core.claims import Claims, slot
from clipdump.core.lock import output_lock
from clipdump.core.outputs import OUTPUT_TAG, move_new
from clipdump.core.paths import (
    SYSTEM_DIRS,
    is_video,
    output_filename,
    path_key,
    write_json_atomically,
)
from clipdump.core.probe import ProbeError, probe
from clipdump.core.quarantine import QuarantineError, legacy_retention, replacements, taken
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
    undo_journal_path,
    write_sources,
)
from clipdump.core.vault import Vault, VaultError, default_vault_path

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
    before = _recorded(out)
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
    return _plan(layout, lambda relative: [old.root / relative], before, cancel)


def plan_edit(new: Layout, *, cancel: CancelToken | None = None) -> MovePlan:
    """What moves if `new` replaces the recorded layout of its output folder. The retention period
    and the exclusions stay as they are recorded now, whatever `new` says. Raises MigrationError
    if the folders were changed since the list that `new` is an edit of was read."""
    before = _recorded(new.out_dir)  # first, so that `apply` notices any change from here on
    old = _load(new.out_dir)
    if old.needs_update:
        raise MigrationError("this output folder has to be updated first. Nothing was changed.")
    if new.as_read is not None and new.as_read != old.folder_list:
        raise MigrationError(
            "the list of folders was changed since it was read. Nothing was changed; try again."
        )
    new = new.with_choices_of(old)
    folders = old.folders_by_name()  # whose copies are in which folder now

    def clips_of(relative: Path) -> list[Path]:
        if len(relative.parts) < 2:
            return []
        found = folders.get(relative.parts[0].casefold(), [])
        return [folder.joinpath(*relative.parts[1:]) for folder in found]

    return _plan(new, clips_of, before, cancel)


@dataclass(frozen=True, slots=True)
class _Place:
    """Where the new layout puts the copy of one clip."""

    folder: Path  # its game folder
    path: Path  # relative to the output folder
    problem: str  # why the game has no usable name

    def is_at(self, relative: Path) -> bool:
        return self.path == relative and not self.problem


def _place(layout: Layout, clip: Path) -> _Place | None:
    """None: the clip is in no source folder, so nothing says that its copy belongs elsewhere."""
    folder = layout.game_folder(clip.parent)
    if folder is None:
        return None
    name = layout.name_of(folder)
    inside = clip.relative_to(folder)
    path = Path(name.name) / inside.with_name(output_filename(inside.name))
    return _Place(folder, path, name.problem)


def _plan(
    layout: Layout,
    clips_of: Callable[[Path], list[Path]],
    before: dict[str, Any],
    cancel: CancelToken | None,
) -> MovePlan:
    """`clips_of` says which clips a copy at a relative path can have been made from in the old
    layout: one per folder of its game (apart from the extension, which the copy may have
    changed)."""
    out = layout.out_dir
    try:
        claims = Claims(layout, taken(layout, replacements(layout.quarantine_homes()).values()))
    except QuarantineError as exc:
        raise MigrationError(str(exc)) from exc
    wanted: dict[Path, Move] = {}
    left: list[Left] = []
    folders: set[Path] = set()

    for relative in _videos(out):
        check(cancel)
        places = {clip: _place(layout, clip) for clip in clips_of(relative)}
        known = [p for p in places.values() if p is not None]  # the others stay where they are
        here = {p.folder for p in known if p.is_at(relative)}
        if all(p.is_at(relative) for p in known):
            folders |= here
            continue
        origins = _origins(claims, out / relative, list(places))
        if not origins and not _has_tag(out / relative):
            left.append(Left(relative, "clipdump did not make it"))
            continue
        if len({None if p is None else (p.path, p.problem) for p in places.values()}) > 1:
            # The folders of its game part ways: it has to be clear whose copy this is.
            if len(origins) != 1:
                folders |= here
                why = "more than one clip fits it" if origins else "its original is gone or changed"
                left.append(Left(relative, f"{why}, so it is not clear which folder it is from"))
                continue
            place = places[origins[0]]
        else:
            place = next(iter(places.values()))
        if place is None or place.is_at(relative):
            folders |= here
        elif place.problem:
            left.append(Left(relative, place.problem))
        else:
            rival = _rival(claims, place, list(places))
            if rival is not None:
                left.append(Left(relative, f"{rival} has, or wants, the same place"))
                continue
            folders |= {p.folder for p in known if p.path == place.path}
            stat = (out / relative).stat()
            wanted[relative] = Move(relative, place.path, stat.st_size, stat.st_mtime_ns)
    moves, blocked = _in_order(wanted, out)
    recorded = layout.with_recorded(sorted(folders))
    return MovePlan(out, recorded, tuple(moves), tuple(left + blocked), before)


def _origins(claims: Claims, copy: Path, clips: list[Path]) -> list[Path]:
    """Those of `clips` whose file (whatever its extension) has the modified time of this copy, so
    that it is the clip the copy was made from."""
    files = {file: clip for clip in clips for file in claims.clips_at(clip)}
    return list(dict.fromkeys(files[file] for file in claims.owners(copy, files)))


def _rival(claims: Claims, place: _Place, clips: list[Path]) -> Path | None:
    """A clip, other than those that share this copy's path already, that has or wants the new
    path too. (When a whole game gets another name, the clips that share a path still do.)"""
    own = {slot(clip) for clip in clips}
    clip = place.folder / Path(*place.path.parts[1:])
    for other in claims.rivals(clip):
        if slot(other) not in own:
            return other
    kept_for = claims.kept_for(clip)
    return None if kept_for is None or slot(kept_for) in own else kept_for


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
        write_sources(out, before["layout"])
    if before["library_root"] is not None:
        marker = {"version": 1, "library_root": before["library_root"]}
        write_json_atomically(marker_path(out), marker)
    if before["layout"] is None:  # last: until here the folder must not look up to date
        if before["library_root"] is None:
            marker_path(out).unlink(missing_ok=True)
        sources_path(out).unlink(missing_ok=True)


def _videos(out: Path) -> Iterator[Path]:
    """Every video in the output folder. Also in folders that a scan skips only since 0.6: 0.5
    may have made copies there, and they have to move along with their game."""
    for dirpath, dirnames, filenames in os.walk(out):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in SYSTEM_DIRS)
        for name in sorted(filenames):
            if is_video(name):
                yield Path(dirpath, name).relative_to(out)


def _has_tag(copy: Path) -> bool:
    """Did compress make this video? For a copy whose original is gone."""
    try:
        return probe(copy).tags.get(OUTPUT_TAG, "").startswith("compress")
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
        if undo_journal_path(out).exists():
            raise MigrationError("an Undo was not finished: run `clipdump undo --resume` first")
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
        except (OSError, SourcesError) as exc:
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
