"""Post-encode verification: is this output safe to keep?

Checks run cheapest-first and stop at the first failure. The pure helpers (`plan_segments`,
`parse_ssim`, `check_*`) are unit-tested without ffmpeg; `verify_output` ties them together
with the real tools.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from clipdump.core.encoder import AudioMode, ProgressParser
from clipdump.core.probe import MediaInfo, ProbeError, probe

_SSIM_ALL = re.compile(r"\bAll:(\d+(?:\.\d+)?)")


class VerifyError(Exception):
    """A verification tool could not run (as opposed to the output failing a check)."""


@dataclass(frozen=True, slots=True)
class VerifyOptions:
    ssim_threshold: float = 0.95  # the worst sampled segment must score at least this
    duration_tolerance: float = 0.5  # seconds
    frame_tolerance: int = 1
    segment_seconds: float = 3.0
    segments: int = 3  # spread evenly: start, middle, end

    def __post_init__(self) -> None:
        if not 0.0 < self.ssim_threshold <= 1.0:
            raise ValueError("ssim_threshold must be greater than 0 and at most 1")
        if self.segment_seconds <= 0:
            raise ValueError("segment_seconds must be positive")
        if self.segments < 1:
            raise ValueError("segments must be at least 1")


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True, slots=True)
class VerifyReport:
    checks: tuple[Check, ...]
    ssim_scores: tuple[float, ...] = ()

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c.passed for c in self.checks)

    @property
    def failures(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if not c.passed)

    def summary(self) -> str:
        """One line describing every failed check (empty string if all passed)."""
        return "; ".join(f"{c.name}: {c.detail}" for c in self.failures)


@dataclass(frozen=True, slots=True)
class DecodeResult:
    frames: int
    messages: tuple[str, ...]  # anything ffmpeg complained about while decoding

    @property
    def ok(self) -> bool:
        return not self.messages


# --- Pure helpers -------------------------------------------------------------------------


def plan_segments(duration: float, length: float, count: int = 3) -> list[tuple[float, float]]:
    """(start, length) pairs spread evenly from the very start to the very end.

    A clip no longer than one segment is compared in full.
    """
    length = min(length, duration)
    last_start = duration - length
    if count <= 1 or last_start <= 0:
        return [(0.0, length)]
    return [(round(last_start * i / (count - 1), 3), length) for i in range(count)]


def parse_ssim(stderr: str) -> float | None:
    """The overall ("All:") SSIM from ffmpeg's summary line, or None if absent."""
    matches = _SSIM_ALL.findall(stderr)
    return float(matches[-1]) if matches else None


def parse_packet_count(text: str) -> int | None:
    """Video packet count from `ffprobe -count_packets -of json` output."""
    try:
        streams = json.loads(text).get("streams") or []
        return int(streams[0]["nb_read_packets"])
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None


def check_duration(expected: float, actual: float, tolerance: float) -> Check:
    diff = abs(actual - expected)
    detail = f"source {expected:.2f}s, output {actual:.2f}s (off by {diff:.2f}s)"
    return Check("duration", diff <= tolerance, detail)


def check_audio(expected: int, actual: int) -> Check:
    detail = f"expected {expected} audio track(s), output has {actual}"
    return Check("audio_tracks", expected == actual, detail)


def check_frames(expected: int | None, actual: int, tolerance: int) -> Check:
    if expected is None:
        return Check("frames", True, f"{actual} frames (source count unavailable, not compared)")
    diff = abs(actual - expected)
    detail = f"source {expected} frames, output {actual} (off by {diff})"
    return Check("frames", diff <= tolerance, detail)


def check_ssim(scores: list[float], threshold: float) -> Check:
    worst = min(scores)
    listed = ", ".join(f"{s:.4f}" for s in scores)
    detail = f"worst {worst:.4f} vs threshold {threshold:.4f} (segments: {listed})"
    return Check("ssim", worst >= threshold, detail)


# --- Tool runners -------------------------------------------------------------------------


def _find(name: str) -> str:
    exe = shutil.which(name)
    if exe is None:
        raise VerifyError(f"{name} was not found on PATH")
    return exe


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def source_frame_count(info: MediaInfo, *, ffprobe: str = "ffprobe") -> int | None:
    """Frames in the source's first video stream.

    Uses the container's own count when it has one (MP4). Otherwise counts packets, which
    reads the file without decoding it: one packet per frame for video.
    """
    if info.video.nb_frames is not None:
        return info.video.nb_frames
    cmd = [
        _find(ffprobe), "-v", "error", "-count_packets", "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_packets", "-of", "json", "-i", str(info.path),
    ]  # fmt: skip
    result = _run(cmd)
    if result.returncode != 0:
        raise VerifyError(f"could not count source frames: {result.stderr.strip()[:200]}")
    return parse_packet_count(result.stdout)


def decode_video(path: Path, *, ffmpeg: str = "ffmpeg") -> DecodeResult:
    """Fully decode the first video stream to nowhere, counting frames and collecting errors."""
    cmd = [
        _find(ffmpeg), "-hide_banner", "-nostdin", "-nostats", "-v", "error",
        "-progress", "pipe:1", "-i", str(path),
        "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "null", "-",
    ]  # fmt: skip
    result = _run(cmd)

    parser = ProgressParser()
    frames = 0
    for line in result.stdout.splitlines():
        progress = parser.feed(line)
        if progress is not None:
            frames = progress.frame

    messages = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    if result.returncode != 0 and not messages:
        messages.append(f"ffmpeg exited with code {result.returncode}")
    return DecodeResult(frames=frames, messages=tuple(messages))


def measure_ssim(
    source: Path, output: Path, start: float, length: float, *, ffmpeg: str = "ffmpeg"
) -> float:
    """SSIM of one `length`-second segment of `output` against the same span of `source`."""
    seek = ["-ss", f"{start:.3f}", "-t", f"{length:.3f}"]
    graph = "[0:v:0]setpts=PTS-STARTPTS[o];[1:v:0]setpts=PTS-STARTPTS[s];[o][s]ssim"
    cmd = [
        _find(ffmpeg), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info",
        *seek, "-i", str(output), *seek, "-i", str(source),
        "-filter_complex", graph, "-an", "-f", "null", "-",
    ]  # fmt: skip
    result = _run(cmd)
    score = parse_ssim(result.stderr)
    if result.returncode != 0 or score is None:
        tail = " | ".join(result.stderr.strip().splitlines()[-3:])
        raise VerifyError(f"SSIM measurement failed at {start:.1f}s: {tail}")
    return score


# --- Putting it together ------------------------------------------------------------------


def verify_output(
    source: MediaInfo,
    output: Path,
    options: VerifyOptions | None = None,
    *,
    audio: AudioMode = "all",
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> VerifyReport:
    """Decide whether `output` is a faithful, playable version of `source`.

    Never raises for a bad output: problems become failed checks in the report. The output
    path may be a `.partial` file; ffprobe/ffmpeg identify the format from its contents.
    """
    options = options or VerifyOptions()
    checks: list[Check] = []
    scores: list[float] = []

    def report() -> VerifyReport:
        return VerifyReport(tuple(checks), tuple(scores))

    try:
        out_info = probe(output, ffprobe=ffprobe)
    except ProbeError as exc:
        checks.append(Check("probe", False, str(exc)))
        return report()
    checks.append(Check("probe", True, "output is readable"))

    checks.append(check_duration(source.duration, out_info.duration, options.duration_tolerance))
    expected_audio = (
        len(source.audio_streams) if audio == "all" else min(1, len(source.audio_streams))
    )
    checks.append(check_audio(expected_audio, len(out_info.audio_streams)))
    if not all(c.passed for c in checks):
        return report()  # don't spend minutes decoding a file that is already wrong

    try:
        try:
            expected_frames = source_frame_count(source, ffprobe=ffprobe)
        except VerifyError:
            expected_frames = None

        decoded = decode_video(output, ffmpeg=ffmpeg)
        if decoded.ok:
            checks.append(Check("decode", True, "decoded without errors"))
        else:
            shown = " | ".join(decoded.messages[:3])
            checks.append(Check("decode", False, f"{len(decoded.messages)} message(s): {shown}"))
        checks.append(check_frames(expected_frames, decoded.frames, options.frame_tolerance))
        if not all(c.passed for c in checks):
            return report()

        for start, length in plan_segments(
            source.duration, options.segment_seconds, options.segments
        ):
            scores.append(measure_ssim(source.path, output, start, length, ffmpeg=ffmpeg))
        checks.append(check_ssim(scores, options.ssim_threshold))
    except VerifyError as exc:
        checks.append(Check("verify", False, str(exc)))
    return report()
