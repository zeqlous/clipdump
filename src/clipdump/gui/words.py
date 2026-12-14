"""How states and numbers are put into words, the same on every page."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from clipdump.core.batch import FileResult, Status
from clipdump.core.overview import FileState
from clipdump.core.presets import Encoder
from clipdump.core.units import format_size

# state: (words, color token)
STATES: dict[FileState, tuple[str, str]] = {
    FileState.TO_DO: ("Not compressed yet", "text2"),
    FileState.COMPRESSED: ("Compressed", "good"),
    FileState.REPLACED: ("Compressed, original replaced", "good"),
    FileState.SKIPPED: ("Already small enough", "text2"),
    FileState.EXCLUDED: ("Excluded", "text2"),
    FileState.LARGER: ("Not smaller, kept as is", "warn"),
    FileState.FAILED: ("Failed", "error"),
    FileState.CONFLICT: ("Blocked by another file", "error"),
    FileState.UNREADABLE: ("Could not be read", "error"),
}

RESULTS: dict[Status, tuple[str, str]] = {
    Status.COMPRESSED: ("Compressed", "good"),
    Status.PLANNED: ("Would be compressed", "text"),
    Status.RESUMED: ("Compressed before", "text2"),
    Status.SKIPPED: ("Already small enough", "text2"),
    Status.LARGER: ("Not smaller, kept as is", "warn"),
    Status.LARGER_KNOWN: ("Not smaller last time", "text2"),
    Status.CONFLICT: ("Blocked by another file", "error"),
    Status.FAILED: ("Failed", "error"),
}

# The checks of `core.verify`, by name.
FAILED_CHECKS = {
    "duration": "wrong length",
    "audio_tracks": "missing sound",
    "frames": "missing or extra frames",
    "ssim": "not similar enough",
    "decode": "damaged copy",
    "probe": "unreadable copy",
    "verify": "could not be checked",
}

ENCODERS = {
    Encoder.NVENC: "NVIDIA graphics",
    Encoder.AMF: "AMD graphics",
    Encoder.QSV: "Intel graphics",
    Encoder.CPU: "processor",
}

CODECS = {"h264": "H.264", "hevc": "HEVC", "av1": "AV1", "vp9": "VP9", "mpeg4": "MPEG-4"}


def plural(count: int, word: str) -> str:
    """`3 games`, `1 clip`, `2 copies`."""
    many = word[:-1] + "ies" if word.endswith("py") else word + "s"
    return f"{count:,} {word if count == 1 else many}"


def listing(names: Sequence[str]) -> str:
    """`a`, `a and b`, `a, b and c`."""
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def picture(width: int, height: int, fps: float) -> str:
    """`1920 x 1080, 60 fps`, with a real multiplication sign."""
    return f"{width} \u00d7 {height}, {fps:.4g} fps"


def outcome(result: FileResult) -> tuple[str, str]:
    """A result in a few words that always fit in a table, and its color. The full reason
    (`result.detail`) is shown when the row is opened."""
    words, tone = RESULTS[result.status]
    if result.status is Status.SKIPPED and result.video.excluded:
        words = STATES[FileState.EXCLUDED][0]
    elif result.status is Status.FAILED:
        check = result.detail.removeprefix("verification failed: ").split(":")[0]
        words = f"Failed: {FAILED_CHECKS[check]}" if check in FAILED_CHECKS else "Failed, see why"
    return words, tone


def size(count: int) -> str:
    """A size, with a plain 0 for nothing."""
    return format_size(count) if count else "0"


def codec(name: str | None) -> str:
    return CODECS.get(name, name.upper()) if name else "unknown"


def moment(when: datetime, now: datetime | None = None) -> str:
    """`today at 20:41`, `yesterday at 9:05`, `3 Nov 2026 at 12:30`."""
    when = when.astimezone()
    days = ((now or datetime.now()).date() - when.date()).days
    day = {0: "today", 1: "yesterday"}.get(days, f"{when.day} {when:%b %Y}")
    return f"{day} at {when:%H:%M}"


def is_problem(result: FileResult) -> bool:
    return result.status in (Status.FAILED, Status.CONFLICT)


def span(seconds: float) -> str:
    """`4 h 05 min`, `12 min`, `less than a minute`."""
    minutes = round(seconds / 60)
    if minutes < 1:
        return "less than 1 min" if seconds > 0 else "0 min"
    hours, rest = divmod(minutes, 60)
    return f"{hours:,} h {rest:02d} min" if hours else f"{rest} min"
