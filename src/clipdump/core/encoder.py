"""Build and run ffmpeg encodes: stream progress, never leave debris behind.

`build_command` and `ProgressParser` are pure and unit-tested without ffmpeg. `encode` is
the subprocess layer. It writes to `<name>.partial` and returns; the caller verifies the
result and then calls `commit_output` to rename it into place.
"""

from __future__ import annotations

import collections
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import IO, Literal

from clipdump.core.cancel import CancelToken, stop_on_cancel, stop_process
from clipdump.core.outputs import commit_new, tag_args
from clipdump.core.presets import Encoder, Preset, video_args
from clipdump.core.probe import MediaInfo
from clipdump.core.proc import start_process

AudioMode = Literal["all", "first"]

PARTIAL_SUFFIX = ".partial"

# On Windows, Ctrl+C is delivered to every process attached to the console. Starting ffmpeg
# in its own process group means only Python sees it, so Python alone decides how to shut
# ffmpeg down and clean up. (The attribute only exists on Windows, hence getattr.)
_NEW_PROCESS_GROUP: int = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

_STDERR_LINES_KEPT = 20

# `-f` is required because ".partial" tells ffmpeg nothing about the container.
# `use_metadata_tags` lets MP4/MOV keep custom tags such as clipdump's own (`outputs.py`);
# without it the muxer silently drops them.
_MP4_FLAGS = ["-movflags", "+faststart+use_metadata_tags"]
_CONTAINER_ARGS: dict[str, list[str]] = {
    ".mp4": ["-f", "mp4", *_MP4_FLAGS],
    ".m4v": ["-f", "mp4", *_MP4_FLAGS],
    ".mov": ["-f", "mov", *_MP4_FLAGS],
    ".mkv": ["-f", "matroska"],
}


class EncodeError(Exception):
    """An encode could not be started or did not finish successfully."""


@dataclass(frozen=True, slots=True)
class EncodeOptions:
    preset: Preset
    encoder: Encoder
    audio: AudioMode = "all"


@dataclass(frozen=True, slots=True)
class EncodeResult:
    partial: Path  # the finished-but-unverified file
    size_bytes: int
    elapsed: float  # wall-clock seconds


@dataclass(frozen=True, slots=True)
class Progress:
    """One snapshot from ffmpeg's `-progress` stream."""

    frame: int
    out_time: float  # seconds of output written so far
    fps: float | None
    speed: float | None  # multiple of realtime, e.g. 3.0 means 3x
    total_size: int | None
    done: bool

    def fraction(self, duration: float) -> float:
        """Completion between 0 and 1, given the source duration in seconds."""
        if self.done:
            return 1.0
        if duration <= 0:
            return 0.0
        return min(max(self.out_time / duration, 0.0), 1.0)

    def eta(self, duration: float) -> float | None:
        """Seconds remaining, or None while ffmpeg has not reported a usable speed."""
        if self.done:
            return 0.0
        if self.speed is None or self.speed <= 0 or duration <= 0:
            return None
        return max(duration - self.out_time, 0.0) / self.speed


ProgressCallback = Callable[[Progress], None]


def _to_int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _to_float(value: str | None) -> float | None:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _out_time_seconds(fields: dict[str, str]) -> float:
    microseconds = _to_int(fields.get("out_time_us"))
    if microseconds is not None:
        return max(microseconds, 0) / 1_000_000
    clock = fields.get("out_time", "")  # "HH:MM:SS.ffffff"; "N/A" or negative early on
    parts = clock.split(":")
    if clock.startswith("-") or len(parts) != 3:
        return 0.0
    try:
        hours, minutes, seconds = (float(p) for p in parts)
    except ValueError:
        return 0.0
    return hours * 3600 + minutes * 60 + seconds


class ProgressParser:
    """Turns ffmpeg's `key=value` lines into `Progress` snapshots.

    ffmpeg writes a block of lines ending in `progress=continue` (or `progress=end` for the
    last one). Feed lines one at a time; a `Progress` comes back when a block completes.
    """

    def __init__(self) -> None:
        self._fields: dict[str, str] = {}

    def feed(self, line: str) -> Progress | None:
        key, sep, value = line.strip().partition("=")
        if not sep:
            return None
        if key != "progress":
            self._fields[key] = value
            return None
        fields, self._fields = self._fields, {}
        speed_text = fields.get("speed", "").strip().removesuffix("x")
        return Progress(
            frame=_to_int(fields.get("frame")) or 0,
            out_time=_out_time_seconds(fields),
            fps=_to_float(fields.get("fps")),
            speed=_to_float(speed_text),
            total_size=_to_int(fields.get("total_size")),
            done=value.strip() == "end",
        )


def partial_path(final: Path) -> Path:
    """`clip.mp4` -> `clip.mp4.partial`. Keeping the full name makes the pairing obvious."""
    return final.with_name(final.name + PARTIAL_SUFFIX)


def _without_option(args: list[str], flag: str) -> list[str]:
    """Remove `flag` and the value after it."""
    kept: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
        elif arg == flag:
            skip_next = True
        else:
            kept.append(arg)
    return kept


# A source counts as variable frame rate when its average rate is this far below its nominal
# rate. Clean recordings measure within 0.01% (rounding in the container), so 0.1% is safe.
_VFR_TOLERANCE = Fraction(1, 1000)
# Nominal rates outside this range are container placeholders, not real recording rates.
_SANE_FPS = (Fraction(1), Fraction(240))


def cfr_rate(info: MediaInfo, encoder: Encoder) -> Fraction | None:
    """The constant frame rate to convert this source to before encoding, or None to keep
    its timing as is.

    Only hevc_qsv needs this. With B-frames on a VFR source (a recorder that dropped frames),
    it mis-stamps frames next to a gap of 3+ frames: two neighbours come out of the decoder
    in the wrong order, which verification rightly fails. Filling the gaps with repeats of
    the previous frame (what a player shows anyway) avoids it at about the same file size.

    The nominal rate must be believable, and the average must be at least half of it: a
    clip that is "60 fps" but averages 20 is not a 60 fps clip with a few drops, and
    converting it would multiply its frames. Such a clip is left alone (and verification
    still catches a bad encode).
    """
    if encoder is not Encoder.QSV:
        return None
    nominal, average = info.video.r_frame_rate, info.video.avg_frame_rate
    if nominal is None or average is None:
        return None
    if not _SANE_FPS[0] <= nominal <= _SANE_FPS[1]:
        return None
    if average >= nominal * (1 - _VFR_TOLERANCE):  # constant rate already
        return None
    if average < nominal / 2:
        return None
    return nominal


def container_args(final: Path) -> list[str]:
    """`-f` and muxer flags for the output's extension. Raises EncodeError if unsupported."""
    suffix = final.suffix.lower()
    try:
        return list(_CONTAINER_ARGS[suffix])
    except KeyError:
        raise EncodeError(f"unsupported output container {suffix!r} for {final}") from None


def hevc_args(options: EncodeOptions, final: Path, *, cfr: Fraction | None = None) -> list[str]:
    """The preset's video arguments, adjusted for the container and an optional `cfr` rate."""
    video = video_args(options.preset, options.encoder)
    if final.suffix.lower() == ".mkv":
        # Matroska identifies codecs by ID, not fourcc, so the hvc1 tag has no meaning there.
        video = _without_option(video, "-tag:v")
    if cfr is not None:
        video += ["-fps_mode", "cfr", "-r", f"{cfr.numerator}/{cfr.denominator}"]
    return video


def copied_video_tag(codec: str, final: Path) -> list[str]:
    """The tag for a video stream that is copied, not encoded: `hvc1` for HEVC in MP4/MOV.

    ffmpeg keeps an MP4's own tag, but writes `hev1` for HEVC from any other container, and some
    players (Apple's among them) do not open that. The picture data stays the same.
    """
    return ["-tag:v", "hvc1"] if codec == "hevc" and final.suffix.lower() != ".mkv" else []


def build_command(
    source: Path,
    final: Path,
    options: EncodeOptions,
    *,
    ffmpeg: str = "ffmpeg",
    cfr: Fraction | None = None,
) -> list[str]:
    """The full ffmpeg command that encodes `source` into `partial_path(final)`.

    Streams are mapped explicitly: the first video stream plus all (or the first) audio
    tracks, in their original order. Audio is copied, never re-encoded. With `cfr` (see
    `cfr_rate`), the video is converted to that constant frame rate. The output is tagged as
    a clipdump output.
    """
    container = container_args(final)
    video = hevc_args(options, final, cfr=cfr)
    audio_map = "0:a:0?" if options.audio == "first" else "0:a?"  # "?" = fine if none exist
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-y",
        "-i", str(source),
        "-map", "0:v:0", "-map", audio_map,
        "-map_metadata", "0", "-map_chapters", "0", *tag_args("compress"),
        *video,
        "-c:a", "copy",
        *container,
        "-progress", "pipe:1",
        str(partial_path(final)),
    ]  # fmt: skip


def discard_partial(path: Path, *, retries: int = 5) -> bool:
    """Delete a partial file. Returns False if it could not be removed.

    Windows can hold a file lock for a moment after a process is killed, so retry briefly.
    Never raises: this runs during cleanup, where raising would hide the original error.
    """
    for _ in range(retries):
        try:
            path.unlink(missing_ok=True)
        except PermissionError:
            time.sleep(0.2)
        except OSError:
            return False
        else:
            return True
    return False


def commit_output(partial: Path, final: Path, source: Path) -> None:
    """Give `partial` the source's timestamps, then rename it to `final`.

    The mtime is set *before* the rename so `final` never exists with the wrong date.
    Call this only after verification has passed. Never overwrites: raises OutputExistsError
    if anything is at `final` by now, even if it appeared a moment ago (see `move_new`).
    """
    stat = source.stat()
    os.utime(partial, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    commit_new(partial, final)


def _drain(stream: IO[str] | None, sink: collections.deque[str]) -> None:
    """Read stderr on a helper thread so a full pipe can never stall ffmpeg."""
    if stream is None:
        return
    for line in stream:
        text = line.rstrip()
        if text:
            sink.append(text)


def run_ffmpeg(
    cmd: list[str],
    on_progress: ProgressCallback | None = None,
    *,
    cwd: Path | None = None,
    cancel: CancelToken | None = None,
) -> None:
    """Run an ffmpeg command that has `-progress pipe:1`, reporting progress as it goes.

    Raises EncodeError if ffmpeg fails. On any exception, including Ctrl+C, ffmpeg is stopped
    before the exception propagates; cleaning up its output is the caller's job. Cancelling
    `cancel` stops ffmpeg and raises `Cancelled` (see `cancel.py`).
    """
    stderr_tail: collections.deque[str] = collections.deque(maxlen=_STDERR_LINES_KEPT)
    parser = ProgressParser()
    with start_process(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_NEW_PROCESS_GROUP,
        cwd=cwd,
    ) as proc:
        drain = threading.Thread(target=_drain, args=(proc.stderr, stderr_tail), daemon=True)
        drain.start()
        try:
            with stop_on_cancel(proc, cancel):
                stdout = proc.stdout
                assert stdout is not None
                for line in stdout:
                    progress = parser.feed(line)
                    if progress is not None and on_progress is not None:
                        on_progress(progress)
                returncode = proc.wait()
        except BaseException:  # includes Ctrl+C and Cancelled; always stop ffmpeg, then re-raise
            stop_process(proc)
            raise
        finally:
            drain.join(timeout=5)

    if returncode != 0:
        detail = " | ".join(stderr_tail) or "no error output"
        raise EncodeError(f"ffmpeg exited with code {returncode}: {detail}")


def encode(
    source: Path | str,
    final: Path | str,
    options: EncodeOptions,
    *,
    on_progress: ProgressCallback | None = None,
    ffmpeg: str = "ffmpeg",
    cfr: Fraction | None = None,
    cancel: CancelToken | None = None,
) -> EncodeResult:
    """Encode `source` to `<final>.partial` and return. The caller verifies, then commits.

    `cfr` is the constant frame rate to convert to (from `cfr_rate`); verification must be
    told the same rate, since the output then has more frames than the source.

    On any failure, including Ctrl+C or a cancelled `cancel` token, ffmpeg is stopped and the
    partial file is deleted before the exception propagates. The source is only ever opened
    for reading.
    """
    source, final = Path(source), Path(final)
    exe = shutil.which(ffmpeg)
    if exe is None:
        raise EncodeError("ffmpeg was not found on PATH")
    if not source.is_file():
        raise EncodeError(f"{source}: file not found")

    partial = partial_path(final)
    if source.resolve() in (final.resolve(), partial.resolve()):
        raise EncodeError(f"{source}: refusing to write over the source file")

    cmd = build_command(source, final, options, ffmpeg=exe, cfr=cfr)
    final.parent.mkdir(parents=True, exist_ok=True)
    if not discard_partial(partial):  # debris from an earlier crash
        # Most likely an ffmpeg that outlived a killed clipdump and is still writing. A second
        # one on the same file would mix their output.
        raise EncodeError(
            f"{partial} is left from an earlier run and cannot be deleted; another program "
            "(perhaps ffmpeg from that run) still has it open"
        )

    started = time.monotonic()
    try:
        run_ffmpeg(cmd, on_progress, cancel=cancel)
        size = partial.stat().st_size
    except BaseException:
        discard_partial(partial)
        raise
    return EncodeResult(partial=partial, size_bytes=size, elapsed=time.monotonic() - started)
