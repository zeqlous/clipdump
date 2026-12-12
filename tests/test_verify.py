"""Tests for clipdump.core.verify: pure helpers first, then real verification runs."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

import pytest

from clipdump.core.encoder import EncodeOptions, encode
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.probe import MediaInfo, VideoStream, probe
from clipdump.core.verify import (
    VerifyOptions,
    check_audio,
    check_duration,
    check_frames,
    check_ssim,
    decode_video,
    expected_cfr_frames,
    explain_decode,
    parse_packet_count,
    parse_ssim,
    plan_segments,
    source_frame_count,
    verify_output,
)
from conftest import VFR_CFR_FRAMES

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


def test_check_frames_names_its_basis() -> None:
    check = check_frames(5401, 5401, 1, basis="constant 120/1 fps")
    assert check.passed
    assert check.detail.startswith("constant 120/1 fps 5401 frames")


def cfr_source(
    duration: float, video_start: float | None, video_duration: float | None, start: float = 0.0
) -> MediaInfo:
    video = VideoStream(
        0, "h264", 1920, 1080, None, None, "yuv420p", None,
        start_time=video_start, duration=video_duration,
    )  # fmt: skip
    return MediaInfo(Path("x.mp4"), "mp4", duration, 1, 1, (video,), (), {}, start_time=start)


def test_expected_cfr_frames_for_a_real_relive_clip() -> None:
    # 07.21-19.37: 5198 frames over 45.008138 s at a nominal 120 fps; ffmpeg made 5401.
    source = cfr_source(45.008138, 0.0, 45.008138)
    assert expected_cfr_frames(source, Fraction(120)) == 5401


def test_expected_cfr_frames_counts_a_late_video_start() -> None:
    # Video starts 4 frames (60 fps) after the audio: ffmpeg fills those frames too.
    source = cfr_source(1.0, 4 / 60, 52 / 60)
    assert expected_cfr_frames(source, Fraction(60)) == 56


def test_expected_cfr_frames_when_the_video_starts_the_file() -> None:
    # No audio: the file starts where the video starts, so nothing is filled at the front.
    source = cfr_source(51 / 60, 4 / 60, 51 / 60, start=4 / 60)
    assert expected_cfr_frames(source, Fraction(60)) == 51


def test_expected_cfr_frames_falls_back_to_the_container_duration() -> None:
    assert expected_cfr_frames(cfr_source(2.0, None, None), Fraction(30000, 1001)) == 60


def test_out_of_order_decode_is_explained_in_plain_english() -> None:
    messages = (
        "[null @ 0000027f] Application provided invalid, non monotonically increasing dts "
        "to muxer in stream 0: 966 >= 966",
    )
    detail = explain_decode(messages)
    assert detail.startswith("frames decode with out-of-order timestamps")
    assert "966 >= 966" in detail  # ffmpeg's own words are kept


def test_other_decode_errors_are_shown_as_is() -> None:
    detail = explain_decode(("error while decoding MB 3 4", "concealing 10 errors"))
    assert detail == "2 message(s): error while decoding MB 3 4 | concealing 10 errors"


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


@pytest.mark.slow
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


@pytest.mark.slow
def test_audio_mode_is_respected(clip_two_audio: Path, tmp_path: Path) -> None:
    first_only = encode(
        clip_two_audio, tmp_path / "a.mp4", dataclasses.replace(ARCHIVE_CPU, audio="first")
    )
    source = probe(clip_two_audio)

    wrong = verify_output(source, first_only.partial, OPTIONS, audio="all")
    assert [c.name for c in wrong.failures] == ["audio_tracks"]

    right = verify_output(source, first_only.partial, OPTIONS, audio="first")
    assert right.passed, right.summary()


@pytest.mark.slow
def test_ssim_below_threshold_fails(clip_two_audio: Path, good_output: Path) -> None:
    strict = VerifyOptions(ssim_threshold=1.0, segment_seconds=1.0)  # lossy output can't be perfect
    report = verify_output(probe(clip_two_audio), good_output, strict)
    assert [c.name for c in report.failures] == ["ssim"]
    assert len(report.ssim_scores) == 3


@pytest.mark.slow
def test_truncated_output_fails(clip_two_audio: Path, good_output: Path, tmp_path: Path) -> None:
    data = good_output.read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(data[: len(data) // 2])
    report = verify_output(probe(clip_two_audio), cut, OPTIONS)
    assert not report.passed
    assert report.failures


@pytest.mark.slow
def test_damage_in_the_middle_fails_the_decode_check(
    clip_two_audio: Path, good_output: Path, tmp_path: Path
) -> None:
    """Still a readable file with the right length and tracks: only decoding finds the damage."""
    data = bytearray(good_output.read_bytes())
    start = data.index(b"mdat") + (len(data) - data.index(b"mdat")) // 3
    data[start : start + 4000] = b"\xa5" * 4000
    damaged = tmp_path / "damaged.mp4"
    damaged.write_bytes(data)
    report = verify_output(probe(clip_two_audio), damaged, OPTIONS)
    assert not report.passed
    assert "decode" in [c.name for c in report.failures], report.checks


def test_non_video_output_fails_at_probe(clip_two_audio: Path, tmp_path: Path) -> None:
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"definitely not a video" * 50)
    report = verify_output(probe(clip_two_audio), junk, OPTIONS)
    assert [c.name for c in report.failures] == ["probe"]


@pytest.mark.slow
def test_decode_video_counts_frames(good_output: Path) -> None:
    decoded = decode_video(good_output)
    assert decoded.ok, decoded.messages
    assert decoded.frames == 120


@pytest.fixture(scope="module")
def vfr_cfr_output(tmp_path_factory: pytest.TempPathFactory, clip_vfr_gaps: Path) -> Path:
    """The VFR fixture converted to constant 60 fps (55 frames from the source's 43)."""
    final = tmp_path_factory.mktemp("verify_vfr") / "vfr.mp4"
    return encode(clip_vfr_gaps, final, ARCHIVE_CPU, cfr=Fraction(60)).partial


@pytest.mark.slow
def test_cfr_output_passes_with_the_converted_frame_count(
    clip_vfr_gaps: Path, vfr_cfr_output: Path
) -> None:
    report = verify_output(probe(clip_vfr_gaps), vfr_cfr_output, OPTIONS, cfr_rate=Fraction(60))
    assert report.passed, report.summary()
    frames = next(c for c in report.checks if c.name == "frames")
    assert frames.detail.startswith(f"constant 60/1 fps {VFR_CFR_FRAMES} frames")


@pytest.mark.slow
def test_cfr_output_still_fails_against_the_source_count(
    clip_vfr_gaps: Path, vfr_cfr_output: Path
) -> None:
    """Without the rate, the frame check compares against the source's 43 and fails: the
    conversion is accepted only when the caller says it asked for it."""
    report = verify_output(probe(clip_vfr_gaps), vfr_cfr_output, OPTIONS)
    assert [c.name for c in report.failures] == ["frames"]


@pytest.mark.slow
def test_cfr_output_fails_against_the_wrong_rate(clip_vfr_gaps: Path, vfr_cfr_output: Path) -> None:
    report = verify_output(probe(clip_vfr_gaps), vfr_cfr_output, OPTIONS, cfr_rate=Fraction(50))
    assert [c.name for c in report.failures] == ["frames"]


@pytest.fixture(scope="module")
def plain_scores(
    tmp_path_factory: pytest.TempPathFactory, make_clip: Callable[..., Path]
) -> tuple[float, ...]:
    """SSIM of a normal encode of a source that starts at 0: the usual score to compare with."""
    folder = tmp_path_factory.mktemp("offset_plain")
    source = make_clip(folder / "plain.mp4", duration=3.0, size="320x180")
    report = verify_output(
        probe(source), encode(source, folder / "o.mp4", ARCHIVE_CPU).partial, OPTIONS
    )
    assert report.passed, report.summary()
    return report.ssim_scores


@pytest.mark.slow
@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        # The whole file shifted to 10 s; audio priming puts the file's start 21 ms before
        # the video's, a fraction of a frame.
        ("file_offset.mp4", {"output_args": ["-output_ts_offset", "10"]}),
        # Video starting a fraction of a frame after the audio, in MKV's millisecond timestamps.
        ("video_late.mkv", {"video_delay": 0.0213}),
        # MKV with no offset at all: its millisecond timestamps alone used to mispair frames.
        ("plain.mkv", {}),
    ],
)
def test_normal_encode_of_offset_source_scores_as_usual(
    tmp_path: Path,
    make_clip: Callable[..., Path],
    plain_scores: tuple[float, ...],
    name: str,
    kwargs: dict[str, object],
) -> None:
    """Same content as `plain_scores`, so the same encode must score the same, segment by
    segment. A misaligned pairing compares neighbouring frames and scores far lower."""
    source = make_clip(tmp_path / name, duration=3.0, size="320x180", **kwargs)
    info = probe(source)
    assert info.video.start_time is not None
    if name != "plain.mkv":
        assert info.video.start_time > 0  # the case under test really has an offset
    output = encode(source, tmp_path / "o.mp4", ARCHIVE_CPU).partial
    report = verify_output(info, output, OPTIONS)
    assert report.passed, report.summary()
    assert report.ssim_scores == pytest.approx(plain_scores, abs=0.005)


def test_source_frame_count_for_mp4_and_mkv(
    clip_single_audio: Path, make_clip: Callable[..., Path], tmp_path: Path
) -> None:
    assert source_frame_count(probe(clip_single_audio)) == 90
    mkv = make_clip(tmp_path / "s.mkv", duration=2.0)
    assert source_frame_count(probe(mkv)) == 60  # counted from packets, no decoding
