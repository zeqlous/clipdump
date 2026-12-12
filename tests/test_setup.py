"""core/setup.py: what the Folders page tells before anything is saved."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from types import SimpleNamespace

import pytest

from clipdump.core import setup
from clipdump.core.lock import LockError
from clipdump.core.setup import check_output, no_output_yet, preview_add
from clipdump.core.sources import Kind, Source, SourcesError, load_layout, save_layout


def touch(root: Path, *names: str) -> Path:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    return root.resolve()


def test_adding_a_collection_shows_its_games_and_what_is_listed_already(tmp_path: Path) -> None:
    """The author's case: Apex Legends first, then the folder above it."""
    captures = touch(tmp_path / "Captures", "Apex/a.mp4", "Apex/2025/b.mp4", "Halo/c.mp4")
    first = preview_add(no_output_yet(), captures / "Apex", Kind.GAME)
    assert [(g.name, g.clips, g.known) for g in first.games] == [("Apex", 2, False)]
    second = preview_add(first.layout, captures, Kind.COLLECTION)
    assert [(g.name, g.clips, g.known) for g in second.games] == [
        ("Apex", 2, True),
        ("Halo", 1, False),
    ]
    assert [g.name for g in second.new] == ["Halo"] and second.flagged == ()


def test_a_same_name_folder_comes_with_its_rival_and_a_free_name(tmp_path: Path) -> None:
    first = touch(tmp_path / "Captures" / "Apex", "a.mp4")
    second = touch(tmp_path / "Old" / "Apex", "a.mp4")
    layout = preview_add(no_output_yet(), first, Kind.GAME).layout
    (game,) = preview_add(layout, second, Kind.GAME).flagged
    assert (game.rival, game.suggestion) == (first, "Apex (Old)")


def test_the_chosen_folders_move_to_the_output_folder(tmp_path: Path) -> None:
    apex = touch(tmp_path / "Apex", "a.mp4")
    chosen = no_output_yet().with_source(apex, Kind.GAME).with_name(apex, "Apex 2")
    found = check_output(tmp_path / "out", chosen)
    assert not found.known and not (tmp_path / "out").exists()
    assert found.layout.out_dir == (tmp_path / "out").resolve()
    assert found.layout.sources == (Source(apex, Kind.GAME),)
    assert found.layout.name_of(apex).name == "Apex 2"


def test_a_folder_used_before_brings_its_own_list(tmp_path: Path) -> None:
    captures = touch(tmp_path / "Captures", "Apex/a.mp4")
    out = tmp_path / "out"
    recorded = load_layout(out).with_source(captures, Kind.COLLECTION)
    save_layout(recorded)
    chosen = no_output_yet().with_source(captures / "Apex", Kind.GAME)
    found = check_output(out, chosen)
    assert found.known and found.layout == recorded  # Apex is part of it already


def test_clips_cannot_go_into_their_own_folder(tmp_path: Path) -> None:
    apex = touch(tmp_path / "Apex", "a.mp4")
    chosen = no_output_yet().with_source(apex, Kind.GAME)
    with pytest.raises(SourcesError, match="different from the source"):
        check_output(apex, chosen)


def test_notes_about_the_output_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    apex = touch(tmp_path / "Apex", "a.mp4")
    chosen = no_output_yet().with_source(apex, Kind.GAME)
    usage = SimpleNamespace(free=500 * 2**30)
    monkeypatch.setattr(setup.shutil, "disk_usage", lambda _path: usage)
    out = tmp_path / "out"
    assert check_output(out, chosen).notes == ()
    touch(out, "notes.txt")
    (files,) = check_output(out, chosen).notes
    assert "never overwrites" in files
    usage.free = 3 * 2**30
    assert any("3.0 GB are free" in note for note in check_output(out, chosen).notes)
    monkeypatch.setattr(setup, "on_other_drive", lambda _folder, _out: True)
    assert any("not replace their originals" in note for note in check_output(out, chosen).notes)


def test_the_choice_is_recorded_under_the_lock(
    tmp_path: Path, held_elsewhere: Callable[..., AbstractContextManager[None]]
) -> None:
    apex = touch(tmp_path / "Apex", "a.mp4")
    layout = load_layout(tmp_path / "out").with_source(apex, Kind.GAME)
    with held_elsewhere(layout.out_dir, "compress"), pytest.raises(LockError):
        setup.finish(layout)
    assert load_layout(layout.out_dir).sources == ()
    setup.finish(layout)
    assert load_layout(layout.out_dir) == layout


def test_a_folder_that_is_not_there_cannot_be_added(tmp_path: Path) -> None:
    with pytest.raises(SourcesError):
        preview_add(no_output_yet(), tmp_path / "missing", Kind.GAME)
