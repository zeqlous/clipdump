"""Tests for clipdump.core.units: the times and sizes users type."""

from __future__ import annotations

import pytest

from clipdump.core.units import format_time, parse_size, parse_time


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("0", 0.0),
        ("75", 75.0),
        ("75.5", 75.5),
        ("1:15", 75.0),
        ("01:15.250", 75.25),
        ("1:01:15", 3675.0),
        ("90:00", 5400.0),  # minutes are not capped in the mm:ss form
        (" 2:03 ", 123.0),
    ],
)
def test_parse_time(text: str, seconds: float) -> None:
    assert parse_time(text) == pytest.approx(seconds)


@pytest.mark.parametrize(
    "text", ["", "abc", "-5", "1:75", "1:60:00", "1:2:3:4", "1:-5", "inf", "nan", ":30", "1:"]
)
def test_parse_time_rejects(text: str) -> None:
    with pytest.raises(ValueError, match="invalid time"):
        parse_time(text)


@pytest.mark.parametrize(
    ("seconds", "text"), [(0, "0:00.000"), (75.25, "1:15.250"), (3675.5, "1:01:15.500")]
)
def test_format_time_round_trips(seconds: float, text: str) -> None:
    assert format_time(seconds) == text
    assert parse_time(text) == pytest.approx(seconds)


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("10MB", 10_000_000),
        ("10 mb", 10_000_000),
        ("9.5MiB", int(9.5 * 1_048_576)),
        ("500KB", 500_000),
        ("1KiB", 1024),
        ("2GB", 2_000_000_000),
        ("1GiB", 1_073_741_824),
        ("123B", 123),
    ],
)
def test_parse_size(text: str, size: int) -> None:
    assert parse_size(text) == size


@pytest.mark.parametrize("text", ["10", "", "MB", "10 TB", "-1MB", "0MB", "ten MB", "10Mbit"])
def test_parse_size_rejects(text: str) -> None:
    with pytest.raises(ValueError, match="invalid size"):
        parse_size(text)
