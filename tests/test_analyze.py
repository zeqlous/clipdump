"""Tests for clipdump.core.analyze (real ffprobe on the fixture library)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from clipdump.core.analyze import analyze_library, summarize_by_game
from clipdump.core.presets import get_preset
from clipdump.core.scan import ScanError
from clipdump.core.sources import Kind, load_layout

PRESET = get_preset("balanced")


def test_analyze_library(library: Path) -> None:
    analyses = analyze_library(library, PRESET)
    by_name = {a.video.relative.as_posix(): a for a in analyses}
    assert list(by_name) == [
        "Already Small/tiny hevc.mp4",
        "Game One/clip a.mp4",
        "Game One/clip b.mp4",
        "Ünïcode Game/клип 剪辑.mp4",
    ]

    tiny = by_name["Already Small/tiny hevc.mp4"]
    assert tiny.skip is not None
    assert not tiny.will_compress
    assert tiny.estimated_saving == 0

    for name in ("Game One/clip a.mp4", "Game One/clip b.mp4", "Ünïcode Game/клип 剪辑.mp4"):
        analysis = by_name[name]
        assert analysis.will_compress
        assert analysis.info is not None
        assert analysis.info.video.codec_name == "h264"
        assert analysis.estimated_saving > 0


def test_unreadable_file_is_reported_not_raised(tmp_path: Path) -> None:
    bad = tmp_path / "G" / "bad.mp4"
    bad.parent.mkdir()
    bad.write_bytes(b"not a video" * 50)

    (analysis,) = analyze_library(tmp_path, PRESET)

    assert analysis.info is None
    assert analysis.error
    assert not analysis.will_compress
    assert analysis.estimated_saving == 0


def test_excluded_clips_have_no_savings(library: Path, tmp_path: Path) -> None:
    layout = load_layout(tmp_path / "out").with_source(library.resolve(), Kind.COLLECTION)
    game = library.resolve() / "Game One"
    layout = replace(layout, excluded_games=(game,))
    analyses = analyze_library(library, PRESET, layout=layout)
    one = {s.game: s for s in summarize_by_game(analyses)}["Game One"]
    assert (one.skipped, one.to_compress, one.estimated_saving) == (2, 0, 0)
    assert sum(a.estimated_saving for a in analyses) > 0  # the others still have theirs


def test_summarize_by_game(library: Path) -> None:
    summaries = {s.game: s for s in summarize_by_game(analyze_library(library, PRESET))}
    assert list(summaries) == ["Already Small", "Game One", "Ünïcode Game"]

    small = summaries["Already Small"]
    assert (small.files, small.skipped, small.to_compress, small.estimated_saving) == (1, 1, 0, 0)

    one = summaries["Game One"]
    assert (one.files, one.to_compress, one.skipped, one.unreadable) == (2, 2, 0, 0)
    assert one.estimated_saving > 0
    expected_size = sum(
        (library / "Game One" / n).stat().st_size for n in ("clip a.mp4", "clip b.mp4")
    )
    assert one.size_bytes == expected_size


def test_progress_callback_sees_every_file(library: Path) -> None:
    seen: list[tuple[int, int, str]] = []
    analyze_library(
        library, PRESET, on_file=lambda i, n, video: seen.append((i, n, video.path.name))
    )
    assert seen == [
        (1, 4, "tiny hevc.mp4"),
        (2, 4, "clip a.mp4"),
        (3, 4, "clip b.mp4"),
        (4, 4, "клип 剪辑.mp4"),
    ]


def test_exclude_prunes_a_folder(library: Path) -> None:
    analyses = analyze_library(library, PRESET, exclude=library / "Game One")
    assert {a.video.game for a in analyses} == {"Already Small", "Ünïcode Game"}


def test_missing_path_raises(tmp_path: Path) -> None:
    with pytest.raises(ScanError):
        analyze_library(tmp_path / "nope", PRESET)
