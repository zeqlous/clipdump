"""Tests for clipdump.core.verify: pure helpers first, then real verification runs."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path

import pytest

from clipdump.core.encoder import EncodeOptions, encode
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.probe import probe
from clipdump.core.verify import (
    VerifyOptions,
    check_audio,
    check_duration,
    check_frames,
    check_ssim,
    decode_video,
    parse_packet_count,
    parse_ssim,
    plan_segments,
    source_frame_count,
    verify_output,
)

ARCHIVE_CPU = EncodeOptions(get_preset("archive"), Encoder.CPU)
# Lenient threshold: these tests check the verification machinery, not encoder quality.
OPTIONS = VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0)
ALL_CHECKS = ["probe", "duration", "audio_tracks", "decode", "frames", "ssim"]


# --- Pure helpers -------------------------------------------------------------------------


def test_plan_segments_spreads_start_middle_end() -> None:
    assert plan_segments(60.0, 3.0, 3) == [(0.0, 3.0), (28.5, 3.0), (57.0, 3.0)]
    assert plan_segments(4.0, 1.0, 3) == [(0.0, 1.0), (1.5, 1.0), (3.0, 1.0)]


def test_plan_segments_short_clip_is_compared_in_full() -> None:
    assert plan_segments(2.0, 3.0, 3) == [(0.0, 2.0)]


def test_plan_segments_other_counts() -> None:
    assert plan_segments(10.0, 2.0, 1) == [(0.0, 2.0)]
    assert plan_segments(10.0, 2.0, 2) == [(0.0, 2.0), (8.0, 2.0)]


def test_parse_ssim_reads_the_overall_score() -> None:
    line = (
        "[Parsed_ssim_0 @ 000001] SSIM Y:0.991 (20.5) U:0.995 (23.0) "
        "V:0.994 (22.4) All:0.992345 (21.2)\n"
    )
    assert parse_ssim("noise\n" + line) == pytest.approx(0.992345)
    assert parse_ssim("SSIM Y:1.0 All:1.000000 (inf)") == 1.0


def test_parse_ssim_without_a_summary_is_none() -> None:
    assert parse_ssim("") is None
    assert parse_ssim("Error while filtering") is None


def test_parse_packet_count() -> None:
    assert parse_packet_count('{"streams": [{"nb_read_packets": "90"}]}') == 90
    assert parse_packet_count('{"streams": []}') is None
    assert parse_packet_count("not json") is None


def test_check_duration() -> None:
    assert check_duration(60.0, 60.4, 0.5).passed
    assert not check_duration(60.0, 61.0, 0.5).passed


def test_check_audio() -> None:
    assert check_audio(2, 2).passed
    assert not check_audio(2, 1).passed


def test_check_frames() -> None:
    assert check_frames(100, 101, 1).passed
    assert not check_frames(100, 103, 1).passed
    unknown = check_frames(None, 100, 1)
    assert unknown.passed
    assert "not compared" in unknown.detail


def test_check_ssim_uses_the_worst_segment() -> None:
    assert check_ssim([0.99, 0.98, 0.97], 0.95).passed
    failed = check_ssim([0.99, 0.90, 0.97], 0.95)
    assert not failed.passed
    assert "0.9000" in failed.detail


def test_options_are_validated() -> None:
    for bad in (
        {"ssim_threshold": 0.0},
        {"ssim_threshold": 1.5},
        {"segment_seconds": 0.0},
        {"segments": 0},
    ):
        with pytest.raises(ValueError):
            VerifyOptions(**bad)  # type: ignore[arg-type]


# --- Real verification --------------------------------------------------------------------


@pytest.fixture(scope="module")
def good_output(tmp_path_factory: pytest.TempPathFactory, clip_two_audio: Path) -> Path:
    """The two-audio clip encoded once; several tests verify or damage copies of it."""
    final = tmp_path_factory.mktemp("verify") / "two.mp4"
    return encode(clip_two_audio, final, ARCHIVE_CPU).partial


def test_good_encode_passes_every_check(clip_two_audio: Path, good_output: Path) -> None:
    report = verify_output(probe(clip_two_audio), good_output, OPTIONS)
    assert report.passed, report.summary()
    assert [c.name for c in report.checks] == ALL_CHECKS
    assert len(report.ssim_scores) == 3
    assert all(score > 0.90 for score in report.ssim_scores)


def test_wrong_duration_and_audio_fail_before_the_expensive_checks(
    clip_single_audio: Path, good_output: Path
) -> None:
    # Pretend the 3 s single-track clip was the source of the 4 s two-track output.
    report = verify_output(probe(clip_single_audio), good_output, OPTIONS)
    assert not report.passed
    assert {c.name for c in report.failures} == {"duration", "audio_tracks"}
    assert report.ssim_scores == ()  # never got as far as SSIM


def test_audio_mode_is_respected(clip_two_audio: Path, tmp_path: Path) -> None:
    first_only = encode(
        clip_two_audio, tmp_path / "a.mp4", dataclasses.replace(ARCHIVE_CPU, audio="first")
    )
    source = probe(clip_two_audio)

    wrong = verify_output(source, first_only.partial, OPTIONS, audio="all")
    assert [c.name for c in wrong.failures] == ["audio_tracks"]

    right = verify_output(source, first_only.partial, OPTIONS, audio="first")
    assert right.passed, right.summary()


def test_ssim_below_threshold_fails(clip_two_audio: Path, good_output: Path) -> None:
    strict = VerifyOptions(ssim_threshold=1.0, segment_seconds=1.0)  # lossy output can't be perfect
    report = verify_output(probe(clip_two_audio), good_output, strict)
    assert [c.name for c in report.failures] == ["ssim"]
    assert len(report.ssim_scores) == 3


def test_truncated_output_fails(clip_two_audio: Path, good_output: Path, tmp_path: Path) -> None:
    data = good_output.read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(data[: len(data) // 2])
    report = verify_output(probe(clip_two_audio), cut, OPTIONS)
    assert not report.passed
    assert report.failures


def test_non_video_output_fails_at_probe(clip_two_audio: Path, tmp_path: Path) -> None:
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"definitely not a video" * 50)
    report = verify_output(probe(clip_two_audio), junk, OPTIONS)
    assert [c.name for c in report.failures] == ["probe"]


def test_decode_video_counts_frames(good_output: Path) -> None:
    decoded = decode_video(good_output)
    assert decoded.ok, decoded.messages
    assert decoded.frames == 120


def test_source_frame_count_for_mp4_and_mkv(
    clip_single_audio: Path, make_clip: Callable[..., Path], tmp_path: Path
) -> None:
    assert source_frame_count(probe(clip_single_audio)) == 90
    mkv = make_clip(tmp_path / "s.mkv", duration=2.0)
    assert source_frame_count(probe(mkv)) == 60  # counted from packets, no decoding
