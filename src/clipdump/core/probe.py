"""Probe media files with ffprobe and return typed, immutable results.

Two layers: `parse_probe_output` is a pure function over ffprobe's JSON (easy to unit
test with hand-written dicts), and `probe` runs the ffprobe subprocess around it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

from clipdump.core.proc import run_process


class ProbeError(Exception):
    """ffprobe could not read the file, or it is not usable video."""


@dataclass(frozen=True, slots=True)
class VideoStream:
    index: int
    codec_name: str
    width: int
    height: int
    fps: float | None
    bit_rate: int | None  # bits per second; many containers (MKV) don't store it
    pix_fmt: str | None
    nb_frames: int | None  # only present in some containers (MP4 yes, MKV usually no)
    # Exact rates, kept as fractions so 30000/1001 survives. r_frame_rate is the stream's
    # nominal rate; avg_frame_rate is frames / duration. A recorder that drops frames gives
    # an average below the nominal rate (variable frame rate, VFR).
    r_frame_rate: Fraction | None = None
    avg_frame_rate: Fraction | None = None
    start_time: float | None = None  # seconds; where the stream's first frame sits
    duration: float | None = None  # seconds; the stream's own, not the container's


@dataclass(frozen=True, slots=True)
class AudioStream:
    index: int
    codec_name: str
    channels: int | None
    sample_rate: int | None
    bit_rate: int | None
    language: str | None
    title: str | None


@dataclass(frozen=True, slots=True)
class MediaInfo:
    path: Path
    format_name: str
    duration: float  # seconds
    size_bytes: int
    bit_rate: int  # whole-file bits per second (computed from size if ffprobe omits it)
    video_streams: tuple[VideoStream, ...]  # real video only; cover art is excluded
    audio_streams: tuple[AudioStream, ...]
    tags: dict[str, str]  # container-level metadata, keys lowercased
    start_time: float = 0.0  # seconds; the earliest stream start. FFmpeg measures from here.

    @property
    def video(self) -> VideoStream:
        """The primary (first) video stream. `parse_probe_output` guarantees one exists."""
        return self.video_streams[0]

    @property
    def estimated_video_bitrate(self) -> int:
        """Video bits per second: the stream's own value, else whole file minus audio."""
        if self.video.bit_rate:
            return self.video.bit_rate
        audio = sum(a.bit_rate or 0 for a in self.audio_streams)
        return max(self.bit_rate - audio, 0)


def _to_int(value: Any) -> int | None:
    """ffprobe reports numbers as strings and uses "N/A" for unknown; map both safely."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_fraction(value: Any) -> Fraction | None:
    """Parse "30000/1001" style rates. Returns None for "0/0", "N/A", or garbage."""
    if not value:
        return None
    try:
        rate = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None
    return rate if rate > 0 else None


def _fraction_to_float(value: Any) -> float | None:
    rate = _to_fraction(value)
    return float(rate) if rate is not None else None


def _lower_tags(raw: Any) -> dict[str, str]:
    """Normalise tag keys to lowercase; MP4 uses 'language', MKV may use 'LANGUAGE'."""
    if not isinstance(raw, dict):
        return {}
    return {str(k).lower(): str(v) for k, v in raw.items()}


def _is_cover_art(stream: dict[str, Any]) -> bool:
    disposition = stream.get("disposition") or {}
    return disposition.get("attached_pic") == 1


def _parse_video(stream: dict[str, Any]) -> VideoStream:
    fps = _fraction_to_float(stream.get("avg_frame_rate"))
    if fps is None:
        fps = _fraction_to_float(stream.get("r_frame_rate"))
    return VideoStream(
        index=_to_int(stream.get("index")) or 0,
        codec_name=str(stream.get("codec_name", "unknown")),
        width=_to_int(stream.get("width")) or 0,
        height=_to_int(stream.get("height")) or 0,
        fps=fps,
        bit_rate=_to_int(stream.get("bit_rate")),
        pix_fmt=stream.get("pix_fmt"),
        nb_frames=_to_int(stream.get("nb_frames")),
        r_frame_rate=_to_fraction(stream.get("r_frame_rate")),
        avg_frame_rate=_to_fraction(stream.get("avg_frame_rate")),
        start_time=_to_float(stream.get("start_time")),
        duration=_to_float(stream.get("duration")),
    )


def _parse_audio(stream: dict[str, Any]) -> AudioStream:
    tags = _lower_tags(stream.get("tags"))
    return AudioStream(
        index=_to_int(stream.get("index")) or 0,
        codec_name=str(stream.get("codec_name", "unknown")),
        channels=_to_int(stream.get("channels")),
        sample_rate=_to_int(stream.get("sample_rate")),
        bit_rate=_to_int(stream.get("bit_rate")),
        language=tags.get("language"),
        title=tags.get("title"),
    )


def parse_probe_output(data: dict[str, Any], path: Path) -> MediaInfo:
    """Convert ffprobe's `-print_format json` output into a `MediaInfo`.

    Raises ProbeError if the file has no video stream or no usable duration.
    """
    streams: list[dict[str, Any]] = data.get("streams") or []
    fmt: dict[str, Any] = data.get("format") or {}

    video = tuple(
        _parse_video(s) for s in streams if s.get("codec_type") == "video" and not _is_cover_art(s)
    )
    audio = tuple(_parse_audio(s) for s in streams if s.get("codec_type") == "audio")
    if not video:
        raise ProbeError(f"{path}: no video stream found")

    duration = _to_float(fmt.get("duration"))
    if duration is None:
        # Some containers only carry a per-stream duration.
        duration = next(
            (d for s in streams if (d := _to_float(s.get("duration"))) is not None), None
        )
    if duration is None or duration <= 0:
        raise ProbeError(f"{path}: could not determine duration")

    size_bytes = _to_int(fmt.get("size")) or 0
    bit_rate = _to_int(fmt.get("bit_rate"))
    if bit_rate is None:
        bit_rate = int(size_bytes * 8 / duration)

    return MediaInfo(
        path=path,
        format_name=str(fmt.get("format_name", "unknown")),
        duration=duration,
        size_bytes=size_bytes,
        bit_rate=bit_rate,
        video_streams=video,
        audio_streams=audio,
        tags=_lower_tags(fmt.get("tags")),
        start_time=_to_float(fmt.get("start_time")) or 0.0,
    )


def probe(path: Path | str, *, ffprobe: str = "ffprobe", timeout: float = 60.0) -> MediaInfo:
    """Run ffprobe on `path` and return a `MediaInfo`. Raises ProbeError on any failure."""
    path = Path(path)
    return parse_probe_output(run_ffprobe(path, ffprobe=ffprobe, timeout=timeout), path)


def run_ffprobe(
    path: Path | str, *, ffprobe: str = "ffprobe", timeout: float = 60.0
) -> dict[str, Any]:
    """Run ffprobe on `path` and return its raw JSON as a dict. Raises ProbeError on failure.

    Kept separate from parsing so the vault can cache the raw JSON: a cached probe goes back
    through `parse_probe_output`, so a later parser fix also applies to cached results.
    """
    path = Path(path)
    exe = shutil.which(ffprobe)
    if exe is None:
        raise ProbeError("ffprobe was not found on PATH")
    if not path.is_file():
        raise ProbeError(f"{path}: file not found")

    cmd = [
        exe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-i", str(path),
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
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(f"{path}: ffprobe timed out after {timeout:.0f}s") from exc

    if result.returncode != 0:
        detail = result.stderr.strip() or f"ffprobe exited with code {result.returncode}"
        raise ProbeError(f"{path}: {detail}")

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ProbeError(f"{path}: ffprobe returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise ProbeError(f"{path}: ffprobe returned unexpected JSON")
    return cast(dict[str, Any], data)
