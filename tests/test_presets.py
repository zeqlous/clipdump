"""Tests for clipdump.core.presets: command building and skip/estimate logic."""

from __future__ import annotations

from pathlib import Path

import pytest

from clipdump.core.presets import (
    PRESETS,
    Encoder,
    estimate_output_size,
    get_preset,
    skip_reason,
    video_args,
)
from clipdump.core.probe import AudioStream, MediaInfo, VideoStream


def arg_after(args: list[str], flag: str) -> str:
    """The value that follows `flag` in an ffmpeg argument list."""
    return args[args.index(flag) + 1]


def make_info(
    codec: str = "h264",
    video_bps: int = 30_000_000,
    file_bps: int = 30_000_000,
    size: int = 100_000_000,
) -> MediaInfo:
    return MediaInfo(
        path=Path("x.mp4"),
        format_name="mov,mp4",
        duration=60.0,
        size_bytes=size,
        bit_rate=file_bps,
        video_streams=(VideoStream(0, codec, 1920, 1080, 60.0, video_bps, "yuv420p", 3600),),
        audio_streams=(AudioStream(1, "aac", 2, 48000, 160_000, "eng", None),),
        tags={},
    )


def test_get_preset_is_case_insensitive() -> None:
    assert get_preset("  Archive ") is PRESETS["archive"]


def test_unknown_preset_raises() -> None:
    with pytest.raises(ValueError, match="archive, balanced, quality"):
        get_preset("ultra")


def test_presets_are_ordered_by_quality() -> None:
    archive, balanced, quality = (PRESETS[n] for n in ("archive", "balanced", "quality"))
    assert archive.cpu_crf > balanced.cpu_crf > quality.cpu_crf
    assert archive.nvenc_cq > balanced.nvenc_cq > quality.nvenc_cq
    assert archive.qsv_quality > balanced.qsv_quality > quality.qsv_quality
    assert archive.amf_qp > balanced.amf_qp > quality.amf_qp
    assert archive.estimated_ratio < balanced.estimated_ratio < quality.estimated_ratio
    assert archive.ssim_threshold < balanced.ssim_threshold < quality.ssim_threshold


def test_ssim_thresholds() -> None:
    assert {n: p.ssim_threshold for n, p in PRESETS.items()} == {
        "archive": 0.94,
        "balanced": 0.95,
        "quality": 0.96,
    }


def test_cpu_args() -> None:
    args = video_args(PRESETS["balanced"], Encoder.CPU)
    assert arg_after(args, "-c:v") == "libx265"
    assert arg_after(args, "-crf") == "24"
    assert arg_after(args, "-preset") == "medium"


def test_nvenc_args() -> None:
    args = video_args(PRESETS["archive"], Encoder.NVENC)
    assert arg_after(args, "-c:v") == "hevc_nvenc"
    assert arg_after(args, "-rc") == "vbr"
    assert arg_after(args, "-cq") == "30"
    assert arg_after(args, "-b:v") == "0"
    assert arg_after(args, "-preset") == "p7"


def test_amf_args() -> None:
    args = video_args(PRESETS["balanced"], Encoder.AMF)
    assert arg_after(args, "-c:v") == "hevc_amf"
    assert arg_after(args, "-rc") == "cqp"
    assert arg_after(args, "-qp_i") == arg_after(args, "-qp_p") == "30"


def test_qsv_args() -> None:
    args = video_args(PRESETS["quality"], Encoder.QSV)
    assert arg_after(args, "-c:v") == "hevc_qsv"
    assert arg_after(args, "-global_quality") == "25"


@pytest.mark.parametrize("preset", list(PRESETS.values()), ids=lambda p: p.name)
@pytest.mark.parametrize("encoder", list(Encoder))
def test_every_combination_is_hevc_with_mp4_safe_tag(preset, encoder) -> None:  # type: ignore[no-untyped-def]
    args = video_args(preset, encoder)
    assert arg_after(args, "-c:v") == encoder.ffmpeg_name
    assert arg_after(args, "-tag:v") == "hvc1"
    assert "-pix_fmt" in args


@pytest.mark.parametrize("codec", ["hevc", "av1"])
def test_skip_low_bitrate_efficient_codecs(codec: str) -> None:
    info = make_info(codec=codec, video_bps=4_000_000, file_bps=4_200_000)
    reason = skip_reason(info, PRESETS["balanced"])
    assert reason is not None
    assert codec in reason


def test_no_skip_for_high_bitrate_hevc() -> None:
    info = make_info(codec="hevc", video_bps=25_000_000)
    assert skip_reason(info, PRESETS["balanced"]) is None


def test_no_skip_for_h264_even_at_low_bitrate() -> None:
    info = make_info(codec="h264", video_bps=2_000_000, file_bps=2_200_000)
    assert skip_reason(info, PRESETS["balanced"]) is None


def test_estimate_for_skipped_file_is_unchanged() -> None:
    info = make_info(codec="hevc", video_bps=4_000_000, file_bps=4_200_000)
    assert estimate_output_size(info, PRESETS["balanced"]) == info.size_bytes


def test_estimate_when_file_is_all_video() -> None:
    info = make_info(video_bps=30_000_000, file_bps=30_000_000, size=100_000_000)
    expected = int(100_000_000 * PRESETS["balanced"].estimated_ratio)
    assert estimate_output_size(info, PRESETS["balanced"]) == expected


def test_estimate_keeps_audio_share_untouched() -> None:
    # 20 of 30 Mbps is video (2/3 of the file); only that share shrinks.
    info = make_info(video_bps=20_000_000, file_bps=30_000_000, size=90_000_000)
    expected = int(90_000_000 * (1 / 3 + 2 / 3 * PRESETS["balanced"].estimated_ratio))
    assert estimate_output_size(info, PRESETS["balanced"]) == expected
