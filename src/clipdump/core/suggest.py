"""Which games are probably the same one under two names. Looks at names only, and changes
nothing: the user decides, then `Layout.merged` or `Layout.with_kept_apart` records the answer.

Folders with exactly the same name are one game without asking (`Layout.name_of`), so what is
left are near misses: one of them was given another name before, a tag like `(PC)`, punctuation,
or a label at the end (`Valheim modded`). Any other extra word makes it a different title
(`Deep Rock Galactic Survivor`), and so does a different number (`Hades II`): those are never
suggested.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import IntEnum
from itertools import combinations
from pathlib import Path

from clipdump.core.paths import path_key
from clipdump.core.sources import Layout, SourcesError, looks_like_part


class Alike(IntEnum):
    NO = 0
    MAYBE = 1  # one is the other plus a label at the end
    LIKELY = 2  # the same apart from punctuation, capitals, or a tag at the start


@dataclass(frozen=True, slots=True)
class Suggestion:
    folders: tuple[Path, ...]  # every folder of the games that would become one
    name: str
    likely: bool  # offer it as chosen already; otherwise the user has to choose it


@dataclass(frozen=True, slots=True)
class _Game:
    name: str
    folders: tuple[Path, ...]

    @property
    def names(self) -> set[str]:
        """What it may be recognised by: the name in the output folder, and its folders' own."""
        return {self.name, *(f.name for f in self.folders)}


_TAG = re.compile(r"^(\s*(\([^)]*\)|\[[^\]]*\]))+")
_END_TAG = re.compile(r"(\s*(\([^)]*\)|\[[^\]]*\]))+\s*$")
# Words people add to a game's name for some of its clips, besides those of `looks_like_part`.
_LABELS = re.compile(r"backup|captures|copy|footage|gameplay|mod|modded|mods|sessions|streams?")
_ROMAN = re.compile(r"(?=.)x{0,3}(ix|iv|v?i{0,3})")  # 1 to 39; other letters are just words


def _without_tag(name: str) -> str:
    """`(PC) Valorant` -> `Valorant`. A name that is nothing but a tag stays as it is."""
    return _TAG.sub("", name).strip() or name


def _words(name: str) -> list[str]:
    text = _without_tag(name.casefold())
    text = re.sub(r"['’`™®©]", "", text)  # noqa: RUF001 (the apostrophe people really type)
    return re.findall(r"\d+|[^\W\d_]+", text)


def alike(a: str, b: str) -> Alike:
    """How likely two names mean the same game."""
    a, b = sorted((a, b), key=lambda name: len(_words(name)))
    short, long = _words(a), _words(b)
    if not short or _numbers(short) != _numbers(long):
        return Alike.NO
    if "".join(short) == "".join(long):  # `Half-Life` and `HalfLife`
        return Alike.LIKELY
    if long[: len(short)] != short:
        return Alike.NO
    extra = long[len(short) :]
    labels = all(_LABELS.fullmatch(word) or looks_like_part(word) for word in extra)
    in_brackets = _words(_END_TAG.sub("", _without_tag(b))) == short  # `Rust (Steam)`
    return Alike.MAYBE if labels or in_brackets else Alike.NO


def _numbers(words: list[str]) -> list[str]:
    return [w for w in words if w.isdigit() or _ROMAN.fullmatch(w)]


def suggestions(layout: Layout) -> list[Suggestion]:
    """Games to offer for merging, the likely ones first. Never two that the user keeps apart."""
    games = _games(layout)
    apart = {frozenset(map(path_key, pair)) for pair in layout.kept_apart}

    def kept_apart(some: Iterable[_Game], others: Iterable[_Game]) -> bool:
        theirs = [path_key(f) for g in others for f in g.folders]
        return any(
            frozenset((path_key(f), other)) in apart
            for g in some
            for f in g.folders
            for other in theirs
        )

    def degree(a: _Game, b: _Game) -> Alike:
        return max(alike(x, y) for x in a.names for y in b.names)

    degrees = {(a, b): degree(a, b) for a, b in combinations(games, 2)}
    groups = {game: [game] for game in games}  # the members share one list
    for (a, b), how in degrees.items():
        mine, other = groups[a], groups[b]
        if how is Alike.LIKELY and mine is not other and not kept_apart(mine, other):
            mine += other
            for game in other:
                groups[game] = mine

    found: list[Suggestion] = []
    offered: set[int] = set()
    for game in games:
        group = groups[game]
        if len(group) > 1 and id(group) not in offered:
            offered.add(id(group))
            found += _suggest(layout, group, likely=True)
    for (a, b), how in degrees.items():
        if how is Alike.MAYBE and groups[a] is not groups[b] and not kept_apart([a], [b]):
            found += _suggest(layout, [a, b], likely=False)
    return found


def _games(layout: Layout) -> list[_Game]:
    games: dict[str, _Game] = {}
    by_name = layout.folders_by_name()
    for folder in layout.game_folders():
        found = layout.name_of(folder)
        if found.problem and found.rival is None:
            continue  # Windows does not allow the name: the user has to choose one first
        if found.problem:
            games[path_key(folder)] = _Game(found.name, (folder,))
        elif found.name.casefold() not in games:
            key = found.name.casefold()
            games[key] = _Game(found.name, tuple(by_name[key]))
    return list(games.values())


def _suggest(layout: Layout, games: list[_Game], *, likely: bool) -> list[Suggestion]:
    """The suggestion for these games, if there is a name they can all have: the shortest one
    that is a real folder name, rather than one like `Rust (Old recordings)`. Never with a tag
    at the start, which says something about the clips and not about the game."""
    folders = tuple(f for g in games for f in g.folders)
    real = [g.name for g in games if g.name.casefold() in {f.name.casefold() for f in g.folders}]
    own = [f.name for f in folders]
    options: list[str] = []  # best first
    for names in (real, own, [g.name for g in games]):
        options += sorted(map(_without_tag, names), key=len)
    listed = [f for f in folders if layout.game_folder(f) == f]
    for name in dict.fromkeys(options):
        try:
            layout.merged(listed, name)
        except SourcesError:
            continue  # a game that is not among these has it, or Windows does not allow it
        return [Suggestion(folders, name, likely)]
    return []
