"""core/setup.py: what the Folders page tells before anything is saved."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from clipdump.core import setup
from clipdump.core.analyze import FileAnalysis
from clipdump.core.lock import LockError
from clipdump.core.overview import FileState, FileStatus, LibraryOverview
from clipdump.core.scan import VideoFile
from clipdump.core.setup import (
    check_output,
    estimate_space,
    no_output_yet,
    preview_add,
    suggest_output,
    videos_folder,
)
from clipdump.core.sources import Kind, Source, SourcesError, load_layout, save_layout


def touch(root: Path, *names: str) -> Path:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    return root.resolve()


def test_adding_a_collection_shows_its_games_and_what_is_listed_already(tmp_path: Path) -> None:
    """The author's case: Anno 1800 first, then the folder above it."""
    captures = touch(tmp_path / "Captures", "Anno/a.mp4", "Anno/2025/b.mp4", "Halo/c.mp4")
    first = preview_add(no_output_yet(), captures / "Anno", Kind.GAME)
    assert [(g.name, g.clips, g.known) for g in first.games] == [("Anno", 2, False)]
    second = preview_add(first.layout, captures, Kind.COLLECTION)
    assert [(g.name, g.clips, g.known) for g in second.games] == [
        ("Anno", 2, True),
        ("Halo", 1, False),
    ]
    assert [g.name for g in second.new] == ["Halo"] and second.flagged == ()


def test_a_same_name_folder_joins_the_game(tmp_path: Path) -> None:
    first = touch(tmp_path / "Captures" / "Anno", "a.mp4")
    second = touch(tmp_path / "Old" / "anno", "a.mp4")
    layout = preview_add(no_output_yet(), first, Kind.GAME).layout
    (tmp_path / "Empty" / "Anno").mkdir(parents=True)  # no clips: nothing to join
    layout = layout.with_source((tmp_path / "Empty" / "Anno").resolve(), Kind.GAME)
    preview = preview_add(layout, second, Kind.GAME)
    assert preview.flagged == () and [g.name for g in preview.games] == ["Anno"]
    assert preview.games[0].joins == (first,)
    halo = touch(tmp_path / "Halo", "a.mp4")
    assert preview_add(layout, halo, Kind.GAME).games[0].joins == ()


def test_a_name_given_to_another_folder_comes_with_its_rival_and_a_free_name(
    tmp_path: Path,
) -> None:
    first = touch(tmp_path / "Captures" / "Recordings", "a.mp4")
    second = touch(tmp_path / "Old" / "Anno", "a.mp4")
    layout = preview_add(no_output_yet(), first, Kind.GAME).layout.with_name(first, "Anno")
    (game,) = preview_add(layout, second, Kind.GAME).flagged
    assert (game.rival, game.suggestion) == (first, "Anno (Old)")


def test_merged_games_move_to_the_output_folder_too(tmp_path: Path) -> None:
    """Names, merges and "keep separate" come along. What is on record there already wins."""
    names = ["A/Anno", "B/Anno", "C/Anno modded", "D/Halo"]
    folders = [touch(tmp_path / name, "a.mp4") for name in names]
    chosen = no_output_yet()
    for folder in folders:
        chosen = chosen.with_source(folder, Kind.GAME)
    chosen = chosen.merged(folders[:3], "Anno").with_kept_apart([(folders[0], folders[3])])
    found = check_output(tmp_path / "new", chosen).layout
    assert found.folders_called("Anno") == folders[:3]
    assert found.kept_apart == chosen.kept_apart

    used = load_layout(tmp_path / "used").with_source(folders[0], Kind.GAME)
    save_layout(used.with_recorded(folders[:1]))
    assert check_output(used.out_dir, chosen).layout.folders_called("Anno") == folders[:3]
    save_layout(used.with_name(folders[0], "Mine"))
    both = check_output(used.out_dir, chosen).layout
    assert both.folders_called("Mine") == folders[:1]
    assert both.folders_called("Anno") == folders[1:3]


def test_the_chosen_folders_move_to_the_output_folder(tmp_path: Path) -> None:
    anno = touch(tmp_path / "Anno", "a.mp4")
    chosen = no_output_yet().with_source(anno, Kind.GAME).with_name(anno, "Anno 2")
    found = check_output(tmp_path / "out", chosen)
    assert not found.known and not (tmp_path / "out").exists()
    assert found.layout.out_dir == (tmp_path / "out").resolve()
    assert found.layout.sources == (Source(anno, Kind.GAME),)
    assert found.layout.name_of(anno).name == "Anno 2"


def test_a_folder_used_before_brings_its_own_list(tmp_path: Path) -> None:
    captures = touch(tmp_path / "Captures", "Anno/a.mp4")
    out = tmp_path / "out"
    recorded = load_layout(out).with_source(captures, Kind.COLLECTION)
    save_layout(recorded)
    chosen = no_output_yet().with_source(captures / "Anno", Kind.GAME)
    found = check_output(out, chosen)
    assert found.known and found.layout == recorded  # Anno is part of it already


def test_clips_cannot_go_into_their_own_folder(tmp_path: Path) -> None:
    anno = touch(tmp_path / "Anno", "a.mp4")
    chosen = no_output_yet().with_source(anno, Kind.GAME)
    with pytest.raises(SourcesError, match="different from the source"):
        check_output(anno, chosen)


def test_notes_about_the_output_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    anno = touch(tmp_path / "Anno", "a.mp4")
    chosen = no_output_yet().with_source(anno, Kind.GAME)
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
    anno = touch(tmp_path / "Anno", "a.mp4")
    layout = load_layout(tmp_path / "out").with_source(anno, Kind.GAME)
    with held_elsewhere(layout.out_dir, "compress"), pytest.raises(LockError):
        setup.finish(layout)
    assert load_layout(layout.out_dir).sources == ()
    setup.finish(layout)
    assert load_layout(layout.out_dir) == layout


def test_a_folder_that_is_not_there_cannot_be_added(tmp_path: Path) -> None:
    with pytest.raises(SourcesError):
        preview_add(no_output_yet(), tmp_path / "missing", Kind.GAME)


# --- Where the copies could go ----------------------------------------------------------------


def test_the_library_is_suggested_in_videos_on_the_same_drive(tmp_path: Path) -> None:
    clips = touch(tmp_path / "Captures", "Anno/a.mp4")
    videos = tmp_path / "Videos"
    videos.mkdir()
    assert suggest_output([clips], videos=videos) == videos / "clipdump"
    assert not (videos / "clipdump").exists()  # only a suggestion


def test_a_folder_that_holds_something_else_gets_a_number(tmp_path: Path) -> None:
    clips = touch(tmp_path / "Captures", "Anno/a.mp4")
    videos = touch(tmp_path / "Videos", "clipdump/holiday.txt")
    (videos / "clipdump 2").write_text("a file, not a folder")
    assert suggest_output([clips], videos=videos) == videos / "clipdump 3"


@pytest.mark.parametrize("contents", [(), (".clipdump/sources.json", "Anno/a.mp4")])
def test_an_empty_folder_or_clipdumps_own_is_used(
    tmp_path: Path, contents: tuple[str, ...]
) -> None:
    clips = touch(tmp_path / "Captures", "Anno/a.mp4")
    videos = tmp_path / "Videos"
    (videos / "clipdump").mkdir(parents=True)
    touch(videos / "clipdump", *contents)
    assert suggest_output([clips], videos=videos) == videos / "clipdump"


def test_a_source_folder_is_never_suggested_as_the_output(tmp_path: Path) -> None:
    videos = tmp_path / "Videos"
    clips = touch(videos / "clipdump" / "Anno", "a.mp4")  # empty apart from the recordings
    (videos / "clipdump" / ".clipdump").mkdir()
    assert suggest_output([clips.parent], videos=videos) == videos / "clipdump 2"  # it is one
    assert suggest_output([clips], videos=videos) == videos / "clipdump 2"  # inside it
    assert suggest_output([videos.resolve()], videos=videos) == videos / "clipdump"  # around it


@pytest.mark.parametrize("why", ["other drive", "no Videos folder"])
def test_otherwise_the_top_of_the_clips_drive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    clips = touch(tmp_path / "Captures", "Anno/a.mp4")
    videos = tmp_path / "Videos"
    if why == "other drive":
        videos.mkdir()
        monkeypatch.setattr(setup, "on_other_drive", lambda folder, out: True)
    # What is at the top of the real drive must not matter here, and is not looked at.
    monkeypatch.setattr(setup, "_free_for_library", lambda out, sources: True)
    assert suggest_output([clips], videos=videos) == Path(clips.anchor) / "clipdump"


def test_the_videos_folder_is_a_full_path() -> None:
    assert videos_folder().is_absolute()


def test_space_before_a_scan_is_all_clips_at_the_best_quality_ratio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clips = touch(tmp_path / "Captures", "Anno/a.mp4", "Halo/b.mp4")
    (clips / "Halo" / "b.mp4").write_bytes(b"x" * 999)
    layout = preview_add(no_output_yet(), clips, Kind.COLLECTION).layout
    monkeypatch.setattr(setup.shutil, "disk_usage", lambda path: SimpleNamespace(free=10_000))
    found = estimate_space(tmp_path / "new library", layout)
    assert (found.needed, found.free, found.at_most, found.short) == (780, 10_000, True, False)
    monkeypatch.setattr(setup.shutil, "disk_usage", lambda path: SimpleNamespace(free=779))
    assert estimate_space(tmp_path / "new library", layout).short


def test_space_after_a_scan_counts_only_the_clips_still_to_do(tmp_path: Path) -> None:
    video = VideoFile(tmp_path / "a.mp4", tmp_path, 100, 0)
    files = tuple(
        FileStatus(FileAnalysis(video, estimated_bytes=size), state)
        for state, size in (
            (FileState.TO_DO, 50),
            (FileState.FAILED, 20),
            (FileState.COMPRESSED, 1_000),
            (FileState.SKIPPED, 2_000),
            (FileState.UNREADABLE, None),
        )
    )
    layout = no_output_yet()
    overview = LibraryOverview(layout, layout.out_dir, files, ())
    found = estimate_space(tmp_path, layout, overview)
    assert (found.needed, found.at_most) == (70, False)
    assert found.free is not None


def test_finishing_the_setup_keeps_the_retention_and_exclusions_set_meanwhile(
    tmp_path: Path,
) -> None:
    out = (tmp_path / "out").resolve()
    captures = touch(tmp_path / "Captures", "Anno/a.mp4")
    save_layout(replace(load_layout(out).with_source(captures, Kind.COLLECTION), retention_days=30))
    layout = check_output(out, no_output_yet()).layout
    save_layout(replace(load_layout(out), retention_days=None, excluded_games=(captures / "Anno",)))
    setup.finish(layout)
    recorded = load_layout(out)
    assert recorded.retention_days is None and recorded.excluded_games == (captures / "Anno",)
