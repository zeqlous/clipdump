"""Tests for clipdump.core.hwdetect. Hardware-dependent tests skip when no GPU encoder works."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from clipdump.core.hwdetect import (
    HARDWARE_PRIORITY,
    EncoderUnavailableError,
    HardwareReport,
    detect_encoders,
    parse_encoder_list,
    resolve_encoder,
)
from clipdump.core.presets import Encoder, get_preset, video_args
from clipdump.core.probe import probe
from conftest import require_tool

SAMPLE_LIST = """\
Encoders:
 V..... = Video
 ------
 V....D libx264              libx264 H.264 (codec h264)
 V....D libx265              libx265 H.265 / HEVC (codec hevc)
 V....D hevc_nvenc           NVIDIA NVENC hevc encoder (codec hevc)
 V....D hevc_qsv             HEVC (Intel Quick Sync Video acceleration) (codec hevc)
 A....D aac                  AAC (Advanced Audio Coding)
"""


def report(*working: Encoder) -> HardwareReport:
    return HardwareReport(listed=frozenset(working), working=frozenset(working))


def test_parse_encoder_list_finds_known_hevc_encoders() -> None:
    assert parse_encoder_list(SAMPLE_LIST) == {Encoder.CPU, Encoder.NVENC, Encoder.QSV}


def test_parse_encoder_list_handles_empty_output() -> None:
    assert parse_encoder_list("") == frozenset()


def test_auto_prefers_nvenc_then_amf_then_qsv() -> None:
    assert resolve_encoder("auto", report(Encoder.CPU, Encoder.QSV, Encoder.NVENC)) is Encoder.NVENC
    assert resolve_encoder("auto", report(Encoder.CPU, Encoder.QSV)) is Encoder.QSV


def test_auto_falls_back_to_cpu() -> None:
    assert resolve_encoder("auto", report(Encoder.CPU)) is Encoder.CPU


def test_explicit_unavailable_encoder_raises() -> None:
    with pytest.raises(EncoderUnavailableError, match="nvenc"):
        resolve_encoder("nvenc", report(Encoder.CPU))


def test_explicit_cpu_and_case_insensitivity() -> None:
    assert resolve_encoder(" CPU ", report(Encoder.CPU)) is Encoder.CPU


def test_unknown_encoder_name_raises_value_error() -> None:
    with pytest.raises(ValueError, match="auto, cpu, nvenc, amf, qsv"):
        resolve_encoder("vulkan", report(Encoder.CPU))


def test_real_detection_always_finds_cpu_encoder() -> None:
    assert Encoder.CPU in detect_encoders().working


@pytest.mark.slow
@pytest.mark.hardware
def test_detected_hardware_encoder_produces_hevc(clip_single_audio: Path, tmp_path: Path) -> None:
    working = detect_encoders().working
    hardware = [e for e in HARDWARE_PRIORITY if e in working]
    if not hardware:
        pytest.skip("no working hardware encoder on this machine")

    out = tmp_path / "hw.mp4"
    cmd = [
        require_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(clip_single_audio),
        *video_args(get_preset("balanced"), hardware[0]), "-c:a", "copy", str(out),
    ]  # fmt: skip
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    assert probe(out).video.codec_name == "hevc"
