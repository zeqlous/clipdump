"""clipdump.core.suggest: which games are offered for merging. Empty placeholder files only."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from clipdump.core.sources import Game, Kind, Layout, Source
from clipdump.core.suggest import Alike, alike, suggestions


@pytest.mark.parametrize(
    ("a", "b", "how"),
    [
        ("Hades", "hades", Alike.LIKELY),
        ("(PC) Valorant", "Valorant", Alike.LIKELY),
        ("[PC] [2024] Valorant", "Valorant", Alike.LIKELY),
        ("Half-Life", "Half Life", Alike.LIKELY),
        ("Half-Life", "HalfLife", Alike.LIKELY),
        ("Assassin's Creed", "Assassins Creed", Alike.LIKELY),
        ("Valheim", "Valheim modded", Alike.MAYBE),
        ("Rust", "Rust (Old recordings)", Alike.MAYBE),
        ("Rust", "[PC] Rust (Steam)", Alike.MAYBE),
        ("Tekken 8", "Tekken 8 highlights", Alike.MAYBE),
        ("The Witcher 3", "Witcher 3", Alike.NO),  # extra words only count at the end
        ("(X) The Forest", "Sons Of The Forest", Alike.NO),
        ("Deep Rock Galactic", "Deep Rock Galactic Survivor", Alike.NO),  # another title
        ("Deep Rock Galactic", "Deep Rock Galactic Survivor (Old)", Alike.NO),
        ("Hades", "Hades II", Alike.NO),
        ("Hades", "Hades 2", Alike.NO),
        ("Hades2", "Hades", Alike.NO),
        ("Hades II", "Hades III", Alike.NO),
        ("Mega Man", "Mega Man X", Alike.NO),
        ("Game 1 2", "Game 12", Alike.NO),
        ("Anno 1800", "Anno 1404", Alike.NO),
        ("Rust", "Trust", Alike.NO),  # letters are not words
        ("Tekken", "Valheim", Alike.NO),
        ("!!!", "???", Alike.NO),
        ("(PC)", "[PC]", Alike.LIKELY),  # nothing but a tag: then the tag is the name
    ],
)
def test_names(a: str, b: str, how: Alike) -> None:
    assert alike(a, b) is how and alike(b, a) is how


def library(tmp_path: Path, *folders: str) -> tuple[Layout, list[Path]]:
    paths = [(tmp_path / name).resolve() for name in folders]
    for path in paths:
        path.mkdir(parents=True)
        (path / "a.mp4").write_bytes(b"x")
    sources = tuple(Source(p, Kind.GAME) for p in paths)
    return Layout((tmp_path / "out").resolve(), sources), paths


def test_nothing_to_suggest_for_folders_that_share_already(tmp_path: Path) -> None:
    layout, _ = library(tmp_path, "Captures/Hades", "Old/hades", "Captures/Hades II")
    assert suggestions(layout) == []


def test_a_game_that_was_renamed_to_avoid_a_clash_is_suggested(tmp_path: Path) -> None:
    """What 0.5 asked for: the second folder got a name of its own."""
    layout, (first, second) = library(tmp_path, "Captures/Rocket League", "Old/Rocket League")
    layout = layout.named([first], "Rocket League (new)").named([second], "Rocket League")
    (found,) = suggestions(layout)
    assert (found.folders, found.name, found.likely) == ((first, second), "Rocket League", True)
    assert suggestions(layout.merged(found.folders, found.name)) == []


def test_keeping_them_separate_is_remembered(tmp_path: Path) -> None:
    layout, (a, b, c) = library(tmp_path, "Valheim", "Valheim modded", "(PC) Valheim")
    likely, *maybe = suggestions(layout)
    assert likely.folders == (a, c) and likely.name == "Valheim" and likely.likely
    assert [(s.folders, s.likely) for s in maybe] == [((a, b), False), ((b, c), False)]
    once = layout.with_kept_apart([(a, c), (b, a)])
    assert [s.folders for s in suggestions(once)] == [(b, c)]
    assert suggestions(once.with_kept_apart([(c, b)])) == []


@pytest.mark.parametrize(
    ("folders", "name", "likely"),
    [
        (("(X) Apex Legends", "Old/(X) Apex-Legends"), "Apex Legends", True),
        (("[PC] [2024] Valheim", "Valheim modded"), "Valheim", False),
        (("(X) Rust", "(X) Rust (Old recordings)"), "Rust", False),
        (("(PC)", "[PC]"), "(PC)", True),  # nothing but a tag
    ],
)
def test_a_suggested_name_never_starts_with_a_tag(
    tmp_path: Path, folders: tuple[str, ...], name: str, likely: bool
) -> None:
    layout, _ = library(tmp_path, *folders)
    (found,) = suggestions(layout)
    assert (found.name, found.likely) == (name, likely)


def test_a_name_that_another_game_has_is_not_suggested(tmp_path: Path) -> None:
    """A folder that is no longer listed still has the name, so the next best one is offered."""
    layout, (tagged, old) = library(tmp_path, "(X) Apex Legends", "Old/Apex Legends")
    layout = layout.named([old], "Apex Legends (Old)")
    gone = Game(tmp_path.resolve() / "Gone" / "Apex Legends", "Apex Legends")
    layout = replace(layout, games=(*layout.games, gone))
    (found,) = suggestions(layout)
    assert (found.folders, found.name) == ((tagged, old), "Apex Legends (Old)")


def test_kept_apart_also_counts_through_a_third_folder(tmp_path: Path) -> None:
    layout, (a, b, c) = library(tmp_path, "Half-Life", "Half Life", "HalfLife")
    assert [s.folders for s in suggestions(layout)] == [(a, b, c)]
    found = suggestions(layout.with_kept_apart([(b, c)]))
    assert all(not {b, c} <= set(s.folders) for s in found) and found


def test_separating_a_folder_does_not_bring_the_suggestion_back(tmp_path: Path) -> None:
    layout, (_first, second) = library(tmp_path, "Captures/Tekken", "Old/Tekken")
    assert suggestions(layout.with_name(second, "Tekken (Old)")) == []


def test_a_name_that_was_given_to_another_folder_is_suggested(tmp_path: Path) -> None:
    layout, (renamed, real) = library(tmp_path, "RL", "Rocket League")
    recorded = Layout(layout.out_dir, layout.sources[:1]).with_name(renamed, "Rocket League")
    both = recorded.with_source(real, Kind.GAME)
    assert both.name_of(real).rival == renamed
    (found,) = suggestions(both)
    merged = both.merged(found.folders, found.name)
    assert not merged.name_of(real).problem
