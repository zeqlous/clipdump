"""What choosing folders would mean, before anything is written: which games a new source folder
gives and where their copies go, and what to know about an output folder. Backs the GUI's
Manage folders page, and suggests where the compressed copies go and how much room they need.
Quick: it looks at names and sizes, not into the clips. Only `finish` writes."""

from __future__ import annotations

import itertools
import os
import shutil
import sys
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from clipdump.core.lock import output_lock
from clipdump.core.overview import WORK, LibraryOverview
from clipdump.core.paths import VAULT_DIRNAME, path_key
from clipdump.core.presets import get_preset
from clipdump.core.scan import scan_layout
from clipdump.core.sources import (
    Coverage,
    Kind,
    Layout,
    Source,
    SourcesError,
    check_folder,
    count_clips,
    load_layout,
    save_layout,
    suggest_name,
)
from clipdump.core.units import format_size

LOW_SPACE = 20 * 2**30  # less than this free is worth a warning
LIBRARY_NAME = "clipdump"
_VIDEOS_ID = uuid.UUID("18989b1d-99b5-455b-841c-ab7c74e4ddfc")  # Windows' Videos folder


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


def videos_folder() -> Path:
    """The user's Videos folder, wherever Windows has it (it can be moved, to OneDrive too)."""
    if sys.platform == "win32":
        import ctypes

        folder_id = ctypes.create_string_buffer(_VIDEOS_ID.bytes_le, 16)
        found = ctypes.c_wchar_p()
        failed = ctypes.windll.shell32.SHGetKnownFolderPath(folder_id, 0, None, ctypes.byref(found))
        path = found.value
        ctypes.windll.ole32.CoTaskMemFree(found)
        if not failed and path:
            return Path(path)
    return Path.home() / "Videos"


def suggest_output(sources: Sequence[Path], *, videos: Path | None = None) -> Path:
    """Where the copies could go: `clipdump` in the Videos folder if the first source folder is
    on that drive, otherwise at the top of its drive, so that originals can be replaced later.
    A folder of that name that holds something else gets a number. Creates nothing."""
    first = Path(sources[0]).resolve()
    videos = videos or videos_folder()
    same = videos.is_dir() and not on_other_drive(first, videos)
    base = videos if same else Path(first.anchor)
    for number in itertools.count(1):
        out = base / (LIBRARY_NAME if number == 1 else f"{LIBRARY_NAME} {number}")
        if _free_for_library(out, sources):
            return out
    raise AssertionError("unreachable")


def _free_for_library(out: Path, sources: Sequence[Path]) -> bool:
    """Missing, empty or clipdump's already, and no source folder is it or lies inside it."""
    ours = (out / VAULT_DIRNAME).is_dir()
    if out.exists() and not ours and (not out.is_dir() or _has_other_files(out)):
        return False
    try:
        for source in sources:
            check_folder(out, Path(source))
    except SourcesError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class SpaceEstimate:
    needed: int  # an estimate of what the copies still to make will take
    free: int | None  # None: it cannot be told
    at_most: bool  # nothing was scanned yet, so `needed` is the safe side ("up to")

    @property
    def short(self) -> bool:
        """Worth a warning, never a stop: a full disk fails one file safely."""
        return self.free is not None and self.needed > self.free


def estimate_space(
    out_dir: Path, layout: Layout, overview: LibraryOverview | None = None
) -> SpaceEstimate:
    """The room the copies need in `out_dir`. With a scan: its estimate for the clips still to
    do. Without one: all clips of `layout` at the ratio of the best quality preset."""
    if overview is None:
        size = sum(video.size_bytes for video in scan_layout(layout))
        needed = int(size * get_preset("quality").estimated_ratio)
    else:
        needed = sum(f.analysis.estimated_bytes or 0 for f in overview.files if f.state in WORK)
    return SpaceEstimate(needed, _free_space(Path(out_dir).resolve()), overview is None)


def finish(layout: Layout) -> None:
    """Record the folders chosen at the first start. Raises LockError if another run is using
    the output folder (it may be recording names at this moment), SourcesError if it fails.
    A folder used before keeps its retention period and exclusions as they are now."""
    with output_lock(layout.out_dir, "update"):
        save_layout(layout.with_choices_of(load_layout(layout.out_dir)))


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
