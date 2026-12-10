"""Cut a time range out of one clip into a new file. The source is only read.

Two modes:
- Lossless (default): stream copy, no re-encode. A copy can only start on a keyframe, so the
  start is moved back to the keyframe at or before it, and the range actually used is
  reported.
- Precise: re-encode with the compress preset/encoder for a frame-exact cut.

Pure layer: `check_range`, `parse_keyframes`, `snap_to_keyframe`, `build_trim_command`.
Runner: `find_keyframes` (ffprobe) and `trim` (ffmpeg, verify, commit).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from clipdump.core.encoder import (
    EncodeError,
    EncodeOptions,
    cfr_rate,
    container_args,
    discard_partial,
    hevc_args,
    partial_path,
    run_ffmpeg,
)
from clipdump.core.job import (
    JobError,
    JobFailed,
    JobHooks,
    prepare_output,
    seconds_arg,
    verify_new_file,
)
from clipdump.core.outputs import OutputExistsError, commit_new, tag_args
from clipdump.core.probe import MediaInfo, ProbeError, probe
from clipdump.core.units import format_time
from clipdump.core.verify import VerifyReport

# How far back from the start to look for a keyframe first. Recorders put one every 1-2 s;
# if none turns up (very long GOP), the search widens to the start of the file.
_KEYFRAME_WINDOW = 60.0


@dataclass(frozen=True, slots=True)
class TrimResult:
    output: Path
    start: float  # the range actually used (start may be earlier than asked: keyframe)
    end: float
    requested_start: float
    size_bytes: int
    report: VerifyReport

    @property
    def snapped(self) -> bool:
        return abs(self.start - self.requested_start) > 1e-6


# --- Pure helpers ---------------------------------------------------------------------------


def check_range(start: float, end: float, duration: float) -> None:
    """Raise JobError unless 0 <= start < end <= duration."""
    if start < 0:
        raise JobError("--start must not be negative")
    if end <= start:
        raise JobError(f"--end ({format_time(end)}) must be after --start ({format_time(start)})")
    if end > duration + 1e-3:
        raise JobError(
            f"--end ({format_time(end)}) is past the end of the clip ({format_time(duration)})"
        )


def parse_keyframes(data: dict[str, Any], file_start: float = 0.0) -> list[float]:
    """Keyframe times, in seconds from the file's start, from ffprobe's packet JSON.

    ffprobe reports absolute timestamps; `-ss` counts from the file's start, so subtract it.
    """
    times: set[float] = set()
    for packet in data.get("packets") or []:
        if "K" not in str(packet.get("flags", "")):
            continue
        try:
            pts = float(packet["pts_time"])
        except (KeyError, TypeError, ValueError):
            continue  # "N/A" or missing
        times.add(round(pts - file_start, 6))
    return sorted(times)


def snap_to_keyframe(keyframes: list[float], start: float) -> float | None:
    """The latest keyframe at or before `start` (allowing for rounding), or None."""
    candidates = [k for k in keyframes if k <= start + 1e-6]
    return max(candidates) if candidates else None


def build_trim_command(
    source: Path,
    final: Path,
    start: float,
    end: float,
    *,
    precise: EncodeOptions | None = None,
    cfr: Fraction | None = None,
    ffmpeg: str = "ffmpeg",
) -> list[str]:
    """The ffmpeg command that writes `start`..`end` of `source` to `partial_path(final)`.

    Copy mode seeks to `start`, which must be a keyframe: input seeking with stream copy
    starts at the keyframe at or before the seek point, so a tiny nudge forward keeps
    rounding from landing on the previous one. Chapters are dropped: their times would
    point into the uncut clip.
    """
    if precise is None:
        seek = start + 0.001 if start > 0 else 0.0
        codec = ["-c", "copy", "-avoid_negative_ts", "make_zero"]
        command = "trim"
    else:
        seek = start
        codec = [*hevc_args(precise, final, cfr=cfr), "-c:a", "copy"]
        command = "trim --precise"
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-y",
        "-ss", seconds_arg(seek), "-i", str(source), "-t", seconds_arg(end - start),
        "-map", "0:v:0", "-map", "0:a?",
        "-map_metadata", "0", "-map_chapters", "-1", *tag_args(command),
        *codec,
        *container_args(final),
        "-progress", "pipe:1",
        str(partial_path(final)),
    ]  # fmt: skip


# --- Runners --------------------------------------------------------------------------------


def _ffprobe_packets(path: Path, interval: str, ffprobe: str) -> dict[str, Any]:
    exe = shutil.which(ffprobe)
    if exe is None:
        raise JobError("ffprobe was not found on PATH")
    cmd = [
        exe, "-v", "error", "-select_streams", "v:0", "-read_intervals", interval,
        "-show_entries", "packet=pts_time,flags", "-of", "json", "-i", str(path),
    ]  # fmt: skip
    result = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )
    if result.returncode != 0:
        raise JobError(f"{path}: could not read keyframes: {result.stderr.strip()[:200]}")
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise JobError(f"{path}: ffprobe returned invalid JSON") from None
    return data if isinstance(data, dict) else {}


def find_keyframe(info: MediaInfo, start: float, *, ffprobe: str = "ffprobe") -> float:
    """The keyframe a lossless cut starting at `start` must begin on. Raises JobError."""
    if start <= 0:
        return 0.0
    absolute = info.start_time + start
    windows = [f"{max(absolute - _KEYFRAME_WINDOW, 0):.6f}%{absolute + 0.001:.6f}"]
    if start > _KEYFRAME_WINDOW:
        windows.append(f"%{absolute + 0.001:.6f}")  # whole file up to the start
    for interval in windows:
        keyframes = parse_keyframes(_ffprobe_packets(info.path, interval, ffprobe), info.start_time)
        snapped = snap_to_keyframe(keyframes, start)
        if snapped is not None:
            return max(snapped, 0.0)
    raise JobError(f"{info.path}: no keyframe found before {format_time(start)}; try --precise")


def trim(
    source: Path | str,
    final: Path | str,
    start: float,
    end: float,
    *,
    precise: EncodeOptions | None = None,
    hooks: JobHooks | None = None,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> TrimResult:
    """Write `start`..`end` of `source` to `final` (a new file), verify it, and commit it.

    Raises JobError for bad arguments or a failed output (nothing is kept). On any failure,
    including Ctrl+C, the partial file is removed. The source is only read.
    """
    source, final = Path(source), Path(final)
    hooks = hooks or JobHooks()
    try:
        info = probe(source, ffprobe=ffprobe)
    except ProbeError as exc:
        raise JobError(str(exc)) from None
    check_range(start, end, info.duration)
    partial = prepare_output(final, [source])

    exe = shutil.which(ffmpeg)
    if exe is None:
        raise JobError("ffmpeg was not found on PATH")
    actual_start = start if precise is not None else find_keyframe(info, start, ffprobe=ffprobe)
    cfr = cfr_rate(info, precise.encoder) if precise is not None else None
    cmd = build_trim_command(source, final, actual_start, end, precise=precise, cfr=cfr, ffmpeg=exe)
    final.parent.mkdir(parents=True, exist_ok=True)
    length = end - actual_start

    try:
        hooks.stage("re-encoding" if precise is not None else "copying", length)
        try:
            run_ffmpeg(cmd, hooks.on_progress)
        except EncodeError as exc:
            raise JobFailed(str(exc)) from None
        hooks.stage("verifying")
        report = verify_new_file(
            partial,
            expected_duration=length,
            expected_audio=len(info.audio_streams),
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
        )
        if not report.passed:
            hint = (
                "" if precise is not None else " (a lossless cut may not work here; try --precise)"
            )
            raise JobFailed(f"verification failed: {report.summary()}{hint}")
        size = partial.stat().st_size
        try:
            commit_new(partial, final)
        except OutputExistsError as exc:
            raise JobFailed(str(exc)) from None
    except BaseException:
        discard_partial(partial)
        raise
    return TrimResult(final, actual_start, end, start, size, report)
