"""Detect which HEVC encoders actually work on this machine.

Stage 1: parse `ffmpeg -encoders` (is it compiled in?).
Stage 2: run a tiny real encode per hardware encoder (does the driver/GPU accept it?).
"""

from __future__ import annotations

import functools
import re
import shutil
import subprocess
from dataclasses import dataclass

from clipdump.core.presets import Encoder, get_preset, video_args

# Order `auto` prefers hardware encoders in; CPU is the final fallback.
HARDWARE_PRIORITY: tuple[Encoder, ...] = (Encoder.NVENC, Encoder.AMF, Encoder.QSV)

# ffmpeg prints encoder rows like " V....D hevc_nvenc   NVIDIA NVENC hevc encoder".
_ENCODER_ROW = re.compile(r"^\s*V[.A-Z]{5}\s+(\S+)")


class EncoderUnavailableError(Exception):
    """The requested encoder cannot be used on this machine."""


@dataclass(frozen=True, slots=True)
class HardwareReport:
    listed: frozenset[Encoder]  # compiled into this ffmpeg build
    working: frozenset[Encoder]  # passed a real test encode (CPU counts if listed)


def parse_encoder_list(text: str) -> frozenset[Encoder]:
    """Extract the HEVC encoders we know about from `ffmpeg -encoders` output."""
    names = {m.group(1) for line in text.splitlines() if (m := _ENCODER_ROW.match(line))}
    return frozenset(e for e in Encoder if e.ffmpeg_name in names)


def _test_encode(encoder: Encoder, ffmpeg: str, timeout: float = 30.0) -> bool:
    """Encode ~0.5 s of synthetic video to the null muxer with the real balanced-preset flags."""
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=0.5",
        *video_args(get_preset("balanced"), encoder),
        "-f", "null", "-",
    ]  # fmt: skip
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


@functools.cache
def detect_encoders(ffmpeg: str = "ffmpeg") -> HardwareReport:
    """Probe this machine once per process; the result is cached."""
    exe = shutil.which(ffmpeg)
    if exe is None:
        raise EncoderUnavailableError("ffmpeg was not found on PATH")
    result = subprocess.run(
        [exe, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    listed = parse_encoder_list(result.stdout)
    working = {Encoder.CPU} if Encoder.CPU in listed else set()
    working.update(e for e in HARDWARE_PRIORITY if e in listed and _test_encode(e, exe))
    return HardwareReport(listed=listed, working=frozenset(working))


def resolve_encoder(requested: str, report: HardwareReport) -> Encoder:
    """Turn the CLI's `--encoder` value into a usable Encoder.

    `auto` picks the best working hardware encoder, else CPU. An explicit choice is never
    silently downgraded: asking for nvenc on a machine without it is an error.
    """
    choice = requested.strip().lower()
    if choice == "auto":
        for encoder in HARDWARE_PRIORITY:
            if encoder in report.working:
                return encoder
        choice = Encoder.CPU.value
    try:
        encoder = Encoder(choice)
    except ValueError:
        valid = ", ".join(["auto", *(e.value for e in Encoder)])
        raise ValueError(f"unknown encoder {requested!r}; choose one of: {valid}") from None
    if encoder not in report.working:
        raise EncoderUnavailableError(
            f"encoder {encoder.value!r} ({encoder.ffmpeg_name}) is not available on this machine"
        )
    return encoder
