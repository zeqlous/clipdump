"""Tests for clipdump.cli, driven through Typer's CliRunner (CPU encoder only)."""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol

import pytest
from typer.testing import CliRunner

from clipdump import __version__
from clipdump.cli import (
    app,
    format_bitrate,
    format_change,
    format_duration,
    format_saving,
    format_size,
)
from clipdump.core import batch
from clipdump.core.encoder import EncodeOptions, EncodeResult, partial_path
from clipdump.core.hwdetect import detect_encoders
from clipdump.core.presets import Encoder
from clipdump.core.probe import probe

Held = Callable[..., AbstractContextManager[None]]  # the `held_elsewhere` fixture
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
    for option in (
        "--out", "--preset", "--encoder", "--keep-audio-tracks", "--dry-run",
        "--vault", "--no-vault", "--retry-larger", "--library-root",
    ):  # fmt: skip
        assert option in text


def test_compress_help_names_each_presets_ssim_threshold() -> None:
    # Undo Rich's box borders and line wrapping before searching.
    text = " ".join(plain(invoke("compress", "--help")).replace("│", " ").split())
    assert "archive 0.94, balanced 0.95, quality 0.96" in text


@pytest.mark.parametrize(
    ("args", "shown"),
    [
        (["--preset", "archive"], "0.94"),
        (["--preset", "quality"], "0.96"),
        ([], "0.95"),  # balanced is the default preset
        (["--preset", "quality", "--ssim-threshold", "0.9"], "0.9"),  # the override wins
    ],
)
def test_compress_uses_the_presets_ssim_threshold_unless_overridden(
    library: Path, tmp_path: Path, args: list[str], shown: str
) -> None:
    result = invoke(
        "compress", library, "--out", tmp_path / "out", "--dry-run", "--encoder", "cpu", *args
    )
    assert result.exit_code == 0, result.output
    assert re.search(rf"Min SSIM: {re.escape(shown)}$", plain(result), re.MULTILINE)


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


# --- compress + vault ---------------------------------------------------------------------


def bloat_encodes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make every encode produce an output bigger than its source; return the call log."""
    calls: list[str] = []

    def bloated(
        source: Path | str,
        final: Path | str,
        options: EncodeOptions,
        *,
        on_progress: object = None,
        ffmpeg: str = "ffmpeg",
        cfr: object = None,
        cancel: object = None,
    ) -> EncodeResult:
        calls.append(Path(source).name)
        partial = partial_path(Path(final))
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(b"x" * (Path(source).stat().st_size + 1000))
        return EncodeResult(partial=partial, size_bytes=partial.stat().st_size, elapsed=0.1)

    monkeypatch.setattr(batch, "encode", bloated)
    return calls


def test_compress_creates_the_default_vault(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = tree_with(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    result = invoke("compress", src, "--out", out, *FAST)
    assert result.exit_code == 0, result.output
    assert "Vault:" in plain(result)
    assert (out / ".clipdump" / "vault.db").is_file()


def test_no_vault_and_custom_vault(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = tree_with(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    result = invoke("compress", src, "--out", out, "--no-vault", *FAST)
    assert result.exit_code == 0, result.output
    assert "Vault: off" in plain(result)
    assert not (out / ".clipdump" / "vault.db").exists()

    custom = tmp_path / "elsewhere" / "my.db"
    result = invoke("compress", src, "--out", out, "--vault", custom, *FAST)
    assert result.exit_code == 0, result.output
    assert custom.is_file()
    assert not (out / ".clipdump" / "vault.db").exists()

    both = invoke("compress", src, "--out", out, "--vault", custom, "--no-vault", *FAST)
    assert both.exit_code == 2
    assert "cannot be used together" in plain(both)


def test_larger_is_remembered_across_runs(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = bloat_encodes(monkeypatch)
    src = tree_with(tmp_path, clip_single_audio)
    out = tmp_path / "out"

    first = invoke("compress", src, "--out", out, *FAST)
    assert first.exit_code == 0, first.output
    assert "output was not smaller" in plain(first)

    second = invoke("compress", src, "--out", out, *FAST)
    assert second.exit_code == 0, second.output
    assert "larger last time" in plain(second)
    assert len(calls) == 1

    dry = invoke("compress", src, "--out", out, "--dry-run", *FAST)
    assert "skip: larger last time" in plain(dry)

    retry = invoke("compress", src, "--out", out, "--retry-larger", *FAST)
    assert retry.exit_code == 0, retry.output
    assert len(calls) == 2


def test_unusable_vault_is_an_error_with_a_way_out(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = tree_with(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    broken = out / ".clipdump" / "vault.db"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not sqlite" * 100)

    for extra in ((), ("--dry-run",)):
        result = invoke("compress", src, "--out", out, *extra, *FAST)
        assert result.exit_code == 2
        assert "--no-vault" in plain(result)

    result = invoke("compress", src, "--out", out, "--no-vault", *FAST)
    assert result.exit_code == 0, result.output


def test_same_source_and_output_creates_no_vault_in_the_source(
    tmp_path: Path, clip_single_audio: Path
) -> None:
    src = tree_with(tmp_path, clip_single_audio)
    result = invoke("compress", src, "--out", src, *FAST)
    assert result.exit_code == 2
    assert not (src / ".clipdump").exists()


# --- stats --------------------------------------------------------------------------------


def test_format_change() -> None:
    assert format_change(None) == "-"
    assert format_change(0) == "0 B"
    assert format_change(1536) == "+1.5 KB"
    assert format_change(-5 * 1024**2) == "-5.0 MB"


def test_stats_needs_exactly_one_location(tmp_path: Path) -> None:
    assert invoke("stats").exit_code == 2
    both = invoke("stats", "--out", tmp_path, "--vault", tmp_path / "v.db")
    assert both.exit_code == 2
    assert "exactly one" in plain(both)


def test_stats_without_a_vault_is_an_error_and_creates_nothing(tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = invoke("stats", "--out", out)
    assert result.exit_code == 2
    assert "no vault" in plain(result)
    assert not out.exists()


def test_stats_after_two_runs(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    for _ in range(2):
        run = invoke("compress", library, "--out", out, *FAST)
        assert run.exit_code == 0, run.output

    result = invoke("stats", "--out", out)
    assert result.exit_code == 0, result.output
    text = plain(result)
    for expected in (
        "By game", "Game One", "Ünïcode Game", "Already Small", "Total",
        "Over time", "Potential saving", "Library change",
    ):  # fmt: skip
        assert expected in text, expected

    by_vault = invoke("stats", "--vault", out / ".clipdump" / "vault.db", "--history", "0")
    assert by_vault.exit_code == 0, by_vault.output
    assert "By game" in plain(by_vault)
    assert "Over time" not in plain(by_vault)

    one = invoke("stats", "--out", out, "--game", "game one")
    assert one.exit_code == 0, one.output
    assert "Game One" in plain(one) and "Ünïcode Game" not in plain(one)

    missing = invoke("stats", "--out", out, "--game", "Nope")
    assert missing.exit_code == 2
    assert "no game named" in plain(missing)


def test_stats_with_no_snapshots_yet(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = tree_with(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    # A single-file run creates the vault but takes no snapshot.
    run = invoke("compress", src / "Game" / "clip.mp4", "--out", out, *FAST)
    assert run.exit_code == 0, run.output
    result = invoke("stats", "--out", out)
    assert result.exit_code == 0, result.output
    assert "No snapshots yet" in plain(result)


# --- compress + library root --------------------------------------------------------------


def two_games(tmp_path: Path, clip: Path) -> Path:
    src = tmp_path / "src"
    for game in ("Game One", "Game Two"):
        (src / game).mkdir(parents=True)
        shutil.copy2(clip, src / game / "clip.mp4")
    return src


def test_library_root_is_shown_enforced_and_overridable(
    tmp_path: Path, clip_hevc_low: Path
) -> None:
    src = two_games(tmp_path, clip_hevc_low)
    out = tmp_path / "out"

    first = invoke("compress", src / "Game One", "--out", out, *FAST)
    assert first.exit_code == 0, first.output
    assert "Library root:" in plain(first) and "(new)" in plain(first)

    outside = invoke("compress", src, "--out", out, *FAST)
    assert outside.exit_code == 2
    assert "library root" in plain(outside) and "Game One" in plain(outside)

    moved = invoke("compress", src, "--out", out, "--library-root", src, *FAST)
    assert moved.exit_code == 0, moved.output
    assert "(was " in plain(moved)

    again = invoke("compress", src / "Game Two", "--out", out, *FAST)
    assert again.exit_code == 0, again.output
    assert "(new)" not in plain(again) and "(was " not in plain(again)


def test_library_root_that_excludes_the_source_creates_nothing(
    tmp_path: Path, clip_hevc_low: Path
) -> None:
    src = two_games(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    result = invoke("compress", src, "--out", out, "--library-root", src / "Game One", *FAST)
    assert result.exit_code == 2
    assert not out.exists()


def test_conflict_is_reported_and_exits_1(tmp_path: Path, clip_single_audio: Path) -> None:
    src = tree_with(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    output = out / "Game" / "clip.mp4"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"not ours")

    for extra in (("--dry-run",), ()):
        result = invoke("compress", src, "--out", out, *extra, *FAST)
        assert result.exit_code == 1, result.output
        assert "conflict" in plain(result).lower()
    assert "nothing was changed" in plain(result)
    assert output.read_bytes() == b"not ours"


def test_single_file_run_records_no_library_root(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = two_games(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    result = invoke("compress", src / "Game One" / "clip.mp4", "--out", out, *FAST)
    assert result.exit_code == 0, result.output
    assert not (out / ".clipdump" / "library-root").exists()


# --- trim -----------------------------------------------------------------------------------


def test_trim_reports_the_snapped_range(clip_keyframes: Path, tmp_path: Path) -> None:
    out = tmp_path / "cut.mp4"
    result = invoke("trim", clip_keyframes, "--start", "0:02.5", "--end", "5", "--out", out)
    assert result.exit_code == 0, result.output
    text = plain(result)
    assert "0:02.000 - 0:05.000" in text
    assert "moved back 0.500 s" in text
    assert out.is_file()


def test_trim_bad_time_is_a_usage_error(clip_keyframes: Path, tmp_path: Path) -> None:
    out = tmp_path / "cut.mp4"
    result = invoke("trim", clip_keyframes, "--start", "1:75", "--end", "5", "--out", out)
    assert result.exit_code == 2
    assert "invalid time" in plain(result)
    assert not out.exists()


def test_trim_refuses_an_existing_output(clip_keyframes: Path, tmp_path: Path) -> None:
    out = tmp_path / "cut.mp4"
    out.write_bytes(b"precious")
    result = invoke("trim", clip_keyframes, "--start", "1", "--end", "2", "--out", out)
    assert result.exit_code == 2
    assert "already exists" in plain(result)
    assert out.read_bytes() == b"precious"


def test_trim_ctrl_c_exits_130_and_cleans_up(
    clip_keyframes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump.core import trim as trim_module

    def interrupted(cmd: list[str], on_progress: object = None, **_: object) -> None:
        Path(cmd[-1]).write_bytes(b"half")
        raise KeyboardInterrupt

    monkeypatch.setattr(trim_module, "run_ffmpeg", interrupted)
    out = tmp_path / "cut.mp4"
    result = invoke("trim", clip_keyframes, "--start", "1", "--end", "2", "--out", out)
    assert result.exit_code == 130
    assert not out.exists()
    assert not partial_path(out).exists()


# --- export ---------------------------------------------------------------------------------


def test_export_fits_the_cap(clip_two_audio: Path, tmp_path: Path) -> None:
    out = tmp_path / "share.mp4"
    result = invoke("export", clip_two_audio, "--max-size", "200KB", "--out", out)
    assert result.exit_code == 0, result.output
    text = plain(result)
    assert "Plan:" in text
    assert "of the 200,000-byte cap" in text
    assert "SSIM vs source" in text
    assert out.stat().st_size <= 200_000


def test_export_bad_size_is_a_usage_error(clip_two_audio: Path, tmp_path: Path) -> None:
    result = invoke("export", clip_two_audio, "--max-size", "10", "--out", tmp_path / "s.mp4")
    assert result.exit_code == 2
    assert "invalid size" in plain(result)


def test_export_impossible_cap_says_what_would_fit(clip_two_audio: Path, tmp_path: Path) -> None:
    out = tmp_path / "s.mp4"
    result = invoke("export", clip_two_audio, "--max-size", "20KB", "--out", out)
    assert result.exit_code == 2
    assert "longest that fits" in plain(result)
    assert not out.exists()


def test_export_ctrl_c_exits_130_and_cleans_up(
    clip_two_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump.core import export as export_module

    def interrupted(cmd: list[str], on_progress: object = None, **_: object) -> None:
        if cmd[-1] != "-":
            Path(cmd[-1]).write_bytes(b"half")
        raise KeyboardInterrupt

    monkeypatch.setattr(export_module, "run_ffmpeg", interrupted)
    out = tmp_path / "share.mp4"
    result = invoke("export", clip_two_audio, "--max-size", "10MB", "--out", out)
    assert result.exit_code == 130
    assert not out.exists()
    assert not partial_path(out).exists()


# --- compile --------------------------------------------------------------------------------


def test_compile_joins_matching_clips(clip_single_audio: Path, tmp_path: Path) -> None:
    out = tmp_path / "joined.mp4"
    result = invoke(
        "compile", clip_single_audio, clip_single_audio, "--out", out, "--encoder", "cpu"
    )
    assert result.exit_code == 0, result.output
    assert "lossless" in plain(result)
    assert out.is_file()


def test_compile_with_max_size(
    clip_single_audio: Path, clip_two_audio: Path, tmp_path: Path
) -> None:
    out = tmp_path / "share.mp4"
    result = invoke(
        "compile", clip_single_audio, clip_two_audio, "--out", out,
        "--encoder", "cpu", "--preset", "archive", "--max-size", "300KB",
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    text = plain(result)
    assert "re-encoded to match the first" in text
    assert "of the 300,000-byte cap" in text
    assert out.stat().st_size <= 300_000


def test_compile_needs_two_clips(clip_single_audio: Path, tmp_path: Path) -> None:
    result = invoke("compile", clip_single_audio, "--out", tmp_path / "j.mp4")
    assert result.exit_code == 2
    assert "at least two" in plain(result)


# --- replace / quarantine / purge / restore -------------------------------------------------


def compressed_tree(tmp_path: Path, clip: Path) -> tuple[Path, Path]:
    """src/Game/clip.mp4 compressed into out/. Returns (source file, out dir)."""
    src = tree_with(tmp_path, clip)
    out = tmp_path / "out"
    result = invoke("compress", src, "--out", out, *FAST)
    assert result.exit_code == 0, result.output
    return src / "Game" / "clip.mp4", out


def test_replace_refuses_without_a_terminal(clip_single_audio: Path, tmp_path: Path) -> None:
    source, out = compressed_tree(tmp_path, clip_single_audio)
    original = source.read_bytes()
    result = invoke("replace", "--out", out)  # CliRunner's stdin is not a terminal
    assert result.exit_code == 1
    assert "interactive terminal" in plain(result)
    assert source.read_bytes() == original
    assert (out / "Game" / "clip.mp4").is_file()


def test_replace_wrong_answer_changes_nothing(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    source, out = compressed_tree(tmp_path, clip_single_audio)
    original = source.read_bytes()
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    result = runner.invoke(
        app, ["replace", "--out", str(out)], input="yes\n", env={"COLUMNS": "200"}
    )
    assert result.exit_code == 1
    assert "did not type 'replace'" in plain(result)
    assert source.read_bytes() == original


def test_replace_restore_cycle(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    source, out = compressed_tree(tmp_path, clip_single_audio)
    original = source.read_bytes()
    output = (out / "Game" / "clip.mp4").read_bytes()
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)

    result = runner.invoke(
        app, ["replace", "--out", str(out)], input="replace\n", env={"COLUMNS": "200"}
    )
    text = plain(result)
    assert result.exit_code == 0, text
    assert "1 original(s)" in text and "Space freed" in text
    assert "1 of 1 replaced" in text
    assert source.read_bytes() == output
    quarantined = tmp_path / "src" / ".clipdump-quarantine" / "Game" / "clip.mp4"
    assert quarantined.read_bytes() == original

    status = invoke("quarantine", "--out", out)
    assert "1 original(s) held" in plain(status)
    assert "Retention: off" in plain(status)

    again = invoke("compress", tmp_path / "src", "--out", out, *FAST)
    assert again.exit_code == 0
    assert "skipped" in plain(again)
    assert not (out / "Game" / "clip.mp4").exists()  # never re-encoded

    back = invoke("restore", "--out", out, "--all")
    assert back.exit_code == 0, plain(back)
    assert source.read_bytes() == original
    assert (out / "Game" / "clip.mp4").read_bytes() == output


def test_library_commands_work_with_a_relative_out_from_any_folder(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    src = tree_with(tmp_path, clip_single_audio)
    source = src / "Game" / "clip.mp4"
    original = source.read_bytes()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)

    monkeypatch.chdir(tmp_path)
    assert invoke("compress", "src", "--out", "out", *FAST).exit_code == 0
    monkeypatch.chdir(elsewhere)
    replaced = runner.invoke(app, ["replace", "--out", str(Path("..", "out"))], input="replace\n")
    assert replaced.exit_code == 0, plain(replaced)
    monkeypatch.chdir(tmp_path)
    restored = invoke("restore", "--out", "out", Path("src", "Game", "clip.mp4"))
    assert restored.exit_code == 0, plain(restored)
    assert source.read_bytes() == original
    assert (tmp_path / "out" / "Game" / "clip.mp4").is_file()
    assert list(elsewhere.iterdir()) == []


def test_retention_setting_and_purge_preview(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    _source, out = compressed_tree(tmp_path, clip_single_audio)
    off = invoke("purge", "--out", out, "--dry-run")
    assert off.exit_code == 0
    assert "Retention is off" in plain(off)

    assert invoke("quarantine", "--out", out, "--retention-days", "0").exit_code == 2
    assert invoke("quarantine", "--out", out, "--retention-days", "soon").exit_code == 2
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    set_result = invoke("quarantine", "--out", out, "--retention-days", "30")
    assert set_result.exit_code == 0
    assert "Retention set: 30 day(s)" in plain(set_result)

    runner.invoke(app, ["replace", "--out", str(out)], input="replace\n")
    preview = invoke("purge", "--out", out, "--dry-run")
    assert "Nothing is older than 30 day(s)" in plain(preview)

    assert invoke("quarantine", "--out", out, "--retention-days", "off").exit_code == 0
    assert "Retention: off" in plain(invoke("quarantine", "--out", out))


def test_restore_needs_files_or_all(tmp_path: Path) -> None:
    result = invoke("restore", "--out", tmp_path)
    assert result.exit_code == 2


def test_any_library_command_purges_expired_originals_and_says_so(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from clipdump import cli
    from clipdump.core.quarantine import save_retention

    source, out = compressed_tree(tmp_path, clip_single_audio)
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    runner.invoke(app, ["replace", "--out", str(out)], input="replace\n")
    q_root = tmp_path / "src" / ".clipdump-quarantine"
    manifest = q_root / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["entries"][0]["replaced_at"] = "2020-01-01T00:00:00+00:00"  # long ago
    manifest.write_text(json.dumps(data), encoding="utf-8")

    still_off = invoke("quarantine", "--out", out)  # retention off: nothing deleted
    assert (q_root / "Game" / "clip.mp4").is_file()
    assert "purged" not in plain(still_off).replace("0 purged", "")

    save_retention(tmp_path / "src", 7)
    result = invoke("quarantine", "--out", out)  # a later command: automatic purge, as designed
    assert result.exit_code == 0
    assert "purged" in plain(result) and "clip.mp4" in plain(result)
    assert not (q_root / "Game" / "clip.mp4").exists()
    assert source.is_file()  # the replacement stays


def _expired_replacement(
    tmp_path: Path, clip: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """Replace one file and backdate it. Returns (quarantined original, out dir)."""
    import json

    from clipdump import cli

    _source, out = compressed_tree(tmp_path, clip)
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    runner.invoke(app, ["replace", "--out", str(out)], input="replace\n")
    manifest = tmp_path / "src" / ".clipdump-quarantine" / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["entries"][0]["replaced_at"] = "2020-01-01T00:00:00+00:00"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    return tmp_path / "src" / ".clipdump-quarantine" / "Game" / "clip.mp4", out


def test_setting_retention_purges_only_after_typing_purge(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quarantined, out = _expired_replacement(tmp_path, clip_single_audio, monkeypatch)
    result = runner.invoke(
        app, ["quarantine", "--out", str(out), "--retention-days", "7"], input="purge\n",
        env={"COLUMNS": "200"},
    )  # fmt: skip
    text = plain(result)
    assert result.exit_code == 0, text
    assert "due now" in text and "Type 'purge'" in text
    assert not quarantined.exists()


@pytest.mark.parametrize("answer", ["", "yes", "PURGE", "replace"])
def test_setting_retention_wrong_answer_purges_nothing(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    quarantined, out = _expired_replacement(tmp_path, clip_single_audio, monkeypatch)
    result = runner.invoke(
        app, ["quarantine", "--out", str(out), "--retention-days", "7"], input=f"{answer}\n",
        env={"COLUMNS": "200"},
    )  # fmt: skip
    text = plain(result)
    assert result.exit_code == 0, text
    assert "did not type 'purge'" in text
    assert "Retention not changed" in text
    assert "Retention: off" in text  # the previous setting stays
    assert quarantined.is_file()
    later = invoke("quarantine", "--out", out)  # so no later command purges it either
    assert later.exit_code == 0
    assert quarantined.is_file()


def test_cancelling_a_new_retention_keeps_the_previous_one(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump.core.quarantine import load_retention, save_retention

    quarantined, out = _expired_replacement(tmp_path, clip_single_audio, monkeypatch)
    root = tmp_path / "src"
    save_retention(root, 10_000)  # longer than the backdating: nothing due yet
    result = runner.invoke(
        app, ["quarantine", "--out", str(out), "--retention-days", "7"], input="\n",
        env={"COLUMNS": "200"},
    )  # fmt: skip
    assert result.exit_code == 0, plain(result)
    assert "Retention: 10000 day(s)" in plain(result)
    assert load_retention(root) == 10_000
    assert quarantined.is_file()


def test_setting_retention_with_nothing_due_asks_nothing(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    _source, out = compressed_tree(tmp_path, clip_single_audio)
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    runner.invoke(app, ["replace", "--out", str(out)], input="replace\n")
    result = invoke("quarantine", "--out", out, "--retention-days", "7")
    assert result.exit_code == 0
    assert "Type 'purge'" not in plain(result)
    assert (tmp_path / "src" / ".clipdump-quarantine" / "Game" / "clip.mp4").is_file()


@pytest.mark.parametrize("previous", [None, 10_000])
@pytest.mark.parametrize("new", ["7", "20000", "off"])
def test_retention_cannot_be_changed_without_a_terminal(
    clip_single_audio: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    previous: int | None,
    new: str,
) -> None:
    """Invariants 7 and 8: a script can never make an original due for deletion."""
    from clipdump import cli
    from clipdump.core.quarantine import load_retention, save_retention

    quarantined, out = _expired_replacement(tmp_path, clip_single_audio, monkeypatch)
    save_retention(tmp_path / "src", previous)
    monkeypatch.setattr(cli, "_is_interactive", lambda: False)
    result = runner.invoke(
        app, ["quarantine", "--out", str(out), "--retention-days", new], input="purge\n",
        env={"COLUMNS": "200"},
    )  # fmt: skip
    assert result.exit_code == 1
    assert "interactive terminal" in plain(result) and "nothing was changed" in plain(result)
    assert load_retention(tmp_path / "src") == previous

    assert invoke("quarantine", "--out", out).exit_code == 0  # nor does a later command purge
    assert quarantined.is_file()


@pytest.mark.parametrize("targets", [["--all"], ["clip.mp4"]])
def test_restore_never_purges_first(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targets: list[str]
) -> None:
    from clipdump.core.quarantine import save_retention

    quarantined, out = _expired_replacement(tmp_path, clip_single_audio, monkeypatch)
    original = quarantined.read_bytes()
    save_retention(tmp_path / "src", 1)  # the original has been due for years
    monkeypatch.chdir(tmp_path / "src" / "Game")
    result = invoke("restore", "--out", out, *targets)
    assert result.exit_code == 0, plain(result)
    assert "purged" not in plain(result)
    assert (tmp_path / "src" / "Game" / "clip.mp4").read_bytes() == original


def test_every_library_command_is_refused_while_another_run_uses_the_folder(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_elsewhere: Held
) -> None:
    from clipdump.core.quarantine import save_retention

    quarantined, out = _expired_replacement(tmp_path, clip_single_audio, monkeypatch)
    save_retention(tmp_path / "src", 1)
    src = tmp_path / "src"
    with held_elsewhere(out, "compress"):
        for command in (
            ["compress", src, *FAST],
            ["replace"],
            ["restore", "--all"],
            ["purge"],
            ["quarantine"],
            ["quarantine", "--retention-days", "off"],
        ):
            result = invoke(*command, "--out", out)
            assert result.exit_code == 2, (command, plain(result))
            assert "already working on" in plain(result), command
        assert quarantined.is_file()  # nothing purged, nothing restored
        # Commands that only read still work.
        assert invoke("purge", "--out", out, "--dry-run").exit_code == 0
        assert invoke("compress", src, "--out", out, "--dry-run", *FAST).exit_code == 0
        assert invoke("stats", "--out", out).exit_code == 0
    assert invoke("purge", "--out", out).exit_code == 0
    assert not quarantined.exists()


def test_replace_holds_the_lock_while_it_waits_for_the_answer(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan on screen must still be true when the user answers."""
    import builtins
    import threading

    from clipdump import cli
    from clipdump.core.lock import LockError, output_lock

    _source, out = compressed_tree(tmp_path, clip_single_audio)
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    others: list[str] = []

    def other_run() -> None:
        try:
            with output_lock(out, "compress"):
                others.append("got in")
        except LockError:
            others.append("refused")

    def answer(_prompt: str = "") -> str:
        thread = threading.Thread(target=other_run)
        thread.start()
        thread.join()
        return "no"

    monkeypatch.setattr(builtins, "input", answer)
    assert invoke("replace", "--out", out).exit_code == 1
    assert others == ["refused"]
