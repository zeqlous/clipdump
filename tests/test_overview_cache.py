"""The saved scan (core/overview_cache.py): what goes in comes out, and nothing stale."""

from __future__ import annotations

import json
from datetime import datetime
from fractions import Fraction
from pathlib import Path

import pytest

from clipdump.core import overview_cache
from clipdump.core.analyze import FileAnalysis, judge
from clipdump.core.overview import FileState, FileStatus, LibraryOverview, games_of
from clipdump.core.presets import get_preset
from clipdump.core.probe import AudioStream, MediaInfo, VideoStream
from clipdump.core.scan import SkippedLink, VideoFile
from clipdump.core.sources import Kind, Layout, Source

PRESET = get_preset("balanced")


def made(tmp_path: Path) -> LibraryOverview:
    folder = tmp_path / "Captures" / "Rocket League"
    path = folder / "goal.mp4"
    video = VideoFile(path, folder, 200_000_000, 1_790_000_000_000_000_000, "Rocket League")
    rate = Fraction(120)
    stream = VideoStream(
        0, "h264", 2560, 1440, 120.0, 30_000_000, "yuv420p", 5400, rate, Fraction(119_000, 1001)
    )
    audio = AudioStream(1, "aac", 2, 48000, 160_000, "eng", None)
    info = MediaInfo(
        path, "mov,mp4", 45.0, 200_000_000, 35_000_000, (stream,), (audio,), {"a": "b"}, 0.25
    )
    done = FileStatus(
        judge(video, info, PRESET), FileState.COMPRESSED, "ok", tmp_path / "out.mp4", 90_000_000
    )
    broken = VideoFile(folder / "broken.mp4", folder, 10, 5)
    unread = FileStatus(FileAnalysis(broken, error="no video"), FileState.UNREADABLE, "no video")
    layout = Layout(tmp_path / "out", (Source(tmp_path / "Captures", Kind.COLLECTION),))
    files = (done, unread)
    when = datetime(2026, 12, 1, 18, 30).astimezone()
    links = (SkippedLink(tmp_path / "Captures" / "Hades", tmp_path / "H", tmp_path / "H"),)
    return LibraryOverview(
        layout, layout.out_dir, files, games_of(files, layout), scanned_at=when, links=links
    )


def test_a_saved_scan_is_read_back_as_it_was(tmp_path: Path) -> None:
    overview = made(tmp_path)
    cache = overview_cache.cache_path(tmp_path / "cache", overview.out_dir)
    overview_cache.save(cache, overview)
    assert overview_cache.load(cache, overview.layout, PRESET) == overview


def test_a_scan_of_other_folders_is_not_shown(tmp_path: Path) -> None:
    overview = made(tmp_path)
    cache = tmp_path / "scan.json"
    overview_cache.save(cache, overview)
    changed = overview.layout.with_source(tmp_path / "More", Kind.GAME)
    assert overview_cache.load(cache, changed, PRESET) is None


def test_a_missing_or_damaged_cache_is_no_scan(tmp_path: Path) -> None:
    layout = made(tmp_path).layout
    cache = tmp_path / "scan.json"
    assert overview_cache.load(cache, layout, PRESET) is None
    for content in ("{", '{"version": 99}', '{"version": 2}', "[]"):
        cache.write_text(content, encoding="utf-8")
        assert overview_cache.load(cache, layout, PRESET) is None


@pytest.mark.parametrize("version", [1, 2])
def test_a_scan_saved_by_an_older_version_is_not_shown(tmp_path: Path, version: int) -> None:
    """0.5 can call a clip blocked because "another game is already called ...", and 0.7 can have
    a clip in it twice, found through a link."""
    overview = made(tmp_path)
    cache = tmp_path / "scan.json"
    overview_cache.save(cache, overview)
    data = json.loads(cache.read_text(encoding="utf-8"))
    cache.write_text(json.dumps({**data, "version": version}), encoding="utf-8")
    assert overview_cache.load(cache, overview.layout, PRESET) is None


def test_each_output_folder_has_its_own_file(tmp_path: Path) -> None:
    first = overview_cache.cache_path(tmp_path, tmp_path / "a")
    assert first != overview_cache.cache_path(tmp_path, tmp_path / "b")
