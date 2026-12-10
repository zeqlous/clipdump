"""Smoke tests proving the generated fixtures look the way other tests assume."""

from __future__ import annotations

import itertools
import json
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from conftest import VFR_FRAMES, require_tool


def _ffprobe(path: Path) -> dict[str, Any]:
    cmd = [
        require_tool("ffprobe"), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]  # fmt: skip
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(result.stdout)


def _streams(info: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [s for s in info["streams"] if s["codec_type"] == kind]


def test_single_audio_clip(clip_single_audio: Path) -> None:
    info = _ffprobe(clip_single_audio)
    video = _streams(info, "video")
    assert len(video) == 1
    assert video[0]["codec_name"] == "h264"
    assert len(_streams(info, "audio")) == 1
    assert float(info["format"]["duration"]) == pytest.approx(3.0, abs=0.25)


def test_two_audio_clip_keeps_track_order_and_tags(clip_two_audio: Path) -> None:
    info = _ffprobe(clip_two_audio)
    audio = _streams(info, "audio")
    assert [s["tags"]["language"] for s in audio] == ["eng", "jpn"]
    assert info["format"]["tags"]["title"] == "clipdump fixture"


def test_hevc_clip_is_hevc(clip_hevc_low: Path) -> None:
    video = _streams(_ffprobe(clip_hevc_low), "video")
    assert video[0]["codec_name"] == "hevc"


def test_vfr_clip_has_gaps_at_both_edges(clip_vfr_gaps: Path) -> None:
    """The VFR fixture really is VFR, with its first video frame after the file's start."""
    info = _ffprobe(clip_vfr_gaps)
    (video,) = _streams(info, "video")
    assert video["r_frame_rate"] == "60/1"
    assert int(video["nb_frames"]) == VFR_FRAMES
    assert Fraction(video["avg_frame_rate"]) < 59  # well below the nominal 60
    assert float(video["start_time"]) > float(info["format"]["start_time"])  # leading gap
    cmd = [
        require_tool("ffprobe"), "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts", "-of", "csv=p=0", str(clip_vfr_gaps),
    ]  # fmt: skip
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    pts = sorted(int(x.strip(",")) for x in out.split())
    steps = [b - a for a, b in itertools.pairwise(pts)]
    assert steps[0] == 5 * steps[1]  # first kept frame, then a 4-frame gap
    assert steps[-1] == 5 * steps[1]  # a 4-frame gap before the last kept frame


def test_library_layout(library: Path) -> None:
    mp4s = sorted(p.relative_to(library).as_posix() for p in library.rglob("*.mp4"))
    assert len(mp4s) == 4
    assert "Ünïcode Game/клип 剪辑.mp4" in mp4s
    assert (library / "Game One" / "notes.txt").is_file()


def test_fixture_mtime_is_preserved_in_library(library: Path, fixture_mtime: float) -> None:
    clip = library / "Game One" / "clip a.mp4"
    assert clip.stat().st_mtime == pytest.approx(fixture_mtime, abs=1.0)
