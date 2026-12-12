"""Source folders, game folders, and where a clip's compressed copy goes (invariant 13).

An output path depends only on the clip:

    <output folder> / <name of its game folder> / <path inside the game folder>

The user lists source folders. Each is a GAME (everything inside belongs to one game) or a
COLLECTION (each folder directly inside is a game; loose clips form a game named after the
collection). If a clip lies in several listed folders, the deepest one decides. That single
rule is why adding a folder above or beside the others, in any order, never changes a path.

Two game folders with the same name would share output paths, so names are unique per output
folder: the second one gets no name (`GameName.problem`) until the user picks another.

`<out>/.clipdump/sources.json` records the folders and names. It says nothing about which
clips are done (the resume check does), so losing it costs some clicks, never a file. The
old `library-root` marker is left as a stub that clipdump 0.4 refuses, or an old version
started by accident would write everything again in the old layout.

`Layout` is immutable and, apart from looking at folder names on disk, pure. Edits return a
new Layout; `save_layout` writes it. An edit that would move finished copies goes through
`migrate.py`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from clipdump.core.paths import (
    QUARANTINE_DIRNAME,
    SKIP_DIRS,
    VAULT_DIRNAME,
    is_video,
    output_filename,
    path_key,
    write_json_atomically,
)

SOURCES_FILENAME = "sources.json"
MARKER_FILENAME = "library-root"  # clipdump 0.2 to 0.4
JOURNAL_FILENAME = "migration.json"  # see migrate.py
_FORMAT_VERSION = 2


class SourcesError(Exception):
    """The folders cannot be used as asked, or their record is damaged. Nothing was changed."""


class Kind(StrEnum):
    GAME = "game"  # clips inside, at any depth, all belong to this one game
    COLLECTION = "collection"  # a folder of game folders


@dataclass(frozen=True, slots=True)
class Source:
    path: Path  # resolved
    kind: Kind


@dataclass(frozen=True, slots=True)
class Game:
    """A game folder and the folder name its copies have in the output folder."""

    folder: Path
    output: str


@dataclass(frozen=True, slots=True)
class GameName:
    name: str  # the output name, or (with a problem) just something to call it on screen
    problem: str = ""  # why it has no output name yet: nothing may be written for it
    rival: Path | None = None  # the game folder that has the name already


class Coverage(StrEnum):
    """How a folder relates to the folders already listed."""

    NEW = "new"  # not inside any of them
    LISTED = "listed"  # it is one of them
    GAME = "game"  # already a game of a listed collection: adding it changes nothing
    INSIDE = "inside"  # part of a game folder: listing it would make it a game of its own


# --- Names ------------------------------------------------------------------------------------

_RESERVED = re.compile(r"(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(\..*)?", re.IGNORECASE)


def name_problem(name: str) -> str:
    """Why `name` cannot be a folder name in the output folder, or "" if it can."""
    if not name.strip():
        return "it needs a name"
    if name != name.strip() or name.endswith("."):
        return "a name cannot start or end with a space, or end with a dot"
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
        return 'a name cannot contain < > : " / \\ | ? *'
    if _RESERVED.fullmatch(name):
        return f"Windows does not allow the name {name}"
    if name.casefold().startswith(VAULT_DIRNAME):
        return f"names starting with {VAULT_DIRNAME} are used by clipdump itself"
    return ""


# --- The layout -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Layout:
    """The source folders of one output folder, and the rule that places every clip."""

    out_dir: Path
    sources: tuple[Source, ...] = ()
    games: tuple[Game, ...] = ()  # names in use: chosen by the user, or written under
    retention_days: int | None = None  # see quarantine.py; None = never delete
    # Folders that are no longer listed but still have a quarantine folder with originals.
    old_homes: tuple[Path, ...] = ()
    legacy_root: Path | None = None  # made by clipdump 0.4 or older: needs the update
    interrupted: bool = False  # a layout move was cut short: finish or undo it first
    _dirs: dict[Path, Path | None] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    @property
    def needs_update(self) -> bool:
        """Compressing, replacing and purging are off until the layout move is done."""
        return self.legacy_root is not None or self.interrupted

    # --- Which game a clip belongs to ---

    def owner(self, folder: Path) -> Source | None:
        """The deepest listed folder that is, or contains, `folder`."""
        best: Source | None = None
        for source in self.sources:
            if folder.is_relative_to(source.path) and (
                best is None or len(source.path.parts) > len(best.path.parts)
            ):
                best = source
        return best

    def game_folder(self, folder: Path) -> Path | None:
        """The game folder that clips lying directly in `folder` belong to. Resolved paths."""
        if folder in self._dirs:
            return self._dirs[folder]
        source = self.owner(folder)
        found: Path | None = None
        if source is not None:
            inside = folder.relative_to(source.path).parts
            found = source.path / inside[0] if source.kind is Kind.COLLECTION and inside else (
                source.path
            )  # fmt: skip
        self._dirs[folder] = found
        return found

    def coverage(self, folder: Path) -> Coverage:
        if any(path_key(s.path) == path_key(folder) for s in self.sources):
            return Coverage.LISTED
        game = self.game_folder(folder)
        if game is None:
            return Coverage.NEW
        return Coverage.GAME if path_key(game) == path_key(folder) else Coverage.INSIDE

    # --- What it is called in the output folder ---

    def name_of(self, folder: Path) -> GameName:
        """The output name of a game folder. Names on record win; otherwise the folder's own
        name, unless a folder listed before it has it."""
        key = path_key(folder)
        for game in self.games:
            if path_key(game.folder) == key:
                return GameName(game.output)
        name = folder.name
        problem = name_problem(name)
        if problem:
            return GameName(name or str(folder), problem)
        for game in self.games:
            if game.output.casefold() == name.casefold():
                return _taken(name, game.folder)
        for rival in self._same_name(name):
            if path_key(rival) == key:
                break
            if _has_clips(rival, loose_only=self._is_loose_game(rival)):
                return _taken(name, rival)
        return GameName(name)

    def _is_loose_game(self, folder: Path) -> bool:
        source = self.owner(folder)
        return source is not None and source.kind is Kind.COLLECTION and source.path == folder

    def _same_name(self, name: str) -> Iterator[Path]:
        """Game folders not on record whose own name is `name`, in the order of the list."""
        recorded = {path_key(g.folder) for g in self.games}
        for source in self.sources:
            options = [source.path] if source.path.name.casefold() == name.casefold() else []
            if source.kind is Kind.COLLECTION:
                options += [
                    child
                    for child in self._children(source)
                    if child.name.casefold() == name.casefold()
                ]
            for folder in options:
                if path_key(folder) not in recorded and self.game_folder(folder) == folder:
                    yield folder

    # --- Edits (each returns a new Layout; nothing is written) ---

    def with_source(self, folder: Path, kind: Kind) -> Layout:
        """List `folder` as `kind`, or change its kind if it is listed already."""
        key = path_key(folder)
        if any(path_key(s.path) == key for s in self.sources):
            changed = tuple(
                replace(s, kind=kind) if path_key(s.path) == key else s for s in self.sources
            )
            return replace(self, sources=changed)
        return replace(self, sources=(*self.sources, Source(folder, kind)))

    def without_source(self, folder: Path) -> Layout:
        key = path_key(folder)
        kept = tuple(s for s in self.sources if path_key(s.path) != key)
        homes = self.old_homes
        if (folder / QUARANTINE_DIRNAME).is_dir() and key not in {path_key(h) for h in homes}:
            homes = (*homes, folder)  # its originals must stay restorable
        return replace(self, sources=kept, old_homes=homes)

    def with_name(self, folder: Path, name: str) -> Layout:
        """Give a game folder its output name. Raises SourcesError if it cannot have it."""
        problem = name_problem(name)
        if problem:
            raise SourcesError(f"{name!r} cannot be used: {problem}")
        key = path_key(folder)
        for game in self.games:
            if path_key(game.folder) != key and game.output.casefold() == name.casefold():
                raise SourcesError(f"{name!r} is already used for {game.folder}")
        for rival in self._same_name(name):
            if path_key(rival) != key and _has_clips(rival, loose_only=self._is_loose_game(rival)):
                raise SourcesError(f"{name!r} is already used for {rival}")
        others = tuple(g for g in self.games if path_key(g.folder) != key)
        return replace(self, games=(*others, Game(folder, name)))

    def with_recorded(self, folders: Iterable[Path]) -> Layout:
        """Put the names these game folders have now on record, so no later folder can get
        them. Folders whose name has a problem are left out."""
        layout = self
        for folder in folders:
            found = layout.name_of(folder)
            recorded = any(path_key(g.folder) == path_key(folder) for g in layout.games)
            if not found.problem and not recorded:
                layout = replace(layout, games=(*layout.games, Game(folder, found.name)))
        return layout

    # --- Folders on disk ---

    def _children(self, source: Source) -> list[Path]:
        """The folders directly inside a collection (never the output folder)."""
        return [c for c in _subfolders(source.path) if c != self.out_dir]

    def game_folders(self) -> list[Path]:
        """Every game folder that has clips, in the order of the list."""
        found: dict[str, Path] = {}
        for source in self.sources:
            options = [source.path]
            if source.kind is Kind.COLLECTION:
                options += self._children(source)
            for folder in options:
                if self.game_folder(folder) != folder:
                    continue
                if _has_clips(folder, loose_only=self._is_loose_game(folder)):
                    found.setdefault(path_key(folder), folder)
        return list(found.values())

    def quarantine_homes(self) -> list[Path]:
        """Every folder that may hold replaced originals and does have a quarantine folder:
        the game folders, the source folders (where clipdump 0.4 kept them), and folders that
        are no longer listed."""
        options = [s.path for s in self.sources]
        for source in self.sources:
            if source.kind is Kind.COLLECTION:
                options += self._children(source)
        options += [g.folder for g in self.games]
        options += self.old_homes
        if self.legacy_root is not None:
            options.append(self.legacy_root)
        homes = {path_key(p): p for p in options if (p / QUARANTINE_DIRNAME).is_dir()}
        return [homes[key] for key in sorted(homes)]


def _taken(name: str, rival: Path) -> GameName:
    return GameName(
        name, f"another game folder is already called {name} ({rival}); give this one a name", rival
    )


def suggest_name(layout: Layout, folder: Path) -> str:
    """A free name for a game folder whose own name is taken: `Apex Legends (Old recordings)`."""
    base = folder.name if not name_problem(folder.name) else "Clips"
    parent = re.sub(r'[<>:"/\\|?*]', "", folder.parent.name or folder.drive).strip(" .")
    options = [base, f"{base} ({parent})"] if parent else [base]
    options += [f"{base} ({n})" for n in range(2, 100)]
    for option in options:
        try:
            layout.with_name(folder, option)
        except SourcesError:
            continue
        return option
    return base


def _subfolders(folder: Path) -> list[Path]:
    """Direct subfolders worth looking in, by name. Empty if the folder is not there."""
    try:
        with os.scandir(folder) as entries:
            names = [
                e.name
                for e in entries
                if e.name.lower() not in SKIP_DIRS
                and e.is_dir(follow_symlinks=False)
                and not e.is_junction()
            ]
    except OSError:
        return []
    return [folder / name for name in sorted(names, key=str.lower)]


def _clips_in(folder: Path) -> list[str]:
    try:
        with os.scandir(folder) as entries:
            return sorted(e.name for e in entries if is_video(e.name) and e.is_file())
    except OSError:
        return []


def _walk(folder: Path, exclude: Path | None = None) -> Iterator[tuple[Path, list[str]]]:
    """(folder, names of its videos) for `folder` and everything below it."""
    for dirpath, dirnames, filenames in os.walk(folder):
        here = Path(dirpath)
        dirnames[:] = sorted(
            (d for d in dirnames if d.lower() not in SKIP_DIRS and here / d != exclude),
            key=str.lower,
        )
        yield here, sorted(n for n in filenames if is_video(n))


def _has_clips(folder: Path, *, loose_only: bool) -> bool:
    if loose_only:
        return bool(_clips_in(folder))
    return any(names for _, names in _walk(folder))


def count_clips(layout: Layout, game_folder: Path) -> int:
    """How many clips a game folder has. Clips of a listed folder inside it are not its own."""
    return sum(
        len(names)
        for folder, names in _walk(game_folder, layout.out_dir)
        if layout.game_folder(folder) == game_folder
    )


# --- Finding out what a folder is -------------------------------------------------------------

_PART_WORDS = re.compile(
    r"clips?|highlights?|raw|edit(ed|s)?|replays?|recordings?|videos?|best|old|new|exports?"
    r"|montages?|shorts?|misc|other|archive|funny|wins"
    r"|jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sep(t|tember)?"
    r"|oct(ober)?|nov(ember)?|dec(ember)?|\d+"
)
_DATE = re.compile(r"(19|20)\d\d([-_. ]?\d{1,2}){0,2}|\d{1,2}[-_. ]\d{1,2}[-_. ](19|20)?\d\d")


def looks_like_part(name: str) -> bool:
    """Is this a name people give to a part of one game's clips (a date, "Highlights"), rather
    than the name of a game?"""
    text = name.strip().casefold()
    if _DATE.fullmatch(text):
        return True
    words = [w for w in re.split(r"[\s_\-.]+", text) if w]
    return bool(words) and all(_PART_WORDS.fullmatch(w) for w in words)


@dataclass(frozen=True, slots=True)
class Detection:
    """What a folder looks like, from names alone."""

    kind: Kind
    sure: bool  # False: show it as a question
    reason: str
    loose: int  # videos directly inside
    folders: tuple[tuple[str, int], ...]  # direct subfolders with videos, and how many

    @property
    def clips(self) -> int:
        return self.loose + sum(count for _, count in self.folders)


def detect_kind(folder: Path, *, exclude: Path | None = None) -> Detection:
    """Guess whether `folder` is a game folder or a collection. Reads names only."""
    loose = _clips_in(folder)
    folders: list[tuple[str, int]] = []
    named_after_folder = 0  # subfolders whose clips start with the subfolder's own name
    named_after_parent = 0
    for child in _subfolders(folder):
        if child == exclude:
            continue
        clips = [name for _, names in _walk(child, exclude) for name in names]
        if not clips:
            continue
        folders.append((child.name, len(clips)))
        # AMD ReLive and NVIDIA start file names with the game's name.
        first = clips[0].casefold()
        named_after_folder += first.startswith(child.name.casefold())
        named_after_parent += bool(folder.name) and first.startswith(folder.name.casefold())

    parts = sum(looks_like_part(name) for name, _ in folders) - named_after_folder
    one_game = bool(folders) and (parts * 2 > len(folders) or named_after_parent * 2 > len(folders))
    names = _listing([name for name, _ in folders])

    def found(kind: Kind, sure: bool, reason: str) -> Detection:
        return Detection(kind, sure, reason, len(loose), tuple(folders))

    if not loose and not folders:
        return found(Kind.GAME, False, "No clips were found in it.")
    if not folders:
        return found(Kind.GAME, True, "It has clips directly inside and no folders with clips.")
    count = f"{len(folders)} folder{'s' if len(folders) != 1 else ''} with clips: {names}."
    if one_game:
        own = f"{_clips(len(loose))} of its own, and " if loose else ""
        return found(Kind.GAME, False, f"It has {own}{count} They look like parts of one game.")
    if loose:
        return found(Kind.COLLECTION, False, f"It has {_clips(len(loose))} of its own, and {count}")
    return found(Kind.COLLECTION, len(folders) > 1, f"It has {count}")


def _clips(count: int) -> str:
    return f"{count} clip{'s' if count != 1 else ''}"


def _listing(names: Sequence[str], most: int = 3) -> str:
    if len(names) > most + 1:
        return f"{', '.join(names[:most])} and {len(names) - most} more"
    return " and ".join([", ".join(names[:-1]), names[-1]]) if len(names) > 1 else "".join(names)


# --- Adding folders ---------------------------------------------------------------------------


def check_folder(out_dir: Path, folder: Path) -> Path:
    """`folder`, resolved, if it can be a source folder for `out_dir`. Raises SourcesError."""
    folder, out = Path(folder).resolve(), Path(out_dir).resolve()
    if not folder.is_dir():
        raise SourcesError(f"{folder}: folder not found")
    if folder == out:
        raise SourcesError("the output directory must be different from the source directory")
    if folder.is_relative_to(out):
        raise SourcesError(f"{folder} is inside the output folder; choose a folder of recordings")
    if QUARANTINE_DIRNAME in (part.lower() for part in folder.parts):
        raise SourcesError(f"{folder} is inside a quarantine folder of replaced originals")
    return folder


# --- The record on disk -----------------------------------------------------------------------


def sources_path(out_dir: Path | str) -> Path:
    return Path(out_dir) / VAULT_DIRNAME / SOURCES_FILENAME


def marker_path(out_dir: Path | str) -> Path:
    return Path(out_dir) / VAULT_DIRNAME / MARKER_FILENAME


def journal_path(out_dir: Path | str) -> Path:
    return Path(out_dir) / VAULT_DIRNAME / JOURNAL_FILENAME


def _read(path: Path, what: str) -> Any | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise SourcesError(f"{path}: could not read {what} ({exc})") from exc
    try:
        data = json.loads(text)
        if data is None:  # None means "no such file" to the callers
            raise ValueError("empty")
        return data
    except ValueError as exc:
        raise SourcesError(f"{path}: damaged {what}. {_LOST}") from exc


_LOST = (
    "Nothing was changed. You can delete that file and add your folders again: copies that "
    "are already finished are recognised from the files themselves."
)


def read_marker(out_dir: Path | str) -> Path | None:
    """The library root recorded by clipdump 0.2 to 0.4, or None if there is none (or only the
    stub that points to sources.json)."""
    path = marker_path(out_dir)
    data = _read(path, "library root marker")
    if data is None or (isinstance(data, dict) and data.get("moved_to") == SOURCES_FILENAME):
        return None
    root = data.get("library_root") if isinstance(data, dict) else None
    if not isinstance(root, str) or not Path(root).is_absolute():
        raise SourcesError(f"{path}: damaged library root marker. {_LOST}")
    return Path(root).resolve()


def layout_from_json(out_dir: Path, data: Any, where: str) -> Layout:
    """A Layout from the content of sources.json. Anything unexpected raises SourcesError:
    guessing instead could send copies to the wrong place."""
    try:
        if data["version"] != _FORMAT_VERSION:
            raise ValueError(f"unknown version {data['version']}")
        sources = tuple(Source(_full(s["path"]), Kind(s["kind"])) for s in data["sources"])
        games = tuple(Game(_full(g["folder"]), str(g["output"])) for g in data["games"])
        days = data.get("retention_days")
        if days is not None and (type(days) is not int or days < 0):
            raise ValueError("retention_days must be a whole number or null")
        names = [g.output.casefold() for g in games]
        if len(set(names)) != len(names) or any(name_problem(g.output) for g in games):
            raise ValueError("two games share a name, or a name is not allowed")
        homes = tuple(_full(h) for h in data.get("old_quarantines", []))
    except (KeyError, TypeError, ValueError) as exc:
        raise SourcesError(f"{where}: damaged list of source folders ({exc}). {_LOST}") from exc
    return Layout(out_dir, sources, games, days, homes)


def _full(text: Any) -> Path:
    if not isinstance(text, str) or not Path(text).is_absolute():
        raise ValueError(f"not a full path: {text!r}")
    return Path(text)


def layout_to_json(layout: Layout) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": _FORMAT_VERSION,
        "sources": [{"path": str(s.path), "kind": s.kind.value} for s in layout.sources],
        "games": [{"folder": str(g.folder), "output": g.output} for g in layout.games],
        "retention_days": layout.retention_days,
    }
    if layout.old_homes:
        data["old_quarantines"] = [str(h) for h in layout.old_homes]
    return data


def load_layout(out_dir: Path | str) -> Layout:
    """The recorded layout of an output folder; an empty one if nothing is recorded. An output
    folder made by clipdump 0.4 or older comes back with `legacy_root` set. Writes nothing."""
    out = Path(out_dir).resolve()
    interrupted = journal_path(out).exists()
    path = sources_path(out)
    data = _read(path, "list of source folders")
    if data is not None:
        return replace(layout_from_json(out, data, str(path)), interrupted=interrupted)
    root = read_marker(out)
    if root is None:
        return Layout(out, interrupted=interrupted)
    kind = detect_kind(root, exclude=out).kind
    return Layout(out, (Source(root, kind),), legacy_root=root, interrupted=interrupted)


def save_layout(layout: Layout) -> None:
    """Record the layout. The caller holds the output folder's lock. A layout that still needs
    the update is never written: that would hide that the update is missing."""
    if layout.needs_update:
        raise SourcesError(UPDATE_FIRST)
    try:
        write_json_atomically(sources_path(layout.out_dir), layout_to_json(layout))
        stub = {"version": _FORMAT_VERSION, "moved_to": SOURCES_FILENAME}
        write_json_atomically(marker_path(layout.out_dir), stub)
    except OSError as exc:
        raise SourcesError(f"could not save the list of source folders ({exc})") from exc


UPDATE_FIRST = (
    "this output folder was made by an older clipdump and has to be updated first (or an update "
    "was interrupted). Run `clipdump migrate --out <dir>`, or open the folder in the app. "
    "Nothing was changed."
)


# --- What a command works on ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Scope:
    """The layout to use for one run, and which part of it."""

    layout: Layout
    targets: tuple[Path, ...] | None  # files and folders to limit the run to; None: everything
    added: tuple[Source, ...] = ()  # folders that were not listed before


def resolve_scope(
    out_dir: Path | str,
    targets: Path | str | Iterable[Path | str] | None = None,
    *,
    kind: Kind | None = None,
) -> Scope:
    """Work out which folders a run covers. Writes nothing.

    A target inside a listed folder only limits the run. Any other folder is added to the
    list, as `kind` or what it looks like; a file that is not covered adds the folder it is in
    as a game folder. Raises SourcesError if the output folder needs the update first.
    """
    layout = load_layout(out_dir)
    if layout.needs_update:
        raise SourcesError(UPDATE_FIRST)
    if targets is None:
        if not layout.sources:
            raise SourcesError("no source folders yet; name a folder of clips")
        return Scope(layout, None)
    wanted = [targets] if isinstance(targets, str | Path) else list(targets)
    resolved: list[Path] = []
    added: list[Source] = []
    for target in wanted:
        path = Path(target).resolve()
        if not path.exists():
            raise SourcesError(f"{path}: not found")
        folder = check_folder(layout.out_dir, path if path.is_dir() else path.parent)
        if not _covered(layout, path, folder):
            found = kind or (
                detect_kind(path, exclude=layout.out_dir).kind if path.is_dir() else Kind.GAME
            )
            layout = layout.with_source(folder, found)
            added.append(Source(folder, found))
        resolved.append(path)
    return Scope(layout, tuple(resolved), tuple(added))


def _covered(layout: Layout, path: Path, folder: Path) -> bool:
    with contextlib.suppress(OSError):
        if path.is_file():
            return layout.game_folder(folder) is not None
    return layout.coverage(folder) is not Coverage.NEW


def output_names_in(folder: Path) -> dict[str, list[str]]:
    """Videos directly in `folder`, grouped by what their copies would be called. More than one
    name in a group means their copies would collide."""
    groups: dict[str, list[str]] = {}
    for name in _clips_in(folder):
        groups.setdefault(output_filename(name).casefold(), []).append(name)
    return groups
