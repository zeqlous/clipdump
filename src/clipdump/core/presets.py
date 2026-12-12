"""Quality presets and the per-encoder ffmpeg flags that implement them.

Everything here is pure data and pure functions: no subprocesses. `encoder.py` calls
`video_args` to build commands, `scan` calls `estimate_output_size`, and `batch` calls
`skip_reason` to decide what not to touch.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from clipdump.core.outputs import is_clipdump_output
from clipdump.core.probe import MediaInfo


class Encoder(StrEnum):
    CPU = "cpu"
    NVENC = "nvenc"
    AMF = "amf"
    QSV = "qsv"

    @property
    def ffmpeg_name(self) -> str:
        return _FFMPEG_NAMES[self]


_FFMPEG_NAMES: dict[Encoder, str] = {
    Encoder.CPU: "libx265",
    Encoder.NVENC: "hevc_nvenc",
    Encoder.AMF: "hevc_amf",
    Encoder.QSV: "hevc_qsv",
}


@dataclass(frozen=True, slots=True)
class Preset:
    name: str
    description: str
    cpu_crf: int  # libx265 CRF: lower = better quality, bigger file
    cpu_preset: str  # x265 speed preset
    nvenc_cq: int
    nvenc_preset: str  # p1 (fastest) .. p7 (slowest, best)
    amf_qp: int
    qsv_quality: int  # global_quality (ICQ)
    skip_bitrate: int  # HEVC/AV1 sources at or below this (bits/s) are left alone
    estimated_ratio: float  # rough output/input video size; only used for `scan` estimates
    # Verification's bar: the worst sampled SSIM segment must reach this. Smaller presets
    # accept a little more loss; `--ssim-threshold` overrides it for one run.
    ssim_threshold: float


# CPU and NVENC are starting values; SSIM verification catches too-aggressive picks.
# QSV and AMF are calibrated on real 120 fps H.264 and 60 fps HEVC Apex Legends clips
# (Dec 2026): each is the highest number that clears its preset's SSIM threshold on a 36 Mbps
# excerpt and two full clips. Worst-segment SSIM / output size vs source, across the three:
#   QSV quality 25: 0.966-0.971 / 0.47-0.83x   balanced 26: 0.962-0.968 / 0.40-0.72x
#       archive 28: 0.950-0.960 / 0.31-0.54x
#   AMF quality 29: 0.962-0.974 / 0.58-1.06x   balanced 30: 0.956-0.971 / 0.52-0.96x
#       archive 32: 0.943-0.961 / 0.39-0.73x
# AMF (no B-frames) needs bigger files than QSV for the same SSIM, and on very high bitrate
# sources its quality preset can come out larger than the source (then the original is kept).
#
# `estimated_ratio` (scan's estimate) is one number per preset, set for AMF: `auto` picks AMF
# before QSV, and AMF makes the bigger files, so the estimate is close on AMF and promises
# less than QSV delivers. Checked against the test vaults (Dec 2026, today's settings only):
#   archive AMF, 4 clips: actual 0.51x of source size (was estimated at 0.25)
#   balanced QSV, 2 clips: actual 0.55x (was estimated at 0.40)
# Balanced AMF and quality have no vault results yet; they are scaled from those with the
# AMF-to-QSV and preset-to-preset size steps in the table above (balanced ~1.3x QSV and
# ~1.33x archive; quality ~1.1x balanced).
PRESETS: dict[str, Preset] = {
    "archive": Preset(
        name="archive",
        description="Smallest files; fine for clips you rarely rewatch.",
        cpu_crf=28,
        cpu_preset="medium",
        nvenc_cq=30,
        nvenc_preset="p7",
        amf_qp=32,
        qsv_quality=28,
        skip_bitrate=8_000_000,
        estimated_ratio=0.52,
        ssim_threshold=0.94,
    ),
    "balanced": Preset(
        name="balanced",
        description="Good quality at a big saving. The default.",
        cpu_crf=24,
        cpu_preset="medium",
        nvenc_cq=27,
        nvenc_preset="p5",
        amf_qp=30,
        qsv_quality=26,
        skip_bitrate=10_000_000,
        estimated_ratio=0.70,
        ssim_threshold=0.95,
    ),
    "quality": Preset(
        name="quality",
        description="Near-transparent; smaller savings.",
        cpu_crf=20,
        cpu_preset="slow",
        nvenc_cq=23,
        nvenc_preset="p6",
        amf_qp=29,
        qsv_quality=25,
        skip_bitrate=14_000_000,
        estimated_ratio=0.78,
        ssim_threshold=0.96,
    ),
}

DEFAULT_PRESET = "balanced"

_ALREADY_EFFICIENT = frozenset({"hevc", "av1"})


def get_preset(name: str) -> Preset:
    """Look up a preset by name (case-insensitive). Raises ValueError if unknown."""
    try:
        return PRESETS[name.strip().lower()]
    except KeyError:
        choices = ", ".join(PRESETS)
        raise ValueError(f"unknown preset {name!r}; choose one of: {choices}") from None


def video_args(preset: Preset, encoder: Encoder) -> list[str]:
    """The ffmpeg video-encoding arguments for this preset on this encoder.

    All variants emit HEVC tagged `hvc1` (so MP4s play in Windows/Apple players) and use
    quality-based rate control rather than a target bitrate.
    """
    tag = ["-tag:v", "hvc1"]
    match encoder:
        case Encoder.CPU:
            return [
                "-c:v", "libx265", "-preset", preset.cpu_preset,
                "-crf", str(preset.cpu_crf), "-pix_fmt", "yuv420p", *tag,
                "-x265-params", "log-level=error",
            ]  # fmt: skip
        case Encoder.NVENC:
            # `-b:v 0` stops NVENC applying a default bitrate cap on top of -cq.
            return [
                "-c:v", "hevc_nvenc", "-preset", preset.nvenc_preset, "-tune", "hq",
                "-rc", "vbr", "-cq", str(preset.nvenc_cq), "-b:v", "0",
                "-pix_fmt", "yuv420p", *tag,
            ]  # fmt: skip
        case Encoder.AMF:
            qp = str(preset.amf_qp)
            return [
                "-c:v", "hevc_amf", "-quality", "quality", "-rc", "cqp",
                "-qp_i", qp, "-qp_p", qp, "-pix_fmt", "yuv420p", *tag,
            ]  # fmt: skip
        case Encoder.QSV:
            return [
                "-c:v", "hevc_qsv", "-preset", "slow",
                "-global_quality", str(preset.qsv_quality), "-pix_fmt", "nv12", *tag,
            ]  # fmt: skip


def skip_reason(info: MediaInfo, preset: Preset) -> str | None:
    """Why this file should not be re-encoded, or None if it should be.

    A file clipdump wrote itself (tagged, see `outputs.py`) is never re-encoded. Re-encoding
    something that is already HEVC/AV1 at a low bitrate usually makes it bigger or visibly
    worse, so we leave those alone too.
    """
    if is_clipdump_output(info):
        return "already a clipdump output"
    codec = info.video.codec_name
    if codec in _ALREADY_EFFICIENT:
        bitrate = info.estimated_video_bitrate
        if bitrate <= preset.skip_bitrate:
            return f"already {codec} at {bitrate / 1_000_000:.1f} Mbps"
    return None


def estimate_output_size(info: MediaInfo, preset: Preset) -> int:
    """Rough output size in bytes. Only the video share shrinks; audio is copied as-is."""
    if skip_reason(info, preset) is not None:
        return info.size_bytes
    if info.bit_rate <= 0:
        return info.size_bytes
    video_share = min(info.estimated_video_bitrate / info.bit_rate, 1.0)
    factor = (1.0 - video_share) + video_share * preset.estimated_ratio
    return int(info.size_bytes * factor)
