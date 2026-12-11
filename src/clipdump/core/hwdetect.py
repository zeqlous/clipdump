"""Detect which HEVC encoders actually work on this machine.

Stage 1: parse `ffmpeg -encoders` (is it compiled in?).
Stage 2: run a tiny real encode per hardware encoder (does the driver/GPU accept it?).
"""

from __future__ import annotations

import functools
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from clipdump.core.presets import Encoder, get_preset, video_args
from clipdump.core.proc import run_process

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


def parse_encoder_list(text: str, names: Mapping[Encoder, str] | None = None) -> frozenset[Encoder]:
    """Extract the encoders we know about from `ffmpeg -encoders` output.

    `names` maps each Encoder to the ffmpeg encoder to look for; default: the HEVC ones.
    """
    found = {m.group(1) for line in text.splitlines() if (m := _ENCODER_ROW.match(line))}
    return frozenset(e for e in Encoder if (names or _HEVC_NAMES)[e] in found)


_HEVC_NAMES: dict[Encoder, str] = {e: e.ffmpeg_name for e in Encoder}


def _test_encode(
    encoder: Encoder, ffmpeg: str, timeout: float = 30.0, args: list[str] | None = None
) -> bool:
    """Encode ~0.5 s of synthetic video to the null muxer with the real flags (default: the
    balanced preset's HEVC flags)."""
    video = args if args is not None else video_args(get_preset("balanced"), encoder)
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=0.5",
        *video,
        "-f", "null", "-",
    ]  # fmt: skip
    try:
        result = run_process(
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


def missing_tools(names: tuple[str, ...] = ("ffmpeg", "ffprobe")) -> list[str]:
    """The tools clipdump needs that are not on PATH (empty when all are there)."""
    return [name for name in names if shutil.which(name) is None]


@functools.cache
def detect_encoders(ffmpeg: str = "ffmpeg") -> HardwareReport:
    """Probe this machine once per process; the result is cached."""
    exe = shutil.which(ffmpeg)
    if exe is None:
        raise EncoderUnavailableError("ffmpeg was not found on PATH")
    result = run_process(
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


def detect_encoders_with(
    names: Mapping[Encoder, str],
    test_args: Callable[[Encoder], list[str]],
    ffmpeg: str = "ffmpeg",
) -> HardwareReport:
    """Like `detect_encoders`, for another codec: `names` gives each Encoder's ffmpeg encoder
    and `test_args` the real video arguments to test-encode with. Not cached; callers cache."""
    exe = shutil.which(ffmpeg)
    if exe is None:
        raise EncoderUnavailableError("ffmpeg was not found on PATH")
    result = run_process(
        [exe, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    listed = parse_encoder_list(result.stdout, names)
    working = {Encoder.CPU} if Encoder.CPU in listed else set()
    working.update(
        e for e in HARDWARE_PRIORITY if e in listed and _test_encode(e, exe, args=test_args(e))
    )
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
