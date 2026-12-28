"""Tests for clipdump.cli, driven through Typer's CliRunner (CPU encoder only)."""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol

import pytest
from rich.text import Text
from typer.testing import CliRunner

from clipdump import __version__
from clipdump.cli import (
    app,
    escape,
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
from clipdump.core.scan import output_path, scan_layout
from clipdump.core.sources import (
    Game,
    Kind,
    Layout,
    Source,
    load_layout,
    marker_path,
    save_layout,
    sources_path,
)

Held = Callable[..., AbstractContextManager[None]]  # the `held_elsewhere` fixture
runner = CliRunner()
FAST = ["--preset", "archive", "--encoder", "cpu", "--ssim-threshold", "0.9"]
FAST += ["--as", "collection"]  # these trees are too small for a sure detection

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
    "text",
    [
        "D:\\Clips\\[PC] Rust",
        "D:\\[pc] Rust\\[2024]\\a",
        "[bold]x[/]",
        "a\\[b",
        "\\\\nas\\[X]\\[x]",
    ],
)
def test_escaped_text_is_printed_exactly(text: str) -> None:
    assert Text.from_markup(f"[dim]{escape(text)}[/]").plain == text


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
        "--vault", "--no-vault", "--retry-larger", "--library-root", "--as",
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


@pytest.mark.slow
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


@pytest.mark.slow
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


@pytest.mark.slow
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


@pytest.mark.slow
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
        "Over time", "Saved so far", "Waiting for you", "Size change",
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
    shutil.copy2(clip_hevc_low, src / "Game" / "another.mp4")
    out = tmp_path / "out"
    # A run over part of a game creates the vault but takes no snapshot.
    run = invoke("compress", src / "Game" / "clip.mp4", "--out", out, *FAST)
    assert run.exit_code == 0, run.output
    result = invoke("stats", "--out", out)
    assert result.exit_code == 0, result.output
    assert "No snapshots yet" in plain(result)


# --- compress + source folders -----------------------------------------------------------


def two_games(tmp_path: Path, clip: Path) -> Path:
    src = tmp_path / "src"
    for game in ("Game One", "Game Two"):
        (src / game).mkdir(parents=True)
        shutil.copy2(clip, src / game / "clip.mp4")
    return src


def test_adding_the_folder_above_a_game_is_no_error(tmp_path: Path, clip_hevc_low: Path) -> None:
    """In v0.4 the second command failed: "outside this output folder's library root"."""
    src = two_games(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    first = invoke("compress", src / "Game One", "--out", out, *FAST[:-2])  # the kind is clear
    assert first.exit_code == 0, first.output
    assert "Game One (game folder) (added)" in plain(first)

    above = invoke("compress", src, "--out", out, *FAST[:-2])
    assert above.exit_code == 0, above.output
    assert "src (collection of game folders) (added)" in plain(above)
    assert plain(above).count("(added)") == 1

    again = invoke("compress", "--out", out, *FAST[:-2])  # no path: everything on the list
    assert again.exit_code == 0, again.output
    assert "(added)" not in plain(again) and "2  skipped" in plain(again)


def test_old_library_root_option_adds_a_collection(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = two_games(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    args = ["compress", src / "Game One", "--out", out, "--library-root", src, *FAST[:-2]]
    result = invoke(*args)
    assert result.exit_code == 0, result.output
    assert "--library-root now means" in plain(result)
    assert "src (collection of game folders) (added)" in plain(result)
    assert "1  skipped" in plain(result)  # only the folder that was asked for


def test_an_unclear_kind_is_asked_or_refused_but_never_guessed(
    tmp_path: Path, clip_hevc_low: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    src = tree_with(tmp_path, clip_hevc_low)  # one folder: a game's part, or a small collection
    out = tmp_path / "out"
    refused = invoke("compress", src, "--out", out, *FAST[:-2])
    message = " ".join(plain(refused).split())  # where it wraps depends on the temp path's length
    assert refused.exit_code == 2 and "--as game" in message
    assert not out.exists()

    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    args = [str(a) for a in ("compress", src, "--out", out, *FAST[:-2])]
    asked = runner.invoke(app, args, input="maybe\ngame\n", env={"COLUMNS": "200"})
    assert asked.exit_code == 0, plain(asked)
    assert "src (game folder) (added)" in plain(asked)


def test_a_single_file_names_the_folder_it_belongs_to(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = two_games(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    result = invoke("compress", src / "Game One" / "clip.mp4", "--out", out, *FAST[:-2])
    assert result.exit_code == 0, result.output
    assert "Game One (game folder) (added)" in plain(result)


@pytest.mark.slow
def test_cli_and_core_agree_on_output_paths(tmp_path: Path, clip_single_audio: Path) -> None:
    """Whatever is typed, a clip's copy is at the address the app computes for it."""
    src = two_games(tmp_path, clip_single_audio)
    typed = [src, src / "Game One", src / "Game One" / "clip.mp4"]
    for number, path in enumerate(typed):
        out = tmp_path / f"out{number}"
        result = invoke("compress", path, "--out", out, *FAST[:-2])
        assert result.exit_code == 0, result.output
        videos = {v.path: output_path(v, out) for v in scan_layout(load_layout(out))}
        assert all(target.is_file() for target in videos.values())
        assert (out / "Game One" / "clip.mp4").resolve() in videos.values()


# --- sources and migrate --------------------------------------------------------------------


def test_sources_list_add_name_and_remove(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = two_games(tmp_path, clip_hevc_low)
    twin = tmp_path / "old" / "Game One"
    twin.mkdir(parents=True)
    shutil.copy2(clip_hevc_low, twin / "clip.mp4")
    out = tmp_path / "out"
    assert invoke("sources", "--out", out).exit_code == 2  # nothing recorded yet

    added = invoke("sources", "add", src, "--out", out)
    assert added.exit_code == 0, plain(added)
    assert "collection of game folders" in plain(added)
    second = invoke("sources", "add", twin, "--out", out)
    assert second.exit_code == 0 and "already called" not in plain(second)
    assert "is part of Game One, together with" in plain(second)
    assert load_layout(out).name_of(twin.resolve()).name == "Game One"

    named = invoke("sources", "add", twin, "--out", out, "--name", "Old One")
    assert named.exit_code == 0 and "called Old One" in plain(named)
    # A folder with the name the user gave to another one is not added to it without asking.
    other = tmp_path / "other" / "Old One"
    other.mkdir(parents=True)
    shutil.copy2(clip_hevc_low, other / "clip.mp4")
    flagged = invoke("sources", "add", other, "--out", out)
    assert flagged.exit_code == 0 and "already called" in plain(flagged)
    listed = plain(invoke("sources", "--out", out))
    assert "needs a name" in listed and "Old One (other)" in listed
    assert invoke("sources", "remove", other, "--out", out).exit_code == 0
    assert "needs a name" not in plain(invoke("sources", "--out", out))
    taken = invoke("sources", "add", twin, "--out", out, "--name", "game two")
    assert taken.exit_code == 2

    nothing = invoke("sources", "add", src / "Game Two", "--out", out)
    assert nothing.exit_code == 0 and "included already" in plain(nothing)
    removed = invoke("sources", "remove", twin, "--out", out)
    assert removed.exit_code == 0 and "No file was deleted" in plain(removed)
    assert invoke("sources", "remove", twin, "--out", out).exit_code == 2
    assert (twin / "clip.mp4").is_file()


def merged_games(tmp_path: Path) -> tuple[Path, Path, Path]:
    """`Valheim` and `Valheim modded`, compressed as two games. The files are placeholders: a
    copy's modified time says whose it is."""
    out, main, modded = tmp_path / "out", tmp_path / "A" / "Valheim", tmp_path / "Valheim modded"
    for number, path in enumerate((main / "a.mp4", modded / "b.mp4"), start=1):
        copy = out / path.parent.name / path.name
        for file in (path, copy):
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"x")
            os.utime(file, (1_700_000_000 + number, 1_700_000_000 + number))
        assert invoke("sources", "add", path.parent, "--out", out, "--as", "game").exit_code == 0
    return out, main, modded


def copies_in(out: Path) -> set[str]:
    return {p.relative_to(out).as_posix() for p in out.rglob("*.mp4")}


def test_merge_and_separate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clipdump import cli

    out, main, modded = merged_games(tmp_path)
    before, recorded = copies_in(out), sources_path(out).read_bytes()
    suggested = plain(invoke("sources", "--out", out))
    assert "Maybe" in suggested and "sources merge" in suggested

    merge = ["sources", "merge", str(main), str(modded), "--name", "Valheim", "--out", str(out)]
    preview = invoke(*merge, "--dry-run")
    assert preview.exit_code == 0 and "Dry run: nothing was changed" in plain(preview)
    assert str(Path("Valheim modded", "b.mp4")) in plain(preview)
    refused = invoke(*merge)  # nobody to ask
    assert refused.exit_code == 2 and "in a terminal" in plain(refused)
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    assert runner.invoke(app, merge, input="n\n").exit_code == 1
    assert copies_in(out) == before and sources_path(out).read_bytes() == recorded

    done = runner.invoke(app, merge, input="y\n", env={"COLUMNS": "200"})
    assert done.exit_code == 0, plain(done)
    assert copies_in(out) == {"Valheim/a.mp4", "Valheim/b.mp4"}
    listed = plain(invoke("sources", "--out", out))
    rows = [line for line in listed.splitlines() if "│ Valheim" in line]
    assert len(rows) == 1 and "│     2 │" in rows[0]  # one line with the clips of both
    assert str(main) in listed and str(modded) in listed and "sources merge" not in listed

    split = ["sources", "separate", str(modded), "--out", str(out)]
    assert invoke(*split, "--dry-run").exit_code == 0 and len(copies_in(out)) == 2
    assert load_layout(out).folders_called("Valheim") == [main.resolve(), modded.resolve()]
    done = runner.invoke(app, split, input="y\n", env={"COLUMNS": "200"})
    assert done.exit_code == 0 and copies_in(out) == before, plain(done)
    again = invoke(*split)
    assert again.exit_code == 2 and "shares its game with no other folder" in plain(again)
    assert "sources merge" not in plain(invoke("sources", "--out", out))  # it was the user's choice


def library_with(out: Path, names: dict[str, str | None]) -> dict[str, Path]:
    """Game folders with a placeholder clip each, listed and (unless None) with a name on record."""
    root = out.parent
    folders = {name: (root / name).resolve() for name in names}
    for folder in folders.values():
        folder.mkdir(parents=True)
        (folder / "a.mp4").write_bytes(b"x")
    games = [Game(folders[name], output) for name, output in names.items() if output]
    sources = [Source(folder, Kind.GAME) for folder in folders.values()]
    save_layout(Layout(out.resolve(), tuple(sources), tuple(games)))
    return folders


def test_every_merge_command_that_sources_prints_works(tmp_path: Path) -> None:
    out = tmp_path / "out"
    names = {
        "New/(X) Apex Legends": None,
        "Old/Apex Legends": "Apex Legends",
        "New/RL": "Rocket League",  # the next one needs a name
        "Old/Rocket League": None,
        "New/Hades": "Hades (New)",
        "Old/Hades": "Hades",
        "New/[PC] Half-Life": None,
        "Old/Half Life": None,
        "Older/HalfLife": None,
        "New/(X) Valheim": None,
        "Old/Valheim modded": None,
        "New/Rust": None,
        "Old/Rust (Old recordings)": None,
        "New/(X) The Forest": None,
        "New/Sons Of The Forest": None,
        "New/Deep Rock Galactic": None,
        "New/Deep Rock Galactic Survivor": None,
    }
    library_with(out, names)
    # As narrow as a terminal gets: a command must still be one line, or it cannot be copied.
    listed = runner.invoke(app, ["sources", "--out", str(out)], env={"COLUMNS": "60"})
    likely, _, maybe = plain(listed).partition("\nMaybe")
    commands = {
        part: [line.strip() for line in text.splitlines() if "clipdump sources merge" in line]
        for part, text in (("likely", likely), ("maybe", maybe))
    }
    merged_as = {
        part: [re.findall(r'--name "(.*?)"', line)[0] for line in lines]
        for part, lines in commands.items()
    }
    assert sorted(merged_as["likely"]) == ["Apex Legends", "Hades", "HalfLife", "Rocket League"]
    assert sorted(merged_as["maybe"]) == ["Rust", "Valheim"]
    for command in commands["likely"] + commands["maybe"]:
        args = [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', command)]
        result = invoke(*args[1:], "--dry-run")
        assert result.exit_code == 0, f"{command}\n{plain(result)}"
        assert "Dry run: nothing was changed" in plain(result)


@pytest.mark.parametrize("tagged", [None, "Apex Legends", "(X) Apex Legends"])
@pytest.mark.parametrize("main", [None, "Apex Legends", "Apex Legends (Old)"])
def test_merging_into_the_name_of_one_of_the_folders(
    tmp_path: Path, tagged: str | None, main: str | None
) -> None:
    out = tmp_path / "out"
    names = {"New/(X) Apex Legends": tagged, "Old/Apex Legends": main}
    for order in (1, -1):
        shutil.rmtree(tmp_path / "New", ignore_errors=True)
        shutil.rmtree(tmp_path / "Old", ignore_errors=True)
        folders = list(library_with(out, names).values())[::order]
        merge = ("sources", "merge", *folders, "--name", "Apex Legends", "--out", out)
        result = invoke(*merge, "--dry-run")
        assert result.exit_code == 0, plain(result)


def test_a_refused_merge_says_that_another_folder_has_the_name(tmp_path: Path) -> None:
    """Folders with the same name are easy to mix up, so the message says it is not one of them."""
    out = tmp_path / "out"
    names = {"New/(X) Apex Legends": None, "Old/Apex Legends": "Apex Legends (Old)"}
    tagged, old, third = library_with(out, {**names, "Third/Apex Legends": None}).values()
    merge = ("sources", "merge", tagged, old, "--name", "Apex Legends", "--out", out, "--dry-run")

    def refusal() -> str:
        result = invoke(*merge)
        assert result.exit_code == 2 and str(third) in plain(result)
        return " ".join(plain(result).replace("│", " ").split())

    assert "not one of the folders to merge. If it is the same game" in refusal()
    assert invoke(*merge[:4], third, *merge[4:]).exit_code == 0
    layout = load_layout(out).with_recorded([third]).without_source(third)
    save_layout(layout)
    assert "not in your source folders any more" in refusal()


def test_merging_asks_even_if_no_copy_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    out, main, modded = merged_games(tmp_path)
    shutil.rmtree(out / "Valheim modded")
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    args = ["sources", "merge", str(main), str(modded), "--name", "Valheim", "--out", str(out)]
    assert runner.invoke(app, args, input="\n").exit_code == 1
    assert len(load_layout(out).folders_called("Valheim")) == 1
    assert runner.invoke(app, args, input="y\n").exit_code == 0
    assert len(load_layout(out).folders_called("Valheim")) == 2


def test_merge_needs_two_game_folders_and_a_free_name(tmp_path: Path) -> None:
    out, main, modded = merged_games(tmp_path)
    end = ("--name", "Valheim", "--out", out)
    alone = invoke("sources", "merge", main, main, *end)
    assert alone.exit_code == 2 and "at least two" in plain(alone)
    assert invoke("sources", "merge", main, tmp_path, *end).exit_code == 2  # no game folder
    other = tmp_path / "Hades"
    other.mkdir()
    (other / "c.mp4").write_bytes(b"x")
    assert invoke("sources", "add", other, "--out", out, "--as", "game").exit_code == 0
    taken = invoke("sources", "merge", main, modded, "--name", "Hades", "--out", out)
    assert taken.exit_code == 2 and "already used" in plain(taken)
    named = invoke("sources", "add", other, "--out", out, "--name", "Valheim")
    text = " ".join(plain(named).replace("│", " ").split())
    assert named.exit_code == 2 and "sources merge" in text
    assert load_layout(out).name_of(other.resolve()).name == "Hades"


@pytest.mark.slow
def test_replace_game_covers_every_folder_of_a_merged_game(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    out = tmp_path / "out"
    folders = [tmp_path / name for name in ("A/Valheim", "B/Valheim", "C/Hades")]
    for number, folder in enumerate(folders):
        folder.mkdir(parents=True)
        shutil.copy2(clip_single_audio, folder / f"{number}.mp4")
        added = invoke("sources", "add", folder, "--out", out, "--as", "game")
        assert added.exit_code == 0, plain(added)
    assert invoke("compress", "--out", out, *FAST).exit_code == 0
    assert invoke("replace", "--out", out, "--game", "Nope").exit_code == 2
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    args = ["replace", "--out", str(out), "--game", "valheim"]
    result = runner.invoke(app, args, input="replace\n", env={"COLUMNS": "200"})
    text = plain(result)
    assert result.exit_code == 0 and "2 of 2 replaced" in text, text
    assert all(f"1 original(s) in {folder.resolve()}" in text for folder in folders[:2])
    held = [(folder / ".clipdump-quarantine").is_dir() for folder in folders]
    assert held == [True, True, False]


@pytest.mark.slow
def test_renaming_a_game_moves_its_copies_after_a_yes(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    source, out = compressed_tree(tmp_path, clip_single_audio)
    args = ["sources", "add", str(source.parent), "--out", str(out), "--name", "New"]
    refused = invoke(*args)
    assert refused.exit_code == 2 and "in a terminal" in plain(refused)
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    assert runner.invoke(app, args, input="\n").exit_code == 1
    assert (out / "Game" / "clip.mp4").is_file()
    result = runner.invoke(app, args, input="y\n")
    assert result.exit_code == 0, plain(result)
    assert (out / "New" / "clip.mp4").is_file() and not (out / "Game").exists()


def old_output(tmp_path: Path, clip: Path) -> tuple[Path, Path]:
    """What v0.4 left when its library root was one game: copies at the top of the folder."""
    source, out = compressed_tree(tmp_path, clip)
    (out / "Game" / "clip.mp4").rename(out / "clip.mp4")
    (out / "Game").rmdir()
    sources_path(out).unlink()
    marker = json.dumps({"version": 1, "library_root": str(source.parent)})
    marker_path(out).write_text(marker, encoding="utf-8")
    return source, out


@pytest.mark.slow
def test_migrate_asks_and_until_then_nothing_else_runs(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    source, out = old_output(tmp_path, clip_single_audio)
    original = source.read_bytes()
    for command in (
        ["compress", source.parent, "--out", out, *FAST],
        ["compress", "--out", out, *FAST],
        ["replace", "--out", out],
        ["purge", "--out", out],
        ["sources", "add", source.parent, "--out", out],
    ):
        stopped = invoke(*command)
        assert stopped.exit_code == 2, (command, plain(stopped))
        assert "clipdump migrate" in plain(stopped)
    assert invoke("sources", "--out", out).exit_code == 0

    preview = invoke("migrate", "--out", out, "--dry-run")
    assert preview.exit_code == 0 and "1 compressed copies" in plain(preview)
    assert invoke("migrate", "--out", out).exit_code == 2  # no terminal, no yes
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    assert runner.invoke(app, ["migrate", "--out", str(out)], input="n\n").exit_code == 1
    assert (out / "clip.mp4").is_file() and not sources_path(out).exists()

    done = runner.invoke(app, ["migrate", "--out", str(out)], input="y\n")
    assert done.exit_code == 0, plain(done)
    assert (out / "Game" / "clip.mp4").is_file() and not (out / "clip.mp4").exists()
    assert source.read_bytes() == original
    again = invoke("compress", "--out", out, *FAST)
    assert again.exit_code == 0 and "already done" in plain(again)
    assert "up to date" in plain(invoke("migrate", "--out", out))
    assert invoke("migrate", "--out", out, "--undo").exit_code == 2


@pytest.mark.slow
@pytest.mark.parametrize("undo", [False, True])
def test_migrate_finishes_or_undoes_an_interrupted_update(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch, undo: bool
) -> None:
    from clipdump import cli
    from clipdump.core import migrate
    from clipdump.core.sources import Kind

    _source, out = old_output(tmp_path, clip_single_audio)
    with monkeypatch.context() as patched:

        def dies(*_: object) -> None:
            raise KeyboardInterrupt

        patched.setattr(migrate, "_finish", dies)
        with pytest.raises(KeyboardInterrupt):
            migrate.apply(migrate.plan_update(out, Kind.GAME))
    stopped = invoke("compress", "--out", out, *FAST)
    assert stopped.exit_code == 2 and "clipdump migrate" in plain(stopped)
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    args = ["migrate", "--out", str(out), *(["--undo"] if undo else [])]
    refused = runner.invoke(app, args, input="n\n")
    assert refused.exit_code == 1 and "Nothing was changed" in plain(refused)
    assert (out / "Game" / "clip.mp4").is_file() and migrate.is_interrupted(out)
    result = runner.invoke(app, args, input="y\n")
    assert result.exit_code == 0, plain(result)
    assert (out / "clip.mp4").is_file() is undo
    assert (out / "Game" / "clip.mp4").is_file() is not undo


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


# --- trim -----------------------------------------------------------------------------------


@pytest.mark.slow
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


@pytest.mark.slow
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


@pytest.mark.slow
def test_compile_joins_matching_clips(clip_single_audio: Path, tmp_path: Path) -> None:
    out = tmp_path / "joined.mp4"
    result = invoke(
        "compile", clip_single_audio, clip_single_audio, "--out", out, "--encoder", "cpu"
    )
    assert result.exit_code == 0, result.output
    assert "lossless" in plain(result)
    assert out.is_file()


@pytest.mark.slow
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


@pytest.mark.slow
def test_replace_refuses_without_a_terminal(clip_single_audio: Path, tmp_path: Path) -> None:
    source, out = compressed_tree(tmp_path, clip_single_audio)
    original = source.read_bytes()
    result = invoke("replace", "--out", out)  # CliRunner's stdin is not a terminal
    assert result.exit_code == 1
    assert "interactive terminal" in plain(result)
    assert source.read_bytes() == original
    assert (out / "Game" / "clip.mp4").is_file()


@pytest.mark.slow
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


@pytest.mark.slow
def test_replace_restore_cycle(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump import cli

    tmp_path /= "[old] clips"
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
    assert f'clipdump restore --out "{out}" --all' in text  # "[old]" is not taken for markup
    assert source.read_bytes() == output
    quarantined = tmp_path / "src" / "Game" / ".clipdump-quarantine" / "clip.mp4"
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


@pytest.mark.slow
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


@pytest.mark.slow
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


@pytest.mark.slow
def test_any_library_command_purges_expired_originals_and_says_so(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from clipdump import cli
    from clipdump.core.quarantine import save_retention

    source, out = compressed_tree(tmp_path, clip_single_audio)
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    runner.invoke(app, ["replace", "--out", str(out)], input="replace\n")
    q_root = tmp_path / "src" / "Game" / ".clipdump-quarantine"
    manifest = q_root / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["entries"][0]["replaced_at"] = "2020-01-01T00:00:00+00:00"  # long ago
    manifest.write_text(json.dumps(data), encoding="utf-8")

    still_off = invoke("quarantine", "--out", out)  # retention off: nothing deleted
    assert (q_root / "clip.mp4").is_file()
    assert "purged" not in plain(still_off).replace("0 purged", "")

    save_retention(out, 7)
    result = invoke("quarantine", "--out", out)  # a later command: automatic purge, as designed
    assert result.exit_code == 0
    assert "purged" in plain(result) and "clip.mp4" in plain(result)
    assert not (q_root / "clip.mp4").exists()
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
    manifest = tmp_path / "src" / "Game" / ".clipdump-quarantine" / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["entries"][0]["replaced_at"] = "2020-01-01T00:00:00+00:00"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    return tmp_path / "src" / "Game" / ".clipdump-quarantine" / "clip.mp4", out


@pytest.mark.slow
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


@pytest.mark.slow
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


@pytest.mark.slow
def test_cancelling_a_new_retention_keeps_the_previous_one(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump.core.quarantine import load_retention, save_retention

    quarantined, out = _expired_replacement(tmp_path, clip_single_audio, monkeypatch)
    save_retention(out, 10_000)  # longer than the backdating: nothing due yet
    result = runner.invoke(
        app, ["quarantine", "--out", str(out), "--retention-days", "7"], input="\n",
        env={"COLUMNS": "200"},
    )  # fmt: skip
    assert result.exit_code == 0, plain(result)
    assert "Retention: 10000 day(s)" in plain(result)
    assert load_retention(out) == 10_000
    assert quarantined.is_file()


@pytest.mark.slow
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
    assert (tmp_path / "src" / "Game" / ".clipdump-quarantine" / "clip.mp4").is_file()


@pytest.mark.slow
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
    save_retention(out, previous)
    monkeypatch.setattr(cli, "_is_interactive", lambda: False)
    result = runner.invoke(
        app, ["quarantine", "--out", str(out), "--retention-days", new], input="purge\n",
        env={"COLUMNS": "200"},
    )  # fmt: skip
    assert result.exit_code == 1
    assert "interactive terminal" in plain(result) and "nothing was changed" in plain(result)
    assert load_retention(out) == previous

    assert invoke("quarantine", "--out", out).exit_code == 0  # nor does a later command purge
    assert quarantined.is_file()


@pytest.mark.slow
@pytest.mark.parametrize("targets", [["--all"], ["clip.mp4"]])
def test_restore_never_purges_first(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targets: list[str]
) -> None:
    from clipdump.core.quarantine import save_retention

    quarantined, out = _expired_replacement(tmp_path, clip_single_audio, monkeypatch)
    original = quarantined.read_bytes()
    save_retention(out, 1)  # the original has been due for years
    monkeypatch.chdir(tmp_path / "src" / "Game")
    result = invoke("restore", "--out", out, *targets)
    assert result.exit_code == 0, plain(result)
    assert "purged" not in plain(result)
    assert (tmp_path / "src" / "Game" / "clip.mp4").read_bytes() == original


@pytest.mark.slow
def test_every_library_command_is_refused_while_another_run_uses_the_folder(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_elsewhere: Held
) -> None:
    from clipdump.core.quarantine import save_retention

    quarantined, out = _expired_replacement(tmp_path, clip_single_audio, monkeypatch)
    save_retention(out, 1)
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


@pytest.mark.slow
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
