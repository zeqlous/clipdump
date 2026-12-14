"""Tests for clipdump.core.quarantine: replace, restore and purge (all inside tmp_path).

These guard invariants 7 and 8: originals are only replaced after the user typed `replace`
at an interactive terminal, they are moved (never deleted) into the quarantine, and only a
retention period the user set can ever delete them.
"""

from __future__ import annotations

import builtins
import dataclasses
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from clipdump.core import quarantine as q
from clipdump.core.batch import BatchOptions, Status, run_batch
from clipdump.core.encoder import EncodeOptions
from clipdump.core.outputs import OUTPUT_TAG
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.probe import probe
from clipdump.core.quarantine import (
    MANIFEST_NAME,
    PurgeRefused,
    QuarantineError,
    ReplacePlan,
    ReplaceRefused,
    State,
    confirm_and_replace,
    load_manifest,
    load_retention,
    plan_replace,
    purge,
    quarantine_root,
    restore,
    save_retention,
)
from clipdump.core.scan import scan
from clipdump.core.sources import Game, Kind, Source, journal_path, load_layout, save_layout
from clipdump.core.vault import CompressedOutput, Vault, default_vault_path
from clipdump.core.verify import VerifyOptions

OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

# Nearly every test here compresses the fixture library first.
pytestmark = pytest.mark.slow


class FakeStdin:
    """Stands in for sys.stdin with a chosen answer to isatty()."""

    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def fake_terminal(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    """A person at a real terminal who types `answer`."""
    monkeypatch.setattr(sys, "stdin", FakeStdin(tty=True))
    monkeypatch.setattr(q, "_is_console", lambda _stream: True)
    monkeypatch.setattr(builtins, "input", lambda prompt="": answer)


class Library:
    """A compressed library in tmp_path: lib/Game/a.mp4 + b.mp4, outputs in out/."""

    def __init__(self, tmp_path: Path, clip: Path) -> None:
        self.root = tmp_path / "lib"
        self.home = self.root / "Game"  # the game folder has its own quarantine
        self.out = tmp_path / "out"
        for name in ("a.mp4", "b.mp4"):
            target = self.root / "Game" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(clip, target)
        self.originals = {p.name: p.read_bytes() for p in (self.root / "Game").iterdir()}
        with Vault.open(default_vault_path(self.out)) as vault:
            result = run_batch(self.root, self.out, OPTIONS, vault=vault)
        assert result.count(Status.COMPRESSED) == 2, result.results

    def source(self, name: str = "a.mp4") -> Path:
        return self.root / "Game" / name

    def output(self, name: str = "a.mp4") -> Path:
        return self.out / "Game" / name

    def quarantined(self, name: str = "a.mp4") -> Path:
        return quarantine_root(self.home) / name

    def records(self) -> list[CompressedOutput]:
        with Vault.open(default_vault_path(self.out)) as vault:
            return vault.compressed_outputs()

    def plan(self) -> ReplacePlan:
        return plan_replace(self.out, self.records())

    def replace_all(self, now: datetime = NOW) -> list[q.MoveResult]:
        return confirm_and_replace(
            self.plan(),
            confirm=q.terminal_confirmation(lambda _prompt: "replace", interactive=True),
            now=now,
        )


@pytest.fixture(scope="module")
def tiny_clip(tmp_path_factory: pytest.TempPathFactory, make_clip: Callable[..., Path]) -> Path:
    """1 s, 160x90: real enough to compress and verify, small enough to do it per test."""
    return make_clip(tmp_path_factory.mktemp("tiny") / "tiny.mp4", duration=1.0, size="160x90")


@pytest.fixture
def lib(tmp_path: Path, tiny_clip: Path) -> Library:
    return Library(tmp_path, tiny_clip)


def snapshot(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()
    }


# --- Planning ---------------------------------------------------------------------------------


def test_plan_lists_compressed_outputs_that_pass_the_resume_check(lib: Library) -> None:
    plan = lib.plan()
    assert {c.source.name for c in plan.candidates} == {"a.mp4", "b.mp4"}
    assert plan.freed_bytes == plan.source_bytes - plan.output_bytes > 0
    assert plan.skipped == ()


def test_plan_skips_a_touched_original(lib: Library) -> None:
    os.utime(lib.source("b.mp4"), (1_800_000_000, 1_800_000_000))
    plan = lib.plan()
    assert [c.source.name for c in plan.candidates] == ["a.mp4"]
    assert plan.skipped[0].reason == "the original changed since it was compressed"


def test_plan_skips_an_output_that_no_longer_matches(lib: Library) -> None:
    os.utime(lib.output("b.mp4"), (1_800_000_000, 1_800_000_000))
    plan = lib.plan()
    assert [c.source.name for c in plan.candidates] == ["a.mp4"]
    assert "modified time" in plan.skipped[0].reason


def test_plan_skips_an_output_of_another_length(
    lib: Library, tmp_path: Path, make_clip: Callable[..., Path]
) -> None:
    """A cut-off output with the right modified time must never replace an original."""
    shorter = make_clip(tmp_path / "short.mp4", duration=0.3, size="64x36", audio_tracks=0)
    mtime = lib.output("b.mp4").stat().st_mtime_ns
    shutil.copyfile(shorter, lib.output("b.mp4"))
    os.utime(lib.output("b.mp4"), ns=(mtime, mtime))
    assert lib.output("b.mp4").stat().st_size < lib.source("b.mp4").stat().st_size

    # Without a recorded size, which would already give it away (see the next test).
    records = [dataclasses.replace(r, output_bytes=None) for r in lib.records()]
    plan = plan_replace(lib.out, records)
    assert [c.source.name for c in plan.candidates] == ["a.mp4"]
    (skipped,) = plan.skipped
    assert skipped.path.name == "b.mp4" and "lengths differ" in skipped.reason


def test_plan_skips_an_output_that_is_not_the_verified_file(lib: Library, tiny_clip: Path) -> None:
    """Review M3: another file of the same length and modified time, as robocopy leaves it."""
    mtime = lib.output("b.mp4").stat().st_mtime_ns
    with lib.output("b.mp4").open("ab") as handle:
        handle.write(b"x")
    os.utime(lib.output("b.mp4"), ns=(mtime, mtime))
    (skipped,) = lib.plan().skipped
    assert "its size changed" in skipped.reason


def test_plan_skips_an_output_without_the_tag(lib: Library) -> None:
    """Even when its size is the recorded one: only clipdump's own file may replace."""
    target = lib.output("b.mp4")
    mtime, plain = target.stat().st_mtime_ns, target.with_name("plain.mp4")
    cmd = ["ffmpeg", "-v", "error", "-i", str(target), "-map", "0", "-c", "copy"]
    subprocess.run([*cmd, "-map_metadata", "-1", str(plain)], check=True)
    plain.replace(target)
    os.utime(target, ns=(mtime, mtime))
    size = target.stat().st_size
    records = [dataclasses.replace(r, output_bytes=size) for r in lib.records()]
    skipped = {s.path.name: s.reason for s in plan_replace(lib.out, records).skipped}
    assert "clipdump's tag" in skipped["b.mp4"]


# --- Relative paths (review H3) ---------------------------------------------------------------


def test_relative_out_survives_changing_folders(
    tmp_path: Path, tiny_clip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compress, replace and restore, each from a different working folder."""
    source = tmp_path / "lib" / "Game" / "a.mp4"
    source.parent.mkdir(parents=True)
    shutil.copy2(tiny_clip, source)
    original = source.read_bytes()
    out = tmp_path / "out"
    folders = [tmp_path / name for name in ("second", "third")]
    for folder in folders:
        folder.mkdir()

    monkeypatch.chdir(tmp_path)
    with Vault.open(default_vault_path("out")) as vault:
        (only,) = run_batch("lib", "out", OPTIONS, vault=vault).results
    assert only.output == (out / "Game" / "a.mp4").resolve()

    monkeypatch.chdir(folders[0])
    with Vault.open(default_vault_path(out)) as vault:
        plan = plan_replace(Path("..", "out"), vault.compressed_outputs())
    assert len(plan.candidates) == 1, plan.skipped
    (replaced,) = confirm_and_replace(plan, confirm=lambda request: request.word)
    assert replaced.ok and replaced.entry is not None
    entry = replaced.entry
    for stored in (entry.original, entry.quarantined, entry.replacement, entry.output):
        assert Path(stored).is_absolute()

    monkeypatch.chdir(folders[1])
    (restored,) = restore(Path("..", "out"), None)
    assert restored.ok, restored.detail
    assert source.read_bytes() == original
    assert (out / "Game" / "a.mp4").is_file()
    assert list(folders[0].iterdir()) == list(folders[1].iterdir()) == []


def test_relative_paths_from_an_older_version_are_refused(
    lib: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # even where the relative path happens to exist
    relative = str(Path("out", "Game", "a.mp4"))
    with Vault.open(default_vault_path(lib.out)) as vault:
        records = [
            dataclasses.replace(r, output_path=relative)
            for r in vault.compressed_outputs()
            if r.source.name == "a.mp4"
        ]
    plan = plan_replace(lib.out, records)
    assert plan.candidates == () and "relative path" in plan.skipped[0].reason

    lib.replace_all()
    entries = [dataclasses.replace(e, output=relative) for e in load_manifest(lib.home)]
    q.save_manifest(lib.home, entries)
    before = snapshot(lib.root)
    results = restore(lib.out, None)
    assert [r.ok for r in results] == [False, False]
    assert all("relative path" in r.detail for r in results)
    assert snapshot(lib.root) == before


# --- The confirmation gate --------------------------------------------------------------------


def test_refuses_without_an_interactive_terminal(
    lib: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    before_lib, before_out = snapshot(lib.root), snapshot(lib.out)
    monkeypatch.setattr(sys, "stdin", FakeStdin(tty=False))
    asked: list[str] = []
    monkeypatch.setattr(builtins, "input", lambda prompt="": asked.append(prompt) or "replace")

    with pytest.raises(ReplaceRefused, match="interactive terminal"):
        confirm_and_replace(
            lib.plan(), confirm=q.terminal_confirmation(input, interactive=q.is_interactive())
        )
    assert asked == []  # not even asked
    assert snapshot(lib.root) == before_lib
    assert snapshot(lib.out) == before_out
    assert not quarantine_root(lib.home).exists()


@pytest.mark.parametrize("answer", ["", "y", "yes", "Replace", "REPLACE", "replace all"])
def test_wrong_answer_changes_nothing(
    lib: Library, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    before_lib, before_out = snapshot(lib.root), snapshot(lib.out)
    fake_terminal(monkeypatch, answer)

    with pytest.raises(ReplaceRefused, match="did not type"):
        confirm_and_replace(
            lib.plan(), confirm=q.terminal_confirmation(input, interactive=q.is_interactive())
        )
    assert snapshot(lib.root) == before_lib
    assert snapshot(lib.out) == before_out
    assert not quarantine_root(lib.home).exists()


ASK_WHO = """
import sys
from pathlib import Path
from clipdump.core.quarantine import is_interactive
Path(sys.argv[1]).write_text(f"{sys.stdin.isatty()} {is_interactive()}")
"""


def test_nul_is_not_a_terminal(tmp_path: Path) -> None:
    """Windows calls NUL a terminal, and scripts and scheduled tasks often have it as input."""
    answer = tmp_path / "answer.txt"
    cmd = [sys.executable, "-c", ASK_WHO, str(answer)]
    subprocess.run(cmd, stdin=subprocess.DEVNULL, check=True)
    isatty, interactive = answer.read_text().split()
    assert interactive == "False"
    if sys.platform == "win32":
        assert isatty == "True"  # the trap this test is about


@pytest.mark.skipif(sys.platform != "win32", reason="Windows consoles")
def test_a_real_console_is_a_terminal(tmp_path: Path) -> None:
    answer = tmp_path / "answer.txt"
    hidden = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=0)
    subprocess.run(
        [sys.executable, "-c", ASK_WHO, str(answer)],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
        startupinfo=hidden,
        check=True,
    )
    assert answer.read_text() == "True True"


def test_end_of_input_counts_as_no(lib: Library) -> None:
    def eof(_prompt: str) -> str:
        raise EOFError

    with pytest.raises(ReplaceRefused):
        confirm_and_replace(lib.plan(), confirm=q.terminal_confirmation(eof, interactive=True))
    assert lib.source().read_bytes() == lib.originals["a.mp4"]


# --- Replacing --------------------------------------------------------------------------------


def test_success_quarantines_originals_and_puts_outputs_in_place(
    lib: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs = {name: lib.output(name).read_bytes() for name in ("a.mp4", "b.mp4")}
    mtime = lib.source().stat().st_mtime_ns
    fake_terminal(monkeypatch, "  replace\n")

    results = confirm_and_replace(
        lib.plan(), confirm=q.terminal_confirmation(input, interactive=q.is_interactive()), now=NOW
    )

    assert all(r.ok for r in results) and len(results) == 2
    for name in ("a.mp4", "b.mp4"):
        assert lib.quarantined(name).read_bytes() == lib.originals[name]  # moved, not deleted
        assert lib.source(name).read_bytes() == outputs[name]  # the output took its place
        assert not lib.output(name).exists()
    assert lib.source().stat().st_mtime_ns == mtime

    entries = load_manifest(lib.home)
    assert [e.state for e in entries] == [State.REPLACED, State.REPLACED]
    assert entries[0].replaced_at == "2026-12-10T12:00:00+00:00"
    assert Path(entries[0].quarantined) == lib.quarantined(entries[0].original.split(os.sep)[-1])


def test_manifest_is_plain_json(lib: Library) -> None:
    lib.replace_all()
    data = json.loads((quarantine_root(lib.home) / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert data["version"] == 1
    entry = data["entries"][0]
    assert {"original", "quarantined", "replacement", "replaced_at"} <= entry.keys()
    assert not list(quarantine_root(lib.home).glob("*.tmp"))  # written atomically


def test_failed_move_rolls_back_that_file(lib: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    real_move = q.move_new
    output_b = lib.output("b.mp4")

    def flaky(source: Path, target: Path) -> None:
        if source == output_b:
            raise PermissionError("file is open in another program")
        real_move(source, target)

    monkeypatch.setattr(q, "move_new", flaky)
    results = {r.path.name: r for r in lib.replace_all()}

    assert results["a.mp4"].ok
    assert not results["b.mp4"].ok
    assert "rolled back" in results["b.mp4"].detail
    # b is exactly as it was: original in place, output where it was, nothing quarantined.
    assert lib.source("b.mp4").read_bytes() == lib.originals["b.mp4"]
    assert output_b.is_file()
    assert not lib.quarantined("b.mp4").exists()
    assert [Path(e.original).name for e in load_manifest(lib.home)] == ["a.mp4"]


def test_quarantine_on_another_drive_is_refused(
    lib: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(q, "_same_volume", lambda a, b: False)
    plan = lib.plan()
    assert plan.candidates == ()
    assert all("different drive" in s.reason for s in plan.skipped)


def test_replaced_file_is_not_offered_again(lib: Library) -> None:
    lib.replace_all()
    assert lib.plan().candidates == ()


# --- Restoring --------------------------------------------------------------------------------


def test_restore_puts_everything_back(lib: Library) -> None:
    outputs = {name: lib.output(name).read_bytes() for name in ("a.mp4", "b.mp4")}
    lib.replace_all()
    results = restore(lib.out, None, now=NOW + timedelta(days=1))

    assert all(r.ok for r in results) and len(results) == 2
    for name in ("a.mp4", "b.mp4"):
        assert lib.source(name).read_bytes() == lib.originals[name]
        assert lib.output(name).read_bytes() == outputs[name]  # moved back where it came from
        assert not lib.quarantined(name).exists()
    assert {e.state for e in load_manifest(lib.home)} == {State.RESTORED}
    assert not [p for p in quarantine_root(lib.home).iterdir() if p.is_dir()]


def test_restore_one_file_by_path(lib: Library) -> None:
    lib.replace_all()
    (result,) = restore(lib.out, [lib.source("b.mp4")])
    assert result.ok
    assert lib.source("b.mp4").read_bytes() == lib.originals["b.mp4"]
    assert lib.quarantined("a.mp4").is_file()  # a stays replaced


def test_restore_never_overwrites_an_occupied_output_path(lib: Library) -> None:
    lib.replace_all()
    lib.output("a.mp4").write_bytes(b"something new")
    (result,) = restore(lib.out, [lib.source("a.mp4")])
    assert not result.ok
    assert "another file is there" in result.detail
    assert lib.output("a.mp4").read_bytes() == b"something new"
    assert lib.quarantined("a.mp4").read_bytes() == lib.originals["a.mp4"]


def test_restore_of_an_unknown_file_says_so(lib: Library, tmp_path: Path) -> None:
    lib.replace_all()
    (result,) = restore(lib.out, [tmp_path / "nope.mp4"])
    assert not result.ok
    assert "not found" in result.detail


# --- Purging ----------------------------------------------------------------------------------


def test_purge_does_nothing_by_default(lib: Library) -> None:
    lib.replace_all(now=NOW - timedelta(days=3650))
    assert load_retention(lib.out) is None
    report = purge(lib.out, now=NOW)
    assert report.retention_days is None
    assert report.results == ()
    assert lib.quarantined("a.mp4").is_file()


def test_purge_respects_the_retention_period(lib: Library) -> None:
    lib.replace_all(now=NOW - timedelta(days=10))
    save_retention(lib.out, 30)
    assert purge(lib.out, now=NOW).results == ()  # 10 days old, 30 to keep
    assert lib.quarantined("a.mp4").is_file()

    report = purge(lib.out, now=NOW + timedelta(days=21))
    assert {r.path.name for r in report.removed} == {"a.mp4", "b.mp4"}
    assert not lib.quarantined("a.mp4").exists()
    assert lib.source("a.mp4").is_file()  # the replacement stays
    assert {e.state for e in load_manifest(lib.home)} == {State.PURGED}


def test_purge_dry_run_deletes_nothing(lib: Library) -> None:
    lib.replace_all(now=NOW - timedelta(days=10))
    save_retention(lib.out, 1)
    report = purge(lib.out, now=NOW, dry_run=True)
    assert len(report.removed) == 2
    assert lib.quarantined("a.mp4").is_file()
    assert {e.state for e in load_manifest(lib.home)} == {State.REPLACED}


def test_purge_keeps_an_original_whose_replacement_is_gone(lib: Library) -> None:
    lib.replace_all(now=NOW - timedelta(days=10))
    save_retention(lib.out, 1)
    lib.source("a.mp4").unlink()  # the user deleted the replacement
    results = {r.path.name: r for r in purge(lib.out, now=NOW).results}
    assert not results["a.mp4"].ok
    assert "replacement is missing" in results["a.mp4"].detail
    assert lib.quarantined("a.mp4").is_file()
    assert results["b.mp4"].ok


def _expired(lib: Library) -> None:
    lib.replace_all(now=NOW - timedelta(days=10))
    save_retention(lib.out, 1)


def _kept(lib: Library, name: str = "a.mp4") -> str:
    """Purge, check that only `name` was kept, and return why."""
    preview = purge(lib.out, now=NOW, dry_run=True)
    results = {r.path.name: r for r in purge(lib.out, now=NOW).results}
    assert {r.path.name for r in preview.removed} == {"a.mp4", "b.mp4"} - {name}
    assert not results[name].ok
    assert lib.quarantined(name).read_bytes() == lib.originals[name]
    states = {Path(e.original).name: e.state for e in load_manifest(lib.home)}
    assert states[name] == State.REPLACED
    assert all(r.ok for other, r in results.items() if other != name)
    return results[name].detail


def test_purge_keeps_an_original_whose_replacement_changed_size(lib: Library) -> None:
    _expired(lib)
    mtime = lib.source().stat().st_mtime_ns
    with lib.source().open("ab") as handle:
        handle.write(b"x")
    os.utime(lib.source(), ns=(mtime, mtime))
    assert "changed since it was put in place" in _kept(lib)


def test_purge_keeps_an_original_whose_replacement_has_another_mtime(lib: Library) -> None:
    _expired(lib)
    mtime = lib.source().stat().st_mtime_ns
    os.utime(lib.source(), ns=(mtime, mtime + 100))
    assert "modified time" in _kept(lib)


def test_purge_keeps_an_original_whose_replacement_is_unreadable(lib: Library) -> None:
    """The same size and mtime, but no longer a video (a disk error, for example)."""
    _expired(lib)
    stat = lib.source().stat()
    lib.source().write_bytes(b"\0" * stat.st_size)
    os.utime(lib.source(), ns=(stat.st_mtime_ns, stat.st_mtime_ns))
    assert "could not be compared" in _kept(lib)


def _stand_in(lib: Library, clip: Path) -> None:
    """Put `clip` where a.mp4's replacement is, with everything the cheap checks look at
    (size in the manifest, modified time) matching, so only the content gives it away."""
    mtime = lib.source().stat().st_mtime_ns
    shutil.copyfile(clip, lib.source())
    os.utime(lib.source(), ns=(mtime, mtime))
    size = lib.source().stat().st_size
    entries = [
        dataclasses.replace(e, replacement_bytes=size) if e.original.endswith("a.mp4") else e
        for e in load_manifest(lib.home)
    ]
    q.save_manifest(lib.home, entries)


def test_purge_keeps_an_original_whose_replacement_has_no_tag(
    lib: Library, tiny_clip: Path
) -> None:
    _expired(lib)
    _stand_in(lib, tiny_clip)  # the same clip, but not made by clipdump
    assert "clipdump's tag" in _kept(lib)


def test_purge_keeps_an_original_whose_replacement_has_another_length(
    lib: Library, tmp_path: Path, make_clip: Callable[..., Path]
) -> None:
    tagged = ["-movflags", "use_metadata_tags", "-metadata", "clipdump=compress 0"]
    longer = make_clip(tmp_path / "l.mp4", duration=2.0, size="160x90", output_args=tagged)
    _expired(lib)
    _stand_in(lib, longer)
    assert "length differs" in _kept(lib)


@pytest.mark.parametrize("sneaky", [False, True])
def test_purge_never_deletes_outside_the_quarantine(
    lib: Library, tmp_path: Path, sneaky: bool
) -> None:
    """A manifest edited by hand (or damaged) must not turn purge into "delete any file"."""
    _expired(lib)
    outside = tmp_path / "elsewhere" / "a.mp4"
    outside.parent.mkdir()
    shutil.copy2(lib.quarantined(), outside)  # valid in every other way
    through = quarantine_root(lib.home) / ".." / ".." / ".." / "elsewhere" / "a.mp4"
    path = through if sneaky else outside
    entries = [
        dataclasses.replace(e, quarantined=str(path)) if e.original.endswith("a.mp4") else e
        for e in load_manifest(lib.home)
    ]
    q.save_manifest(lib.home, entries)
    assert "not inside the quarantine folder" in _kept(lib)
    assert outside.read_bytes() == lib.originals["a.mp4"]


def test_restore_never_purges(lib: Library) -> None:
    """Long past the retention period: asking for an original back must not delete it."""
    _expired(lib)
    (result,) = restore(lib.out, [lib.source("a.mp4")], now=NOW)
    assert result.ok, result.detail
    assert lib.source("a.mp4").read_bytes() == lib.originals["a.mp4"]
    assert lib.quarantined("b.mp4").read_bytes() == lib.originals["b.mp4"]  # not asked for: kept


def test_retention_off_turns_purging_off_again(lib: Library) -> None:
    lib.replace_all(now=NOW - timedelta(days=10))
    save_retention(lib.out, 1)
    save_retention(lib.out, None)
    assert purge(lib.out, now=NOW).results == ()
    assert lib.quarantined("a.mp4").is_file()


def test_purged_original_cannot_be_restored(lib: Library) -> None:
    lib.replace_all(now=NOW - timedelta(days=10))
    save_retention(lib.out, 1)
    purge(lib.out, now=NOW)
    (result,) = restore(lib.out, [lib.source("a.mp4")])
    assert not result.ok
    assert "purged" in result.detail


# --- Interplay with scan and compress ---------------------------------------------------------


def test_quarantine_is_excluded_from_scan(lib: Library) -> None:
    lib.replace_all()
    found = {v.relative.as_posix() for v in scan(lib.root)}
    assert found == {"Game/a.mp4", "Game/b.mp4"}  # nothing from .clipdump-quarantine


def test_replaced_files_are_never_reencoded_by_compress(lib: Library) -> None:
    lib.replace_all()
    assert len(q.replacements([lib.home])) == 2
    with Vault.open(default_vault_path(lib.out)) as vault:
        result = run_batch(lib.root, lib.out, OPTIONS, vault=vault)
    assert {r.status for r in result.results} == {Status.SKIPPED}
    # The manifest check, not the tag check behind it, which would give another reason.
    assert {r.detail for r in result.results} == {"replaced by clipdump (original in quarantine)"}
    assert not lib.output("a.mp4").exists()  # nothing new was written


def test_a_replaced_file_that_lost_its_tag_is_still_not_reencoded(lib: Library) -> None:
    """Remuxed by another tool without metadata: only the manifest still knows the file."""
    lib.replace_all()
    for name in ("a.mp4", "b.mp4"):
        strip_tag(lib.source(name))
    result = run_batch(lib.root, lib.out, OPTIONS)
    assert {r.detail for r in result.results} == {"replaced by clipdump (original in quarantine)"}
    assert not lib.output("a.mp4").exists()


def test_damaged_manifest_stops_compress_and_replace(lib: Library) -> None:
    lib.replace_all()
    (quarantine_root(lib.home) / MANIFEST_NAME).write_text("{broken", encoding="utf-8")
    with pytest.raises(QuarantineError, match="damaged"):
        load_manifest(lib.home)
    from clipdump.core.batch import BatchError

    with pytest.raises(BatchError, match="damaged"):
        run_batch(lib.root, lib.out, OPTIONS)


# --- Confirming a purge (after setting a retention period) ------------------------------------


def _due(lib: Library) -> q.PurgeReport:
    lib.replace_all(now=NOW - timedelta(days=10))
    save_retention(lib.out, 1)
    preview = purge(lib.out, now=NOW, dry_run=True)
    assert len(preview.removed) == 2
    return preview


def test_purge_confirmation_refuses_without_a_terminal(
    lib: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview = _due(lib)
    monkeypatch.setattr(sys, "stdin", FakeStdin(tty=False))
    asked: list[str] = []
    monkeypatch.setattr(builtins, "input", lambda prompt="": asked.append(prompt) or "purge")
    with pytest.raises(PurgeRefused, match="interactive terminal"):
        q.confirm_and_set_retention(
            lib.out,
            1,
            preview,
            confirm=q.terminal_confirmation(input, interactive=q.is_interactive()),
            now=NOW,
        )
    assert asked == []
    assert lib.quarantined("a.mp4").is_file() and lib.quarantined("b.mp4").is_file()


@pytest.mark.parametrize("answer", ["", "y", "Purge", "replace"])
def test_purge_confirmation_wrong_answer_deletes_nothing(lib: Library, answer: str) -> None:
    preview = _due(lib)
    with pytest.raises(PurgeRefused, match="did not type"):
        q.confirm_and_set_retention(
            lib.out,
            1,
            preview,
            confirm=q.terminal_confirmation(lambda _p: answer, interactive=True),
            now=NOW,
        )
    assert lib.quarantined("a.mp4").is_file() and lib.quarantined("b.mp4").is_file()
    assert {e.state for e in load_manifest(lib.home)} == {State.REPLACED}


def test_purge_confirmation_deletes_exactly_what_was_listed(lib: Library) -> None:
    preview = _due(lib)
    shown = q.PurgeReport(preview.retention_days, preview.results[:1], True)  # only one listed
    report = q.confirm_and_set_retention(
        lib.out,
        1,
        shown,
        confirm=q.terminal_confirmation(lambda _p: " purge\n", interactive=True),
        now=NOW,
    )
    assert len(report.removed) == 1
    remaining = [lib.quarantined(n).exists() for n in ("a.mp4", "b.mp4")]
    assert sorted(remaining) == [False, True]


# --- Setting a retention period (asks first; a cancel keeps the previous period) --------------


def _replaced_long_ago(lib: Library, previous: int | None) -> None:
    lib.replace_all(now=NOW - timedelta(days=10))
    save_retention(lib.out, previous)


def test_retention_preview_uses_the_new_period_without_saving_it(lib: Library) -> None:
    _replaced_long_ago(lib, 30)
    preview = q.retention_preview(lib.out, 1, now=NOW)
    assert preview.dry_run and preview.retention_days == 1 and len(preview.removed) == 2
    assert load_retention(lib.out) == 30
    assert lib.quarantined("a.mp4").is_file()


@pytest.mark.parametrize("previous", [None, 30])
@pytest.mark.parametrize("answer", [None, "", "yes", "replace"])
def test_a_refused_retention_keeps_the_previous_period(
    lib: Library, previous: int | None, answer: str | None
) -> None:
    _replaced_long_ago(lib, previous)
    preview = q.retention_preview(lib.out, 1, now=NOW)
    with pytest.raises(PurgeRefused):
        q.confirm_and_set_retention(lib.out, 1, preview, confirm=lambda _r: answer, now=NOW)
    assert load_retention(lib.out) == previous
    assert lib.quarantined("a.mp4").is_file() and lib.quarantined("b.mp4").is_file()
    assert purge(lib.out, now=NOW).removed == ()  # nothing became due through the back door


def test_retention_without_a_callback_is_refused_and_kept(lib: Library) -> None:
    _replaced_long_ago(lib, None)
    preview = q.retention_preview(lib.out, 1, now=NOW)
    with pytest.raises(PurgeRefused, match="no way to ask"):
        q.confirm_and_set_retention(lib.out, 1, preview, confirm=None, now=NOW)
    assert load_retention(lib.out) is None


def test_a_confirmed_retention_saves_and_purges_what_was_shown(lib: Library) -> None:
    _replaced_long_ago(lib, None)
    preview = q.retention_preview(lib.out, 1, now=NOW)
    asked: list[q.ConfirmRequest] = []
    report = q.confirm_and_set_retention(
        lib.out, 1, preview, confirm=lambda r: asked.append(r) or "purge", now=NOW
    )
    assert [r.action for r in asked] == ["purge"] and asked[0].files == 2
    assert load_retention(lib.out) == 1
    assert len(report.removed) == 2 and not report.dry_run
    assert not lib.quarantined("a.mp4").exists()


def test_a_retention_that_makes_nothing_due_is_saved_without_asking(lib: Library) -> None:
    _replaced_long_ago(lib, None)
    preview = q.retention_preview(lib.out, 30, now=NOW)
    asked: list[q.ConfirmRequest] = []
    report = q.confirm_and_set_retention(
        lib.out, 30, preview, confirm=lambda r: asked.append(r) or None, now=NOW
    )
    assert asked == [] and report.results == ()
    assert load_retention(lib.out) == 30


# --- The confirmation callback (invariant 7, shared by the CLI and the GUI) --------------------


def test_replace_refuses_without_a_confirmation_callback(lib: Library) -> None:
    before_lib, before_out = snapshot(lib.root), snapshot(lib.out)
    with pytest.raises(ReplaceRefused, match="no way to ask"):
        confirm_and_replace(lib.plan(), confirm=None)
    assert snapshot(lib.root) == before_lib
    assert snapshot(lib.out) == before_out
    assert not quarantine_root(lib.home).exists()


def test_purge_refuses_without_a_confirmation_callback(lib: Library) -> None:
    preview = _due(lib)
    with pytest.raises(PurgeRefused, match="no way to ask"):
        q.confirm_and_set_retention(lib.out, 1, preview, confirm=None, now=NOW)
    assert lib.quarantined("a.mp4").is_file() and lib.quarantined("b.mp4").is_file()


def test_the_callback_is_shown_counts_and_sizes_and_must_return_the_word(lib: Library) -> None:
    plan = lib.plan()
    requests: list[q.ConfirmRequest] = []

    def dialog(request: q.ConfirmRequest) -> str | None:
        requests.append(request)
        return None  # the user pressed Cancel

    with pytest.raises(ReplaceRefused, match="did not type"):
        confirm_and_replace(plan, confirm=dialog)
    (request,) = requests
    assert (request.action, request.word, request.files) == ("replace", "replace", 2)
    assert request.total_bytes == plan.source_bytes
    assert request.freed_bytes == plan.freed_bytes
    assert lib.source().read_bytes() == lib.originals["a.mp4"]

    # Asked again on the next call: no answer is remembered.
    with pytest.raises(ReplaceRefused):
        confirm_and_replace(plan, confirm=dialog)
    assert len(requests) == 2


def test_the_core_not_the_client_checks_the_word(lib: Library) -> None:
    """A client that 'confirms' with anything but the exact word gets nowhere."""
    with pytest.raises(ReplaceRefused):
        confirm_and_replace(lib.plan(), confirm=lambda _request: "yes")
    results = confirm_and_replace(lib.plan(), confirm=lambda request: request.word, now=NOW)
    assert len(results) == 2 and all(r.ok for r in results)


def test_purge_request_counts_the_files_and_space(lib: Library) -> None:
    preview = _due(lib)
    seen: list[q.ConfirmRequest] = []

    def dialog(request: q.ConfirmRequest) -> str | None:
        seen.append(request)
        return None

    with pytest.raises(PurgeRefused):
        q.confirm_and_set_retention(lib.out, 1, preview, confirm=dialog, now=NOW)
    (request,) = seen
    assert (request.action, request.word, request.files) == ("purge", "purge", 2)
    expected = sum(r.entry.original_bytes for r in preview.removed if r.entry is not None)
    assert request.total_bytes == request.freed_bytes == expected
    assert lib.quarantined("a.mp4").is_file() and lib.quarantined("b.mp4").is_file()


# --- One quarantine per game folder ------------------------------------------------------------


class TwoGames(Library):
    """lib/Game/a.mp4 + b.mp4 and lib/Other/c.mp4, all compressed."""

    def __init__(self, tmp_path: Path, clip: Path) -> None:
        super().__init__(tmp_path, clip)
        self.other = self.root / "Other"
        self.other.mkdir()
        shutil.copy2(clip, self.other / "c.mp4")
        with Vault.open(default_vault_path(self.out)) as vault:
            run_batch(self.root, self.out, OPTIONS, vault=vault, kind=Kind.COLLECTION)


@pytest.fixture
def two(tmp_path: Path, tiny_clip: Path) -> TwoGames:
    return TwoGames(tmp_path, tiny_clip)


def test_one_confirmation_covers_every_game_and_each_keeps_its_own_originals(
    two: TwoGames,
) -> None:
    asked: list[q.ConfirmRequest] = []
    plan = two.plan()
    results = confirm_and_replace(plan, confirm=lambda r: asked.append(r) or r.word, now=NOW)
    assert len(asked) == 1 and asked[0].files == 3 and all(r.ok for r in results)
    assert two.quarantined("a.mp4").is_file() and two.quarantined("b.mp4").is_file()
    assert (quarantine_root(two.other) / "c.mp4").is_file()
    assert len(load_manifest(two.home)) == 2 and len(load_manifest(two.other)) == 1
    assert not quarantine_root(two.root).exists()  # nothing in the folder above
    assert len(q.load_entries(two.out)) == 3

    assert all(r.ok for r in restore(two.out, None))
    assert (two.other / "c.mp4").read_bytes() == two.originals["a.mp4"]


def test_a_plan_can_be_limited_to_some_games(two: TwoGames) -> None:
    plan = plan_replace(two.out, two.records(), games=["other"])
    assert [c.source.name for c in plan.candidates] == ["c.mp4"]


def test_a_damaged_manifest_of_one_game_stops_the_whole_replace(two: TwoGames) -> None:
    plan = two.plan()
    quarantine_root(two.other).mkdir()
    (quarantine_root(two.other) / MANIFEST_NAME).write_text("{broken", encoding="utf-8")
    before = snapshot(two.home)
    with pytest.raises(QuarantineError, match="damaged"):
        confirm_and_replace(plan, confirm=lambda r: r.word)
    after = {k: v for k, v in snapshot(two.home).items() if not k.startswith(".clipdump")}
    assert after == before


def test_purge_only_deletes_what_its_own_output_folder_replaced(
    lib: Library, tmp_path: Path
) -> None:
    """A second output folder for the same game, with a much shorter period."""
    lib.replace_all(now=NOW - timedelta(days=10))
    other = tmp_path / "other out"
    save_layout(dataclasses.replace(load_layout(lib.out), out_dir=other.resolve()))
    save_retention(other, 1)
    assert q.retention_preview(other, 1, now=NOW).results == ()
    assert purge(other, now=NOW).results == ()
    assert lib.quarantined("a.mp4").is_file() and lib.quarantined("b.mp4").is_file()
    assert restore(other, None) == []  # nor does "all" mean another folder's originals
    save_retention(lib.out, 1)
    assert len(purge(lib.out, now=NOW).removed) == 2


def quarantine_from_0_4(lib: Library) -> None:
    """Move the originals to where 0.4 kept them: one quarantine in the library root."""
    old = quarantine_root(lib.root)
    (old / "Game").mkdir(parents=True)
    entries = []
    for e in load_manifest(lib.home):
        target = old / "Game" / Path(e.quarantined).name
        Path(e.quarantined).rename(target)
        entries.append(dataclasses.replace(e, quarantined=str(target)))
    q.save_manifest(lib.root, entries)
    shutil.rmtree(quarantine_root(lib.home))


def test_a_quarantine_from_0_4_in_the_folder_above_still_works(lib: Library) -> None:
    """Its originals were kept in <library root>/.clipdump-quarantine/<game>/..."""
    lib.replace_all(now=NOW - timedelta(days=10))
    quarantine_from_0_4(lib)

    result = run_batch(None, lib.out, OPTIONS)
    assert {r.detail for r in result.results} == {"replaced by clipdump (original in quarantine)"}
    save_retention(lib.out, 1)
    assert len(purge(lib.out, now=NOW, dry_run=True).removed) == 2
    assert all(r.ok for r in restore(lib.out, None))
    assert lib.source("a.mp4").read_bytes() == lib.originals["a.mp4"]


def test_restore_puts_the_copy_where_it_belongs_today(lib: Library) -> None:
    """The game got another output name after the replace: the copy must count as done there."""
    lib.replace_all()
    recorded = load_layout(lib.out)
    save_layout(recorded.with_name(lib.home.resolve(), "Renamed"))
    assert all(r.ok for r in restore(lib.out, None))
    assert not lib.output("a.mp4").exists()
    assert run_batch(None, lib.out, OPTIONS).count(Status.RESUMED) == 2


def test_a_source_folder_taken_off_the_list_keeps_its_originals_restorable(lib: Library) -> None:
    lib.replace_all()
    layout = load_layout(lib.out).without_source(lib.root.resolve())
    save_layout(layout)
    assert layout.sources == ()
    assert len(q.load_entries(lib.out)) == 2
    assert all(r.ok for r in restore(lib.out, None))
    assert lib.source("a.mp4").read_bytes() == lib.originals["a.mp4"]
    assert lib.output("a.mp4").is_file()


def test_originals_kept_in_a_collection_stay_known_after_it_is_taken_off_the_list(
    lib: Library,
) -> None:
    """0.4 kept them in the library root, which is no game: only `old_homes` remembers it."""
    lib.replace_all()
    quarantine_from_0_4(lib)
    root = lib.root.resolve()
    layout = load_layout(lib.out).without_source(root)
    assert layout.old_homes == (root,)
    save_layout(layout)
    assert load_layout(lib.out).quarantine_homes() == [root]
    assert all(r.ok for r in restore(lib.out, None))
    assert lib.source("a.mp4").read_bytes() == lib.originals["a.mp4"]


def strip_tag(video: Path) -> None:
    """Remux without metadata, as another tool might: only the manifest still knows the file."""
    stripped = video.with_name("stripped.mp4")
    cmd = ["ffmpeg", "-v", "error", "-i", str(video), "-map", "0", "-c", "copy"]
    subprocess.run([*cmd, "-map_metadata", "-1", str(stripped)], check=True)
    stripped.replace(video)
    assert OUTPUT_TAG not in probe(video).tags


def test_compress_knows_the_replaced_files_of_every_game(two: TwoGames) -> None:
    two.replace_all()
    videos = (two.source("a.mp4"), two.source("b.mp4"), two.other / "c.mp4")
    for video in videos:
        strip_tag(video)
    result = run_batch(None, two.out, OPTIONS)
    assert len(result.results) == 3
    assert {r.detail for r in result.results} == {"replaced by clipdump (original in quarantine)"}


@pytest.mark.parametrize(
    ("state", "counts"),
    [(State.PENDING, True), (State.REPLACED, True), (State.PURGED, True), (State.RESTORED, False)],
)
def test_which_replacements_are_never_compressed_again(
    lib: Library, state: State, counts: bool
) -> None:
    """Deleting the original does not make its replacement a source, nor does a crash halfway."""
    lib.replace_all()
    entries = [dataclasses.replace(e, state=state) for e in load_manifest(lib.home)]
    q.save_manifest(lib.home, entries)
    assert len(q.replacements([lib.home])) == (2 if counts else 0)


def test_a_run_records_the_names_it_writes_under(tmp_path: Path, tiny_clip: Path) -> None:
    """Also for folders that were listed before (the app lists them first, then compresses), so
    that no game added later can get the name."""
    game, out = (tmp_path / "Captures" / "Game").resolve(), (tmp_path / "out").resolve()
    game.mkdir(parents=True)
    shutil.copy2(tiny_clip, game / "a.mp4")
    save_layout(load_layout(out).with_source(game, Kind.GAME))
    run_batch(None, out, OPTIONS)
    assert [(g.folder, g.output) for g in load_layout(out).games] == [(game, "Game")]


def test_when_an_original_will_be_deleted(lib: Library, tmp_path: Path) -> None:
    lib.replace_all(now=NOW)
    entry = load_manifest(lib.home)[0]
    assert q.deletion_time(entry, lib.out, 30) == NOW + timedelta(days=30)
    assert q.deletion_time(entry, lib.out, None) is None
    assert q.deletion_time(entry, tmp_path / "other out", 30) is None  # not its originals
    restored = dataclasses.replace(entry, state=State.RESTORED)
    assert q.deletion_time(restored, lib.out, 30) is None


def test_an_interrupted_edit_deletes_no_original_that_is_due(lib: Library) -> None:
    """Unlike a 0.4 folder, this one has a period on record in `sources.json`."""
    _replaced_long_ago(lib, 1)
    journal_path(lib.out).write_text("{}", encoding="utf-8")
    assert purge(lib.out, now=NOW).results == ()
    assert lib.quarantined("a.mp4").is_file() and lib.quarantined("b.mp4").is_file()
    journal_path(lib.out).unlink()
    assert len(purge(lib.out, now=NOW).removed) == 2  # they were due


# --- Guards that only matter when something changed after the fact ----------------------------


def take_the_name_away(lib: Library, tmp_path: Path) -> None:
    """The user gave the name Game to another folder, and this one's name is not on record."""
    rival = tmp_path / "other" / "Recordings"
    rival.mkdir(parents=True)
    shutil.copy2(lib.source(), rival / "z.mp4")
    layout = load_layout(lib.out)
    sources = (Source(rival.resolve(), Kind.GAME), *layout.sources)
    games = (Game(rival.resolve(), "Game"),)
    save_layout(dataclasses.replace(layout, sources=sources, games=games))


def test_a_game_without_a_name_of_its_own_is_not_replaced(lib: Library, tmp_path: Path) -> None:
    take_the_name_away(lib, tmp_path)
    plan = lib.plan()
    assert plan.candidates == ()
    assert all("no name of its own" in s.reason for s in plan.skipped)


def test_restore_keeps_the_recorded_place_of_a_game_without_a_name(
    lib: Library, tmp_path: Path
) -> None:
    lib.replace_all()
    before = lib.out / "Before" / "a.mp4"  # where this copy came from, under an earlier name
    entries = load_manifest(lib.home)
    q.save_manifest(
        lib.home,
        [
            dataclasses.replace(e, output=str(before)) if e.original.endswith("a.mp4") else e
            for e in entries
        ],
    )
    take_the_name_away(lib, tmp_path)
    restore(lib.out, [lib.source()])
    assert before.is_file() and not lib.output().exists()


@pytest.mark.parametrize("changed", ["original", "output"])
def test_a_file_that_changed_after_the_plan_is_not_moved(lib: Library, changed: str) -> None:
    plan = lib.plan()
    path = lib.source() if changed == "original" else lib.output()
    with path.open("ab") as handle:
        handle.write(b"more")
    results = confirm_and_replace(plan, confirm=lambda _request: "replace", now=NOW)
    (refused,) = [r for r in results if not r.ok]
    assert f"the {changed} changed since the plan" in refused.detail
    assert lib.source().is_file() and lib.output().is_file() and not lib.quarantined().exists()


def test_the_manifest_is_written_before_the_original_moves(
    lib: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_record: list[bool] = []
    move = q.move_new

    def watched(old: Path, new: Path) -> None:
        if old.parent == lib.home:
            on_record.append(any(e.original == str(old) for e in load_manifest(lib.home)))
        move(old, new)

    monkeypatch.setattr(q, "move_new", watched)
    lib.replace_all()
    assert on_record == [True, True]


def test_plan_skips_an_output_that_is_not_smaller(lib: Library) -> None:
    stat = lib.output().stat()
    with lib.output().open("ab") as handle:
        handle.write(bytes(lib.source().stat().st_size))
    os.utime(lib.output(), ns=(stat.st_atime_ns, stat.st_mtime_ns))
    records = [dataclasses.replace(r, output_bytes=None) for r in lib.records()]
    (skipped,) = plan_replace(lib.out, records).skipped
    assert skipped.reason == "the output is not smaller"


def test_plan_skips_an_original_whose_quarantine_place_is_taken(lib: Library) -> None:
    lib.quarantined().parent.mkdir(parents=True)
    lib.quarantined().write_bytes(b"an earlier original")
    (skipped,) = lib.plan().skipped
    assert "already exists in the quarantine" in skipped.reason


def test_plan_skips_a_clip_whose_new_name_is_taken(tmp_path: Path, tiny_clip: Path) -> None:
    """c.avi becomes c.mkv; a c.mkv that turned up meanwhile is in the way."""
    home = tmp_path / "lib" / "Game"
    home.mkdir(parents=True)
    shutil.copy2(tiny_clip, home / "c.avi")
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:
        run_batch(tmp_path / "lib", out, OPTIONS, vault=vault)
        records = vault.compressed_outputs()
    (home / "c.mkv").write_bytes(b"something else")
    plan = plan_replace(out, records)
    assert plan.candidates == ()
    assert "c.mkv already exists" in plan.skipped[0].reason


def test_restore_leaves_a_file_that_is_no_longer_the_replacement(lib: Library) -> None:
    lib.replace_all()
    lib.source().write_bytes(b"a new recording under the old name")
    restore(lib.out, [lib.source()])
    assert lib.source().read_bytes() == b"a new recording under the old name"
    assert lib.quarantined().is_file()


def test_typing_purge_deletes_only_what_was_shown(lib: Library) -> None:
    """An original replaced while the question was open was never on the list."""
    only_a = [r for r in lib.records() if r.source.name == "a.mp4"]
    confirm_and_replace(plan_replace(lib.out, only_a), confirm=lambda _r: "replace", now=NOW)
    later = NOW + timedelta(days=2)
    preview = q.retention_preview(lib.out, 1, now=later)
    assert len(preview.removed) == 1
    confirm_and_replace(lib.plan(), confirm=lambda _r: "replace", now=NOW)
    q.confirm_and_set_retention(lib.out, 1, preview, confirm=lambda _r: "purge", now=later)
    assert not lib.quarantined("a.mp4").exists()
    assert lib.quarantined("b.mp4").is_file()
