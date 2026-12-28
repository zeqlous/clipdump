"""Plumbing shared by the single-output commands (trim, export, compile).

Each of them writes one new file with the same safety pattern as compress: check the output
path up front, write `<name>.partial`, verify it, then rename it into place without ever
overwriting anything. Inputs are only read.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from clipdump.core.cancel import CancelToken
from clipdump.core.encoder import (
    EncodeError,
    Progress,
    container_args,
    discard_partial,
    partial_path,
)
from clipdump.core.probe import ProbeError, probe
from clipdump.core.units import format_time
from clipdump.core.verify import (
    Check,
    VerifyReport,
    check_audio,
    check_duration,
    decode_video,
    explain_decode,
)


class JobError(Exception):
    """The command cannot run: bad paths or arguments. Nothing was written."""


class JobFailed(JobError):
    """The command ran but its output failed (ffmpeg error, verification). Nothing is kept."""


@dataclass(slots=True)
class JobHooks:
    """Optional callbacks so a UI can show progress, and an optional cancel token so it can
    stop the job (see `cancel.py`). All default to doing nothing."""

    # A new stage begins: (label, seconds of media it will process; 0 if not measurable).
    on_stage: Callable[[str, float], None] | None = None
    on_progress: Callable[[Progress], None] | None = None  # ffmpeg progress snapshots
    cancel: CancelToken | None = None

    def stage(self, label: str, seconds: float = 0.0) -> None:
        """Announce a stage. Also a checkpoint: raises Cancelled if the job was cancelled."""
        if self.cancel is not None:
            self.cancel.raise_if_cancelled()
        if self.on_stage is not None:
            self.on_stage(label, seconds)


def prepare_output(final: Path, inputs: Iterable[Path]) -> Path:
    """Check that `final` can be written and return its partial path. Writes nothing, but clears
    away a partial that a crash left behind.

    Refuses an unsupported extension, an existing file (never overwritten), and any path
    that is one of the inputs or their partial.
    """
    try:
        container_args(final)
    except EncodeError as exc:
        raise JobError(f"{exc}; use .mp4, .mkv, .mov or .m4v") from None
    if final.exists():
        raise JobError(f"{final} already exists; choose another output name (nothing changed)")
    partial = partial_path(final)
    resolved = {final.resolve(), partial.resolve()}
    for source in inputs:
        if source.resolve() in resolved:
            raise JobError(f"{final}: the output must not be one of the inputs")
    # Our own debris from a crash; it is never one of the inputs (checked above).
    if partial.exists() and not discard_partial(partial):
        raise JobError(
            f"{partial} is left over from an earlier run and could not be removed. It may still be "
            "in use: close what is using it, or choose another output name (nothing changed)"
        )
    return partial


VIDEO_START_TOLERANCE = 0.5  # seconds; B-frames alone make it up to about 0.2


def verify_new_file(
    output: Path,
    *,
    expected_duration: float,
    expected_audio: int,
    duration_tolerance: float = 0.5,
    check_video_start: bool = False,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    cancel: CancelToken | None = None,
) -> VerifyReport:
    """The checks every new file must pass: readable, duration within tolerance, the expected
    number of audio tracks, and a full decode without errors. Cheapest first.

    `check_video_start` also refuses a file whose picture begins later than its sound: a copy
    that missed its first keyframe has the right length, but no picture until the next one.
    """
    checks: list[Check] = []
    try:
        info = probe(output, ffprobe=ffprobe)
    except ProbeError as exc:
        return VerifyReport((Check("probe", False, str(exc)),))
    checks.append(Check("probe", True, "output is readable"))
    checks.append(check_duration(expected_duration, info.duration, duration_tolerance))
    checks.append(check_audio(expected_audio, len(info.audio_streams)))
    if check_video_start:
        late = (info.video.start_time or 0.0) - info.start_time
        detail = f"the picture starts {late:.2f}s into the file"
        checks.append(Check("video start", late <= VIDEO_START_TOLERANCE, detail))
    if not all(c.passed for c in checks):
        return VerifyReport(tuple(checks))
    decoded = decode_video(output, ffmpeg=ffmpeg, cancel=cancel)
    if decoded.ok:
        checks.append(Check("decode", True, f"decoded {decoded.frames} frames without errors"))
    else:
        checks.append(Check("decode", False, explain_decode(decoded.messages)))
    return VerifyReport(tuple(checks))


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


def seconds_arg(value: float) -> str:
    """A time for ffmpeg's -ss/-t, to the microsecond (ffmpeg's own resolution)."""
    return f"{value:.6f}"
