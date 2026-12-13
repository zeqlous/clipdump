"""What choosing folders would mean, before anything is written: which games a new source folder
gives and where their copies go, and what to know about an output folder. Backs the GUI's
Folders page. Quick: it looks at names, not into the clips. Only `finish` writes."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from clipdump.core.lock import output_lock
from clipdump.core.paths import VAULT_DIRNAME, path_key
from clipdump.core.sources import (
    Coverage,
    Kind,
    Layout,
    Source,
    check_folder,
    count_clips,
    load_layout,
    save_layout,
    suggest_name,
)
from clipdump.core.units import format_size

LOW_SPACE = 20 * 2**30  # less than this free is worth a warning


@dataclass(frozen=True, slots=True)
class FoundGame:
    folder: Path
    name: str  # its folder in the output folder
    clips: int
    known: bool  # already in the list: it keeps its name and its copies
    problem: str = ""  # it needs another name...
    rival: Path | None = None  # ...because this folder has the same one
    suggestion: str = ""
    joins: tuple[Path, ...] = ()  # other folders of the same game: their copies are kept together


@dataclass(frozen=True, slots=True)
class AddPreview:
    layout: Layout  # with the folder in it; nothing is saved
    folder: Path
    kind: Kind
    games: tuple[FoundGame, ...]  # the games this folder gives

    @property
    def new(self) -> tuple[FoundGame, ...]:
        return tuple(g for g in self.games if not g.known)

    @property
    def flagged(self) -> tuple[FoundGame, ...]:
        return tuple(g for g in self.games if g.problem)


def describe_games(layout: Layout, source: Source, known: Iterable[Path] = ()) -> list[FoundGame]:
    """The games that belong to one source folder."""
    before = {path_key(folder) for folder in known}
    games: list[FoundGame] = []
    folders = layout.game_folders()
    by_name = layout.folders_by_name()
    # A folder without clips does not count, unless it is on record: its drive may be unplugged.
    real = {path_key(f) for f in (*folders, *(g.folder for g in layout.games))}
    for folder in folders:
        if not folder.is_relative_to(source.path):
            continue
        found = layout.name_of(folder)
        others = [] if found.problem else by_name.get(found.name.casefold(), [])
        games.append(
            FoundGame(
                folder,
                found.name,
                count_clips(layout, folder),
                path_key(folder) in before,
                found.problem,
                found.rival,
                suggest_name(layout, folder) if found.problem else "",
                tuple(f for f in others if f != folder and path_key(f) in real),
            )
        )
    return games


def preview_add(layout: Layout, folder: Path, kind: Kind) -> AddPreview:
    """What adding `folder` as `kind` would do. Raises SourcesError if it cannot be added."""
    folder = check_folder(layout.out_dir, folder)
    known = layout.game_folders()
    after = layout.with_source(folder, kind)
    games = describe_games(after, Source(folder, kind), known)
    return AddPreview(after, folder, kind, tuple(games))


def on_other_drive(folder: Path, out_dir: Path) -> bool:
    """True if originals in `folder` cannot be replaced by copies in `out_dir` (that would mean
    copying files between drives). False when it cannot be told, like an unplugged drive."""
    out = out_dir
    while not out.exists() and out != out.parent:
        out = out.parent
    try:
        return folder.stat().st_dev != out.stat().st_dev
    except OSError:
        return False


@dataclass(frozen=True, slots=True)
class OutputCheck:
    layout: Layout  # what is recorded there, plus the folders chosen so far
    known: bool  # it was used with clipdump before
    notes: tuple[str, ...]  # worth knowing, in plain words; none of them stops anything


def check_output(out_dir: Path, chosen: Layout) -> OutputCheck:
    """Look at a folder picked for the compressed copies. `chosen` holds the source folders
    picked so far. Raises SourcesError if it cannot be used."""
    out = Path(out_dir).resolve()
    layout = load_layout(out)
    known = bool(layout.sources or layout.games or layout.needs_update)
    if not layout.needs_update:
        for source in chosen.sources:
            check_folder(out, source.path)
            if layout.coverage(source.path) is Coverage.NEW:  # what is recorded wins
                layout = layout.with_source(source.path, source.kind)
        layout = _with_names(layout.with_kept_apart(chosen.kept_apart), chosen)
    notes: list[str] = []
    apart = [s.path for s in layout.sources if on_other_drive(s.path, out)]
    if apart:
        names = ", ".join(str(p) for p in apart)
        notes.append(
            f"This folder is on another drive than {names}. You can compress those clips, but "
            "not replace their originals later."
        )
    free = _free_space(out)
    if free is not None and free < LOW_SPACE:
        notes.append(f"Only {format_size(free)} are free on this drive.")
    if not known and _has_other_files(out):
        notes.append(
            "This folder already has files in it. clipdump never overwrites or deletes them, "
            "but an empty folder is easier to keep track of."
        )
    return OutputCheck(layout, known, tuple(notes))


def _with_names(layout: Layout, chosen: Layout) -> Layout:
    """`layout` with the names and merges of `chosen`. What is on record in `layout` wins."""
    groups: dict[str, list[Path]] = {}
    recorded = {path_key(g.folder) for g in layout.games}
    for game in chosen.games:
        if path_key(game.folder) not in recorded:
            groups.setdefault(game.output, []).append(game.folder)
    for name, folders in groups.items():
        there = {path_key(f) for f in layout.folders_called(name)}
        missing = [f for f in folders if path_key(f) not in there]
        if len(missing) == len(folders):
            layout = layout.named(folders, name)
        elif missing:  # some have the name already, so the others join them
            layout = layout.merged([f for f in folders if layout.game_folder(f) == f], name)
        else:
            layout = layout.with_recorded(folders)
    return layout


def finish(layout: Layout) -> None:
    """Record the folders chosen at the first start. Raises LockError if another run is using
    the output folder (it may be recording names at this moment), SourcesError if it fails."""
    with output_lock(layout.out_dir, "update"):
        save_layout(layout)


def no_output_yet() -> Layout:
    """The list while source folders are chosen but no output folder is. Its address is a place
    that does not exist; nothing is ever written with it."""
    return Layout(Path(Path.cwd().anchor, ".clipdump-no-output-chosen"))


def _free_space(folder: Path) -> int | None:
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


def _has_other_files(out: Path) -> bool:
    try:
        with os.scandir(out) as entries:
            return any(entry.name != VAULT_DIRNAME for entry in entries)
    except OSError:
        return False
