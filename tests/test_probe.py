"""Tests for clipdump.core.probe: pure parsing tests first, then real-ffprobe tests."""

from __future__ import annotations

import copy
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from clipdump.core.probe import ProbeError, parse_probe_output, probe, run_ffprobe

FAKE_PATH = Path("fake clip.mp4")

SAMPLE: dict[str, Any] = {
    "streams": [
        {
            "index": 0,
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1920,
            "height": 1080,
            "pix_fmt": "yuv420p",
            "avg_frame_rate": "60/1",
            "r_frame_rate": "60/1",
            "bit_rate": "30000000",
            "nb_frames": "3600",
            "disposition": {"attached_pic": 0},
        },
        {
            "index": 1,
            "codec_type": "audio",
            "codec_name": "aac",
            "channels": 2,
            "sample_rate": "48000",
            "bit_rate": "160000",
            "tags": {"language": "eng", "title": "Game"},
        },
        {
            "index": 2,
            "codec_type": "audio",
            "codec_name": "aac",
            "channels": 1,
            "sample_rate": "48000",
            "bit_rate": "160000",
            "tags": {"LANGUAGE": "jpn"},
        },
    ],
    "format": {
        "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
        "duration": "60.000000",
        "size": "230000000",
        "bit_rate": "30700000",
        "tags": {"Title": "My clip"},
    },
}


def sample() -> dict[str, Any]:
    """A fresh deep copy, so each test can mutate it freely."""
    return copy.deepcopy(SAMPLE)


# --- Pure parsing (no ffmpeg needed) ---------------------------------------------------


def test_parse_typical_file() -> None:
    info = parse_probe_output(sample(), FAKE_PATH)
    assert info.path == FAKE_PATH
    assert info.duration == 60.0
    assert info.size_bytes == 230_000_000
    assert info.bit_rate == 30_700_000
    assert info.tags == {"title": "My clip"}

    video = info.video
    assert (video.codec_name, video.width, video.height) == ("h264", 1920, 1080)
    assert video.fps == 60.0
    assert video.bit_rate == 30_000_000
    assert video.nb_frames == 3600

    assert [a.language for a in info.audio_streams] == ["eng", "jpn"]  # case-insensitive keys
    assert info.audio_streams[0].title == "Game"
    assert info.audio_streams[1].channels == 1


def test_fps_falls_back_to_r_frame_rate() -> None:
    data = sample()
    data["streams"][0]["avg_frame_rate"] = "0/0"
    data["streams"][0]["r_frame_rate"] = "30000/1001"
    assert parse_probe_output(data, FAKE_PATH).video.fps == pytest.approx(29.97, abs=0.01)


def test_exact_rates_and_start_times_are_parsed() -> None:
    data = sample()
    data["streams"][0].update(
        r_frame_rate="120/1",
        avg_frame_rate="15968256/138265",  # a real ReLive clip that dropped frames
        start_time="0.066667",
        duration="45.008138",
    )
    data["format"]["start_time"] = "0.000000"
    info = parse_probe_output(data, FAKE_PATH)
    assert info.video.r_frame_rate == Fraction(120)
    assert info.video.avg_frame_rate == Fraction(15968256, 138265)
    assert info.video.start_time == pytest.approx(0.066667)
    assert info.video.duration == pytest.approx(45.008138)
    assert info.start_time == 0.0


def test_missing_rates_and_start_times_are_none_or_zero() -> None:
    data = sample()
    data["streams"][0]["r_frame_rate"] = "0/0"
    del data["streams"][0]["avg_frame_rate"]
    info = parse_probe_output(data, FAKE_PATH)
    assert info.video.r_frame_rate is None
    assert info.video.avg_frame_rate is None
    assert info.video.start_time is None
    assert info.video.duration is None
    assert info.start_time == 0.0


def test_video_bitrate_estimated_when_stream_lacks_it() -> None:
    data = sample()
    del data["streams"][0]["bit_rate"]
    info = parse_probe_output(data, FAKE_PATH)
    assert info.video.bit_rate is None
    assert info.estimated_video_bitrate == 30_700_000 - 2 * 160_000


def test_file_bitrate_computed_from_size_when_missing() -> None:
    data = sample()
    del data["format"]["bit_rate"]
    info = parse_probe_output(data, FAKE_PATH)
    assert info.bit_rate == int(230_000_000 * 8 / 60.0)


def test_na_values_become_none() -> None:
    data = sample()
    data["streams"][0]["nb_frames"] = "N/A"
    data["streams"][0]["bit_rate"] = "N/A"
    video = parse_probe_output(data, FAKE_PATH).video
    assert video.nb_frames is None
    assert video.bit_rate is None


def test_cover_art_is_not_treated_as_video() -> None:
    data = sample()
    data["streams"].append(
        {
            "index": 3,
            "codec_type": "video",
            "codec_name": "mjpeg",
            "width": 100,
            "height": 100,
            "disposition": {"attached_pic": 1},
        }
    )
    info = parse_probe_output(data, FAKE_PATH)
    assert len(info.video_streams) == 1
    assert info.video.codec_name == "h264"


def test_no_video_stream_raises() -> None:
    data = sample()
    data["streams"] = [s for s in data["streams"] if s["codec_type"] != "video"]
    with pytest.raises(ProbeError, match="no video stream"):
        parse_probe_output(data, FAKE_PATH)


def test_missing_duration_raises() -> None:
    data = sample()
    del data["format"]["duration"]
    with pytest.raises(ProbeError, match="duration"):
        parse_probe_output(data, FAKE_PATH)


# --- Real ffprobe against the generated fixtures ---------------------------------------


def test_probe_single_audio_clip(clip_single_audio: Path) -> None:
    info = probe(clip_single_audio)
    assert info.duration == pytest.approx(3.0, abs=0.25)
    assert info.size_bytes == clip_single_audio.stat().st_size
    assert info.video.codec_name == "h264"
    assert (info.video.width, info.video.height) == (640, 360)
    assert info.video.fps == pytest.approx(30.0)
    assert info.video.nb_frames == 90
    assert info.estimated_video_bitrate > 0
    assert len(info.audio_streams) == 1
    assert info.tags.get("title") == "clipdump fixture"


def test_probe_two_audio_clip_keeps_order_and_language(clip_two_audio: Path) -> None:
    info = probe(clip_two_audio)
    assert [a.language for a in info.audio_streams] == ["eng", "jpn"]
    assert info.video.nb_frames == 120


def test_run_ffprobe_returns_raw_json_that_parses_like_probe(clip_single_audio: Path) -> None:
    data = run_ffprobe(clip_single_audio)
    assert "streams" in data and "format" in data
    assert parse_probe_output(data, clip_single_audio) == probe(clip_single_audio)


def test_probe_hevc_clip(clip_hevc_low: Path) -> None:
    assert probe(clip_hevc_low).video.codec_name == "hevc"


def test_probe_handles_spaces_and_unicode_paths(library: Path) -> None:
    info = probe(library / "Ünïcode Game" / "клип 剪辑.mp4")
    assert info.video.codec_name == "h264"


def test_probe_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ProbeError, match="not found"):
        probe(tmp_path / "nope.mp4")


def test_probe_non_video_file_raises(library: Path) -> None:
    with pytest.raises(ProbeError):
        probe(library / "Game One" / "notes.txt")
