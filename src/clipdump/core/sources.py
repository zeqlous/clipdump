"""Source folders, game folders, and where a clip's compressed copy goes (invariant 13).

An output path depends only on the clip:

    <output folder> / <name of its game folder> / <path inside the game folder>

The user lists source folders. Each is a GAME (everything inside belongs to one game) or a
COLLECTION (each folder directly inside is a game; loose clips form a game named after the
collection). If a clip lies in several listed folders, the deepest one decides. That single
rule is why adding a folder above or beside the others, in any order, never changes a path.

Several game folders can share one folder in the output folder, so that a game's clips from
everywhere are together. That happens by itself only if the folders have exactly the same name
(ignoring case) and no other name is on record; anything else needs the user's yes (`merged`).
Two of their clips can then want one output path: `claims.py` decides who has it.

`<out>/.clipdump/sources.json` records the folders and names. It says nothing about which
clips are done (the resume check does), so losing it costs some clicks, never a file. The
old `library-root` marker is left as a stub that clipdump 0.4 refuses, or an old version
started by accident would write everything again in the old layout.

`Layout` is immutable and, apart from looking at folder names on disk, pure. Edits return a
new Layout; `save_layout` writes it. An edit that would move finished copies goes through
`migrate.py`.

The app keeps a Layout in memory while the CLI, or another page, may change the file. So an edit
remembers the list it started from (`as_read`): `migrate.plan_edit` refuses it if that list has
changed, and takes the retention period and the exclusions from the file (`with_choices_of`).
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

from clipdump.core.outputs import move_new
from clipdump.core.paths import (
    QUARANTINE_DIRNAME,
    SKIP_DIRS,
    VAULT_DIRNAME,
    is_link,
    is_video,
    output_filename,
    path_key,
    walk_videos,
    write_json_atomically,
)

SOURCES_FILENAME = "sources.json"
MARKER_FILENAME = "library-root"  # clipdump 0.2 to 0.4
JOURNAL_FILENAME = "migration.json"  # see migrate.py
UNDO_FILENAME = "undo.json"  # an unfinished Undo, see undo.py
BACKUP_FILENAME = "sources.v2.json"  # the list as clipdump 0.5 left it, to go back to 0.5
_FORMAT_VERSION = 3  # 2 (clipdump 0.5): no two games shared a name, and no `kept_apart`
_READABLE = (2, _FORMAT_VERSION)


class SourcesError(Exception):
    """The folders cannot be used as asked, or their record is damaged. Nothing was changed."""


class NameTaken(SourcesError):
    """Another game has that name. The two can be merged, if the user wants that."""

    def __init__(self, message: str, rival: Path) -> None:
        super().__init__(message)
        self.rival = rival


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
    rival: Path | None = None  # the game folder that was given this name by the user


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
class FolderList:
    """The part of a layout that editing the folders changes."""

    sources: tuple[Source, ...]
    games: tuple[Game, ...]
    old_homes: tuple[Path, ...]
    kept_apart: tuple[tuple[Path, Path], ...]


@dataclass(frozen=True, slots=True)
class Layout:
    """The source folders of one output folder, and the rule that places every clip."""

    out_dir: Path
    sources: tuple[Source, ...] = ()
    games: tuple[Game, ...] = ()  # names in use: chosen by the user, or written under
    retention_days: int | None = None  # see quarantine.py; None = never delete
    # Folders that are no longer listed but still have a quarantine folder with originals.
    old_homes: tuple[Path, ...] = ()
    # Pairs of game folders the user does not want to be asked about again (`suggestions`).
    kept_apart: tuple[tuple[Path, Path], ...] = ()
    # What the user does not want compressed (again): single clips, and game folders.
    excluded_clips: tuple[Path, ...] = ()
    excluded_games: tuple[Path, ...] = ()
    legacy_root: Path | None = None  # made by clipdump 0.4 or older: needs the update
    interrupted: bool = False  # a layout move was cut short: finish or undo it first
    # The list as `load_layout` found it; edits carry it along. None: not read from a file.
    as_read: FolderList | None = field(default=None, repr=False, compare=False)
    _dirs: dict[Path, Path | None] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _names: dict[Path, GameName] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _linked: dict[Path, bool] = field(default_factory=dict, init=False, repr=False, compare=False)
    _recorded: dict[str, str] = field(default_factory=dict, init=False, repr=False, compare=False)
    _excluded: set[str] = field(default_factory=set[str], init=False, repr=False, compare=False)

    @property
    def needs_update(self) -> bool:
        """Compressing, replacing and purging are off until the layout move is done."""
        return self.legacy_root is not None or self.interrupted

    @property
    def folder_list(self) -> FolderList:
        return FolderList(self.sources, self.games, self.old_homes, self.kept_apart)

    def with_choices_of(self, recorded: Layout) -> Layout:
        """This list of folders with the retention period and the exclusions of `recorded`. Editing
        folders never changes those two, and an older value of the period, brought back by such an
        edit, would delete originals the user chose to keep."""
        return replace(
            self,
            retention_days=recorded.retention_days,
            excluded_clips=recorded.excluded_clips,
            excluded_games=recorded.excluded_games,
        )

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
        """The output name of a game folder: the one on record, otherwise the folder's own. Game
        folders with the same own name share it; a name that the user gave to a folder called
        something else is not shared without asking."""
        if folder not in self._names:
            self._names[folder] = self._find_name(folder)
        return self._names[folder]

    def _on_record(self) -> dict[str, str]:
        """`games` as path key of the folder -> output name. Made once: resolving paths is slow."""
        if not self._recorded:
            self._recorded.update({path_key(g.folder): g.output for g in self.games})
        return self._recorded

    def _find_name(self, folder: Path) -> GameName:
        name = self._on_record().get(path_key(folder))
        if name is not None:
            return GameName(self._spelling(name))
        name = folder.name
        problem = name_problem(name)
        if problem:
            return GameName(name or str(folder), problem)
        users = [g for g in self.games if _same(g.output, name)]
        if users and not any(_same(g.folder.name, name) for g in users):
            return _taken(name, users[0].folder)
        return GameName(self._spelling(name))

    def _spelling(self, name: str) -> str:
        """`Hades` and `hades` are one folder on Windows, so they have to be one name here too:
        as it is on record first, else as the first folder in the list spells it."""
        recorded = (g.output for g in self.games if _same(g.output, name))
        own = (f.name for f in self._same_name(name))
        return next(recorded, None) or next(own, name)

    def place_of(self, clip: Path) -> Path | None:
        """Where the copy of the clip at `clip` belongs. None if it is in no source folder, or
        its game has no usable name. It does not say that the clip may have that place: see
        `claims.py`."""
        folder = self.game_folder(clip.parent)
        name = None if folder is None else self.name_of(folder)
        if folder is None or name is None or name.problem:
            return None
        inside = clip.relative_to(folder)
        return self.out_dir / name.name / inside.with_name(output_filename(inside.name))

    # --- What is not to be compressed ---

    def exclusion(self, clip: Path) -> str:
        """ "clip" or "game" if the user does not want this clip compressed, else "". A game is
        excluded as soon as one folder with its name is, so a folder merged into it later is
        covered too."""
        if self.excluded_clips and os.path.normcase(str(clip)) in self._excluded_keys():
            return "clip"
        folder = self.game_folder(clip.parent) if self.excluded_games else None
        return "game" if folder is not None and self.game_excluded(folder) else ""

    def game_excluded(self, folder: Path) -> bool:
        if not self.excluded_games:
            return False
        keys = self._excluded_keys()
        name = self.name_of(folder)
        return path_key(folder) in keys or (
            not name.problem and f"name:{name.name.casefold()}" in keys
        )

    def _excluded_keys(self) -> set[str]:
        """Made once: resolving paths is slow. Names are marked so they cannot look like paths."""
        if not self._excluded:
            self._excluded.update(path_key(c) for c in self.excluded_clips)
            for folder in self.excluded_games:
                self._excluded.add(path_key(folder))
                name = self.name_of(folder)
                if not name.problem:
                    self._excluded.add(f"name:{name.name.casefold()}")
        return self._excluded

    def folders_by_name(self) -> dict[str, list[Path]]:
        """Output name (casefolded) -> every game folder whose copies are in that folder: in the
        order of the list, then those on record that are no longer listed. Looks at the disk."""
        found: dict[str, list[Path]] = {}
        seen: set[str] = set()
        for folder in [*self._game_folders(), *(g.folder for g in self.games)]:
            known, key = self.name_of(folder), path_key(folder)
            if not known.problem and key not in seen:
                seen.add(key)
                found.setdefault(known.name.casefold(), []).append(folder)
        return found

    def folders_called(self, name: str) -> list[Path]:
        return self.folders_by_name().get(name.casefold(), [])

    def _is_loose_game(self, folder: Path) -> bool:
        source = self.owner(folder)
        return source is not None and source.kind is Kind.COLLECTION and source.path == folder

    def _same_name(self, name: str) -> Iterator[Path]:
        """Game folders not on record whose own name is `name`, in the order of the list."""
        recorded = self._on_record()
        for folder in self._game_folders(name):
            if path_key(folder) not in recorded:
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
        """Give a game folder an output name of its own. If it shared one, this separates it from
        the others, and they are not suggested for merging again. Raises SourcesError if the name
        cannot be used, or is used: sharing a name is for `merged`."""
        now = self.name_of(folder)
        others = [] if now.problem else self._without(self.folders_called(now.name), [folder])
        if others and _same(now.name, name):
            return self.named([folder, *others], name)  # at most another spelling, for all of them
        return self.named([folder], name).with_kept_apart(
            (folder, other) for other in others
        )  # fmt: skip

    def separated(self, folder: Path, name: str | None = None) -> Layout:
        """Take one folder out of the game it shares with others. `name` is its new output name;
        without one it gets a free name, its own if it can. Only for a separation the user
        confirmed. Raises SourcesError if it shares nothing, or if the name cannot be used."""
        if self.game_folder(folder) != folder:
            raise SourcesError(f"{folder} is not a game folder of your source folders")
        now = self.name_of(folder)
        if now.problem or not self._without(self.folders_called(now.name), [folder]):
            raise SourcesError(f"{folder} shares its game with no other folder")
        name = name or suggest_name(self, folder)
        if _same(now.name, name):
            raise SourcesError(f"the other folders keep the name {now.name}; give it another one")
        return self.with_name(folder, name)

    def merged(self, folders: Iterable[Path], name: str) -> Layout:
        """Let the games of these folders share the output name `name`, with every folder they
        have already. Only for a merge the user confirmed. With one folder, it renames its whole
        game. Raises SourcesError if the name cannot be used or belongs to a game that is not
        among them."""
        together: dict[str, Path] = {}
        for folder in folders:
            if self.game_folder(folder) != folder:
                raise SourcesError(f"{folder} is not a game folder of your source folders")
            now = self.name_of(folder)
            for one in [folder] if now.problem else [folder, *self.folders_called(now.name)]:
                together.setdefault(path_key(one), one)
        merged = self.named(together.values(), name)
        apart = tuple(
            (a, b)
            for a, b in self.kept_apart
            if not (path_key(a) in together and path_key(b) in together)
        )
        return replace(merged, kept_apart=apart)

    def named(self, folders: Iterable[Path], name: str) -> Layout:
        """Exactly these game folders get the output name `name`, which no other may be using."""
        folders = list(folders)
        problem = name_problem(name)
        if problem:
            raise SourcesError(f"{name!r} cannot be used: {problem}")
        users = [g.folder for g in self.games if _same(g.output, name)]
        users += [
            f for f in self._same_name(name) if _has_clips(f, loose_only=self._is_loose_game(f))
        ]
        for other in self._without(users, folders):
            raise NameTaken(f"{name!r} is already used for {other}", other)
        keys = {path_key(f) for f in folders}
        others = tuple(g for g in self.games if path_key(g.folder) not in keys)
        return replace(self, games=(*others, *(Game(f, name) for f in folders)))

    @staticmethod
    def _without(folders: Iterable[Path], out: Iterable[Path]) -> list[Path]:
        keys = {path_key(f) for f in out}
        return [f for f in folders if path_key(f) not in keys]

    def with_kept_apart(self, pairs: Iterable[tuple[Path, Path]]) -> Layout:
        """Remember that the user wants these pairs of game folders to stay separate games."""
        apart = list(self.kept_apart)
        known = {frozenset(map(path_key, pair)) for pair in apart}
        for pair in pairs:
            key = frozenset(map(path_key, pair))
            if key not in known:
                known.add(key)
                apart.append(pair)
        return replace(self, kept_apart=tuple(apart))

    def with_recorded(self, folders: Iterable[Path]) -> Layout:
        """Put the names these game folders have now on record, so no later change to other
        folders changes them. Folders whose name has a problem are left out.

        Recording one name never changes another (it is the name the folder has already), so all
        of them are looked up in this layout, which remembers what it read from the disk."""
        known, added = set(self._on_record()), list[Game]()
        for folder in folders:
            found, key = self.name_of(folder), path_key(folder)
            if not found.problem and key not in known:
                known.add(key)
                added.append(Game(folder, found.name))
        return replace(self, games=(*self.games, *added)) if added else self

    # --- Folders on disk ---

    def behind_link(self, folder: Path) -> bool:
        """Is `folder` a link, or reached through one, inside its source folder? Its clips do not
        count then: they belong to the folder the link points to (`paths.walk_videos`). A source
        folder may be a link itself."""
        if folder not in self._linked:
            source = self.owner(folder)
            inside = source is not None and folder != source.path
            self._linked[folder] = inside and (is_link(folder) or self.behind_link(folder.parent))
        return self._linked[folder]

    def _children(self, source: Source) -> list[Path]:
        """The folders directly inside a collection (never the output folder)."""
        return [c for c in _subfolders(source.path) if c != self.out_dir]

    def _game_folders(self, name: str | None = None) -> Iterator[Path]:
        """Every possible game folder, with or without clips, in the order of the list; with
        `name`, only those whose own name that is."""
        seen: set[str] = set()
        for source in self.sources:
            options = [source.path]
            if source.kind is Kind.COLLECTION:
                options += self._children(source)
            for folder in options:
                if name is not None and not _same(folder.name, name):
                    continue
                if self.game_folder(folder) == folder and path_key(folder) not in seen:
                    seen.add(path_key(folder))
                    yield folder

    def game_folders(self) -> list[Path]:
        """Every game folder that has clips, in the order of the list."""
        return [
            folder
            for folder in self._game_folders()
            if _has_clips(folder, loose_only=self._is_loose_game(folder))
        ]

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


def _same(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


def _taken(name: str, rival: Path) -> GameName:
    problem = (
        f"another game folder is already called {name} ({rival}); give this one a name, or merge "
        "the two games"
    )
    return GameName(name, problem, rival)


def suggest_name(layout: Layout, folder: Path) -> str:
    """A name that no other game folder has: `Anno 1800 (Old recordings)`."""
    base = folder.name if not name_problem(folder.name) else "Clips"
    parent = re.sub(r'[<>:"/\\|?*]', "", folder.parent.name or folder.drive).strip(" .")
    options = [base, f"{base} ({parent})"] if parent else [base]
    options += [f"{base} ({n})" for n in range(2, 100)]
    for option in options:
        try:
            layout.named([folder], option)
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
            return sorted(
                e.name for e in entries if is_video(e.name) and e.is_file() and not e.is_symlink()
            )
    except OSError:
        return []


def _has_clips(folder: Path, *, loose_only: bool) -> bool:
    if loose_only:
        return bool(_clips_in(folder))
    return any(names for _, names in walk_videos(folder))


def count_clips(layout: Layout, game_folder: Path) -> int:
    """How many clips a game folder has. Clips of a listed folder inside it are not its own."""
    return sum(
        len(names)
        for folder, names in walk_videos(game_folder, exclude=[layout.out_dir])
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
    avoid = [] if exclude is None else [exclude]
    folders: list[tuple[str, int]] = []
    named_after_folder = 0  # subfolders whose clips start with the subfolder's own name
    named_after_parent = 0
    for child in _subfolders(folder):
        if child == exclude:
            continue
        clips = [name for _, names in walk_videos(child, exclude=avoid) for name in names]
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


def backup_path(out_dir: Path | str) -> Path:
    return Path(out_dir) / VAULT_DIRNAME / BACKUP_FILENAME


def marker_path(out_dir: Path | str) -> Path:
    return Path(out_dir) / VAULT_DIRNAME / MARKER_FILENAME


def journal_path(out_dir: Path | str) -> Path:
    return Path(out_dir) / VAULT_DIRNAME / JOURNAL_FILENAME


def undo_journal_path(out_dir: Path | str) -> Path:
    return Path(out_dir) / VAULT_DIRNAME / UNDO_FILENAME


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
    guessing instead could send copies to the wrong place. Reads version 2 too (clipdump 0.5),
    also inside a journal that 0.5 left behind."""
    try:
        version = data["version"]
        if version not in _READABLE:
            raise ValueError(f"unknown version {version}")
        sources = tuple(Source(_full(s["path"]), Kind(s["kind"])) for s in data["sources"])
        games = tuple(Game(_full(g["folder"]), str(g["output"])) for g in data["games"])
        days = data.get("retention_days")
        if days is not None and (type(days) is not int or days < 0):
            raise ValueError("retention_days must be a whole number or null")
        if any(name_problem(g.output) for g in games):
            raise ValueError("a name is not allowed")
        if version == 2 and len({g.output.casefold() for g in games}) != len(games):
            raise ValueError("two games share a name")  # 0.5 never wrote that
        if len({path_key(g.folder) for g in games}) != len(games):
            raise ValueError("a game folder is listed twice")
        homes = tuple(_full(h) for h in data.get("old_quarantines", []))
        apart = tuple((_full(a), _full(b)) for a, b in data.get("kept_apart", []))
        clips = tuple(_full(c) for c in data.get("excluded_clips", []))
        left_out = tuple(_full(g) for g in data.get("excluded_games", []))
    except (KeyError, TypeError, ValueError) as exc:
        raise SourcesError(f"{where}: damaged list of source folders ({exc}). {_LOST}") from exc
    return Layout(out_dir, sources, games, days, homes, apart, clips, left_out)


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
    if layout.kept_apart:
        data["kept_apart"] = [[str(a), str(b)] for a, b in layout.kept_apart]
    if layout.excluded_clips:
        data["excluded_clips"] = [str(c) for c in layout.excluded_clips]
    if layout.excluded_games:
        data["excluded_games"] = [str(g) for g in layout.excluded_games]
    return data


def load_layout(out_dir: Path | str) -> Layout:
    """The recorded layout of an output folder; an empty one if nothing is recorded. An output
    folder made by clipdump 0.4 or older comes back with `legacy_root` set. Writes nothing."""
    layout = _load(Path(out_dir).resolve())
    return replace(layout, as_read=layout.folder_list)


def _load(out: Path) -> Layout:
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


def write_sources(out: Path, data: dict[str, Any]) -> None:
    """The only thing that writes `sources.json`. The caller holds the output folder's lock.

    A version 2 file is copied to `sources.v2.json` before version 3 takes its place, so the
    user can go back to clipdump 0.5, which refuses version 3. If that copy cannot be made, this
    raises and `sources.json` stays as it is. Raises OSError or SourcesError.
    """
    path = sources_path(out)
    if data["version"] == 2:  # undoing a move that 0.5 began: this is the list to go back to
        write_json_atomically(path, data)
        _keep_version_2(out)
    else:
        _keep_version_2(out)
        write_json_atomically(path, data)


def _keep_version_2(out: Path) -> None:
    """Copy `sources.json`, byte for byte, if it is version 2 and there is no copy yet."""
    path, backup = sources_path(out), backup_path(out)
    data = _read(path, "list of source folders")
    if not isinstance(data, dict) or data.get("version") != 2 or backup.exists():
        return
    # Written beside and renamed, so a crash never leaves half a copy that looks like a whole one.
    temp = backup.with_name(backup.name + ".tmp")
    with temp.open("wb") as handle:
        handle.write(path.read_bytes())
        handle.flush()
        os.fsync(handle.fileno())
    move_new(temp, backup)


def save_layout(layout: Layout) -> None:
    """Record the layout. The caller holds the output folder's lock. A layout that still needs
    the update is never written: that would hide that the update is missing."""
    if layout.needs_update:
        raise SourcesError(UPDATE_FIRST)
    try:
        write_sources(layout.out_dir, layout_to_json(layout))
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
