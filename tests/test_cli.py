"""Tests for clipdump.cli, driven through Typer's CliRunner (CPU encoder only)."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Protocol

import pytest
from typer.testing import CliRunner

from clipdump import __version__
from clipdump.cli import app, format_bitrate, format_duration, format_saving, format_size
from clipdump.core.hwdetect import detect_encoders
from clipdump.core.presets import Encoder
from clipdump.core.probe import probe

runner = CliRunner()
FAST = ["--preset", "archive", "--encoder", "cpu", "--ssim-threshold", "0.9"]

# Typer forces colored output when GITHUB_ACTIONS is set, which splits option names like
# "--out" into separately styled pieces. Strip the codes before looking for text.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class InvokeResult(Protocol):
    """The part of the CliRunner result these tests use (avoids importing click directly)."""

    @property
    def exit_code(self) -> int: ...

    @property
    def output(self) -> str: ...


def plain(result: InvokeResult) -> str:
    """The command's output with any ANSI escape codes removed."""
    return _ANSI.sub("", result.output)


def invoke(*args: object) -> InvokeResult:
    # Wide terminal so Rich tables never wrap the text the tests look for.
    return runner.invoke(app, [str(a) for a in args], env={"COLUMNS": "200"})


def tree_with(tmp_path: Path, clip: Path, name: str = "clip.mp4") -> Path:
    """tmp/src/Game/<name>, a copy of `clip` with its mtime preserved."""
    src = tmp_path / "src"
    target = src / "Game" / name
    target.parent.mkdir(parents=True)
    shutil.copy2(clip, target)
    return src


# --- Formatting helpers -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0 B"),
        (512, "512 B"),
        (1536, "1.5 KB"),
        (5 * 1024**2, "5.0 MB"),
        (3 * 1024**3, "3.0 GB"),
        (2 * 1024**4, "2.0 TB"),
    ],
)
def test_format_size(size: int, expected: str) -> None:
    assert format_size(size) == expected


@pytest.mark.parametrize(
    ("bps", "expected"),
    [(28_400_000, "28.4 Mbps"), (160_000, "160 kbps"), (0, "0 kbps")],
)
def test_format_bitrate(bps: int, expected: str) -> None:
    assert format_bitrate(bps) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(None, "--:--"), (0, "0:00"), (75, "1:15"), (3725, "1:02:05"), (59.6, "1:00")],
)
def test_format_duration(seconds: float | None, expected: str) -> None:
    assert format_duration(seconds) == expected


def test_format_saving() -> None:
    assert format_saving(0, 100) == "-"
    assert format_saving(-5, 100) == "-"
    assert format_saving(50 * 1024, 100 * 1024) == "50.0 KB (50%)"


# --- Basics -------------------------------------------------------------------------------


def test_help_lists_both_commands() -> None:
    result = invoke("--help")
    assert result.exit_code == 0
    assert "scan" in plain(result)
    assert "compress" in plain(result)


def test_compress_help_lists_the_options() -> None:
    result = invoke("compress", "--help")
    assert result.exit_code == 0
    text = plain(result)
    for option in ("--out", "--preset", "--encoder", "--keep-audio-tracks", "--dry-run"):
        assert option in text


def test_version() -> None:
    result = invoke("--version")
    assert result.exit_code == 0
    assert f"clipdump {__version__}" in plain(result)


# --- scan ---------------------------------------------------------------------------------


def test_scan_lists_files_with_codecs_and_savings(library: Path) -> None:
    result = invoke("scan", library)
    assert result.exit_code == 0, result.output
    for expected in (
        "Game One",
        "clip a.mp4",
        "clip b.mp4",
        "Ünïcode Game",
        "клип 剪辑.mp4",
        "h264",
        "hevc",
        "already hevc",
        "Estimated saving",
    ):
        assert expected in result.output


def test_scan_summary_hides_individual_files(library: Path) -> None:
    result = invoke("scan", library, "--summary")
    assert result.exit_code == 0, result.output
    assert "Game One" in result.output
    assert "To compress" in result.output
    assert "clip a.mp4" not in result.output


def test_scan_reports_unreadable_files(tmp_path: Path) -> None:
    bad = tmp_path / "G" / "bad.mp4"
    bad.parent.mkdir()
    bad.write_bytes(b"not a video" * 50)
    result = invoke("scan", tmp_path)
    assert result.exit_code == 0, result.output
    assert "bad.mp4" in result.output
    assert "1 unreadable" in result.output


def test_scan_rejects_unknown_preset(library: Path) -> None:
    result = invoke("scan", library, "--preset", "ultra")
    assert result.exit_code == 2
    assert "unknown preset" in result.output


def test_scan_rejects_missing_path(tmp_path: Path) -> None:
    assert invoke("scan", tmp_path / "nope").exit_code == 2


# --- compress -----------------------------------------------------------------------------


def test_dry_run_writes_nothing(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = invoke("compress", library, "--out", out, "--dry-run", *FAST)
    assert result.exit_code == 0, result.output
    assert "nothing was written" in result.output
    assert "would compress" in result.output
    assert "Estimated space saved" in result.output
    assert not out.exists()


def test_compress_end_to_end(tmp_path: Path, clip_single_audio: Path, fixture_mtime: float) -> None:
    src = tree_with(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    result = invoke("compress", src, "--out", out, *FAST)

    assert result.exit_code == 0, result.output
    final = out / "Game" / "clip.mp4"
    assert final.is_file()
    assert probe(final).video.codec_name == "hevc"
    assert final.stat().st_mtime == pytest.approx(fixture_mtime, abs=1.0)
    assert "space saved" in result.output.lower()
    assert not list(out.rglob("*.partial"))


def test_failed_file_gives_exit_code_1_and_the_batch_continues(
    tmp_path: Path, clip_single_audio: Path
) -> None:
    src = tree_with(tmp_path, clip_single_audio, name="b good.mp4")
    (src / "Game" / "a bad.mp4").write_bytes(b"not a video" * 50)
    out = tmp_path / "out"

    result = invoke("compress", src, "--out", out, *FAST)

    assert result.exit_code == 1
    assert "Failures" in result.output
    assert "a bad.mp4" in result.output
    assert (out / "Game" / "b good.mp4").is_file()


def test_output_directory_must_differ_from_source(tmp_path: Path, clip_single_audio: Path) -> None:
    src = tree_with(tmp_path, clip_single_audio)
    result = invoke("compress", src, "--out", src, *FAST)
    assert result.exit_code == 2
    assert "different" in result.output


def test_unavailable_encoder_is_an_error_not_a_silent_fallback(
    library: Path, tmp_path: Path
) -> None:
    if Encoder.NVENC in detect_encoders().working:
        pytest.skip("NVENC works on this machine")
    out = tmp_path / "out"
    result = invoke("compress", library, "--out", out, "--encoder", "nvenc")
    assert result.exit_code == 2
    assert "not available" in result.output
    assert not out.exists()


def test_invalid_encoder_name_is_rejected(library: Path, tmp_path: Path) -> None:
    result = invoke("compress", library, "--out", tmp_path / "out", "--encoder", "vulkan")
    assert result.exit_code == 2


def test_keep_first_audio_track(tmp_path: Path, clip_two_audio: Path) -> None:
    src = tree_with(tmp_path, clip_two_audio)
    out = tmp_path / "out"
    result = invoke("compress", src, "--out", out, "--keep-audio-tracks", "first", *FAST)
    assert result.exit_code == 0, result.output
    info = probe(out / "Game" / "clip.mp4")
    assert [a.language for a in info.audio_streams] == ["eng"]
