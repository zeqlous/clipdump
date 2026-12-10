"""Parse the times and sizes users type (`1:23.5`, `75`, `10MB`, `9.5 MiB`), and format sizes,
bitrates and durations for display. Pure functions."""

from __future__ import annotations

import re

_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-z]+)\s*$", re.IGNORECASE)
_SIZE_UNITS: dict[str, int] = {
    "b": 1,
    "kb": 1_000,
    "mb": 1_000_000,
    "gb": 1_000_000_000,
    "kib": 1_024,
    "mib": 1_048_576,
    "gib": 1_073_741_824,
}


def parse_time(text: str) -> float:
    """Seconds from `75`, `75.5`, `1:15`, `01:15.250` or `1:01:15`. Raises ValueError.

    In the colon form, minutes and seconds must be below 60: `1:75` is almost certainly a
    typo, so it is rejected instead of read as 2:15.
    """
    value = text.strip()
    parts = value.split(":")
    if not value or len(parts) > 3:
        raise ValueError(f"invalid time {text!r}; use seconds or [h:]mm:ss(.ms)")
    try:
        if len(parts) == 1:
            seconds = float(parts[0])
            if seconds < 0 or seconds != seconds or seconds == float("inf"):
                raise ValueError
            return seconds
        *whole, last = parts
        numbers = [int(p) for p in whole]
        if any(not p.isdigit() for p in whole):
            raise ValueError
        sec = float(last)
        if not last[:1].isdigit() or sec >= 60 or (len(numbers) == 2 and numbers[1] >= 60):
            raise ValueError
    except ValueError:
        raise ValueError(f"invalid time {text!r}; use seconds or [h:]mm:ss(.ms)") from None
    if len(numbers) == 2:
        hours, minutes = numbers
    else:
        hours, minutes = 0, numbers[0]
    return hours * 3600 + minutes * 60 + sec


def format_time(seconds: float) -> str:
    """`1:05.250` or `1:01:05.250`: the colon form `parse_time` reads back."""
    millis = round(seconds * 1000)
    hours, rest = divmod(millis, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, ms = divmod(rest, 1000)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}.{ms:03d}"
    return f"{minutes}:{secs:02d}.{ms:03d}"


def parse_size(text: str) -> int:
    """Bytes from `10MB`, `9.5 MiB`, `500kb`. A unit is required. Raises ValueError.

    MB/KB/GB are powers of 1000 (what Discord and most upload limits mean); KiB/MiB/GiB are
    powers of 1024. Case does not matter: every size in clipdump is in bytes, never bits.
    """
    match = _SIZE.match(text)
    unit = match.group(2).lower() if match else ""
    if match is None or unit not in _SIZE_UNITS:
        units = ", ".join(("B", "KB", "MB", "GB", "KiB", "MiB", "GiB"))
        raise ValueError(f"invalid size {text!r}; use a number and a unit ({units}), e.g. 10MB")
    size = int(float(match.group(1)) * _SIZE_UNITS[unit])
    if size <= 0:
        raise ValueError(f"invalid size {text!r}; it must be more than 0 bytes")
    return size


# --- Display (shared by the CLI and the GUI) ---


def format_size(size: float) -> str:
    """Human size using 1024 steps, the way Windows Explorer shows it."""
    value = float(size)
    units = ("B", "KB", "MB", "GB")
    for unit in units:
        if abs(value) < 1024:
            return f"{value:.0f} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def format_bitrate(bits_per_second: float) -> str:
    if bits_per_second >= 1_000_000:
        return f"{bits_per_second / 1_000_000:.1f} Mbps"
    return f"{bits_per_second / 1000:.0f} kbps"


def format_duration(seconds: float | None) -> str:
    """`1:15` or `1:02:05`; `--:--` when unknown."""
    if seconds is None:
        return "--:--"
    total = max(round(seconds), 0)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_saving(saved: int, original: int) -> str:
    """`1.2 GB (61%)`, or `-` when nothing is saved."""
    if saved <= 0 or original <= 0:
        return "-"
    return f"{format_size(saved)} ({saved / original:.0%})"
