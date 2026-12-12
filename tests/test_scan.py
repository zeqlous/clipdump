"""Tests for clipdump.core.scan. Most use empty placeholder files: scan never opens them."""

from __future__ import annotations

from pathlib import Path

import pytest

from clipdump.core.scan import ScanError, group_by_game, output_path, scan


def touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def rel(files, root: Path) -> list[str]:  # type: ignore[no-untyped-def]
    return [f.path.relative_to(root).as_posix() for f in files]


def test_finds_videos_and_ignores_other_files(library: Path) -> None:
    files = scan(library)
    assert rel(files, library) == [
        "Already Small/tiny hevc.mp4",
        "Game One/clip a.mp4",
        "Game One/clip b.mp4",
        "Ünïcode Game/клип 剪辑.mp4",
    ]
    assert all(f.size_bytes > 0 for f in files)


def test_scan_records_mtime_in_nanoseconds(library: Path, fixture_mtime: float) -> None:
    # The vault fingerprints files by (path, size, mtime_ns); an integer avoids float compares.
    files = scan(library)
    assert all(f.mtime_ns == int(fixture_mtime * 1_000_000_000) for f in files)
    (single,) = scan(files[0].path)
    assert single.mtime_ns == files[0].mtime_ns


def test_groups_by_top_level_folder(library: Path) -> None:
    groups = group_by_game(scan(library))
    assert list(groups) == ["Already Small", "Game One", "Ünïcode Game"]
    assert len(groups["Game One"]) == 2


def test_nested_folders_belong_to_their_top_level_game(tmp_path: Path) -> None:
    touch(tmp_path / "Game" / "2024-01" / "clip.mp4")
    touch(tmp_path / "Game" / "clip2.mp4")
    groups = group_by_game(scan(tmp_path))
    assert list(groups) == ["Game"]
    assert len(groups["Game"]) == 2


def test_root_level_files_use_the_root_folder_name(tmp_path: Path) -> None:
    root = tmp_path / "Elden Ring"
    touch(root / "boss.mkv")
    (video,) = scan(root)
    assert video.game == "Elden Ring"


def test_exclude_prunes_output_directory(tmp_path: Path) -> None:
    touch(tmp_path / "G" / "a.mp4")
    touch(tmp_path / "out" / "G" / "a.mp4")
    files = scan(tmp_path, exclude=tmp_path / "out")
    assert rel(files, tmp_path) == ["G/a.mp4"]


def test_scan_single_file(tmp_path: Path) -> None:
    clip = touch(tmp_path / "solo.mp4")
    (video,) = scan(clip)
    assert video.path == clip
    assert video.inside == Path("solo.mp4")
    assert video.relative == Path(tmp_path.name) / "solo.mp4"  # its folder is the game


def test_scan_rejects_missing_path_and_non_video_file(tmp_path: Path) -> None:
    with pytest.raises(ScanError, match="not found"):
        scan(tmp_path / "nope")
    with pytest.raises(ScanError, match="not a recognised video"):
        scan(touch(tmp_path / "notes.txt"))


def test_partial_files_are_ignored(tmp_path: Path) -> None:
    touch(tmp_path / "G" / "a.mp4.partial")
    assert scan(tmp_path) == []


def test_output_path_mirrors_relative_structure(tmp_path: Path) -> None:
    touch(tmp_path / "src" / "Game One" / "sub" / "clip a.mp4")
    (video,) = scan(tmp_path / "src")
    assert (
        output_path(video, tmp_path / "out") == tmp_path / "out" / "Game One" / "sub" / "clip a.mp4"
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [("a.mp4", "a.mp4"), ("a.MKV", "a.mkv"), ("a.avi", "a.mkv"), ("a.webm", "a.mkv")],
)
def test_output_suffix_mapping(tmp_path: Path, name: str, expected: str) -> None:
    (video,) = scan(touch(tmp_path / "G" / name).parent)
    assert output_path(video, tmp_path / "out").name == expected
