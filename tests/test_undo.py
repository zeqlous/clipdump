"""Tests for clipdump.core.undo (invariant 14), all inside tmp_path.

No video is encoded: a "compressed copy" is the original remuxed without its sound, carrying
compress's tag and the original's modified time, which is all that undo (and replace) look at.
The Recycle Bin is a folder, except in one test (marker `recycle_bin`, on request).
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from clipdump import cli
from clipdump.core import migrate, recycle
from clipdump.core import quarantine as q
from clipdump.core import undo as u
from clipdump.core.outputs import OUTPUT_TAG
from clipdump.core.paths import path_key
from clipdump.core.sources import Kind, Source, load_layout, save_layout, undo_journal_path
from clipdump.core.vault import CompressedOutput, Fingerprint, Vault, default_vault_path

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
STAMP = 1_790_000_000


def _remux(source: Path, target: Path, *args: str, tag: str | None = "compress 0.6") -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    marked = ["-metadata", f"{OUTPUT_TAG}={tag}"] if tag else []
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-i", str(source), *args, "-c", "copy",
         *marked, "-movflags", "use_metadata_tags", str(target)],
        check=True,
    )  # fmt: skip
    os.utime(target, (STAMP, STAMP))
    return target


@pytest.fixture(scope="module")
def masters(
    tmp_path_factory: pytest.TempPathFactory, make_clip: Callable[..., Path]
) -> tuple[Path, Path]:
    """(original, its copy): 1 s, the copy smaller because it has no sound."""
    folder = tmp_path_factory.mktemp("undo")
    original = make_clip(folder / "original.mp4", duration=1.0, size="160x90", audio_tracks=2)
    os.utime(original, (STAMP, STAMP))
    return original, _remux(original, folder / "copy.mp4", "-map", "0:v")


class Bin:
    """Stands in for the Recycle Bin: a folder."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.names: list[str] = []
        self.missing = ""  # why there is no bin, if a test says so

    def problem(self, path: Path, size: int) -> str:
        return self.missing

    def send(self, path: Path) -> None:
        self.folder.mkdir(exist_ok=True)
        os.rename(path, self.folder / f"{len(self.names)}-{path.name}")
        self.names.append(path.name)


@pytest.fixture(autouse=True)
def fake_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bin:
    bin_ = Bin(tmp_path / "bin")
    monkeypatch.setattr(recycle, "bin_problem", bin_.problem)
    monkeypatch.setattr(recycle, "send_to_bin", bin_.send)
    return bin_


class Library:
    """lib/Game/a.mp4 + b.mp4 and lib/Other/c.mp4, each with a copy in out/."""

    def __init__(self, tmp_path: Path, masters: tuple[Path, Path]) -> None:
        self.original, self.copy = masters
        self.root = tmp_path / "lib"
        self.out = tmp_path / "out"
        for name in ("Game/a.mp4", "Game/b.mp4", "Other/c.mp4"):
            self.add(name)
        save_layout(
            load_layout(self.out).with_source(self.root, Kind.COLLECTION)
        )  # fmt: skip
        self.bytes = {p: p.read_bytes() for p in self.root.rglob("*.mp4")}

    def add(self, name: str) -> None:
        self.source(name).parent.mkdir(parents=True, exist_ok=True)
        self.output(name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.original, self.source(name))
        shutil.copy2(self.copy, self.output(name))

    def source(self, name: str = "Game/a.mp4") -> Path:
        return self.root / name

    def output(self, name: str = "Game/a.mp4") -> Path:
        return self.out / name

    def held(self, name: str = "Game/a.mp4") -> Path:
        game, inside = name.split("/", 1)
        return q.quarantine_root(self.root / game) / inside

    def replace(self, *names: str) -> None:
        records = []
        for name in names or ("Game/a.mp4",):
            source, output = self.source(name), self.output(name)
            stat = source.stat()
            fp = Fingerprint(path_key(source), stat.st_size, stat.st_mtime_ns)
            records.append(CompressedOutput(fp, source, str(output), output.stat().st_size))
        results = q.confirm_and_replace(
            q.plan_replace(self.out, records), confirm=lambda _: "replace", now=NOW
        )
        assert [r.ok for r in results] == [True] * len(records), results

    def undo(
        self, *names: str, confirm: u.Confirm = lambda _: True, **kw: object
    ) -> list[q.MoveResult]:
        plan = u.plan_undo(self.out, [self.source(n) for n in names or ("Game/a.mp4",)])
        return u.undo(plan, confirm=confirm, **kw)  # type: ignore[arg-type]

    def original_in_place(self, name: str = "Game/a.mp4") -> bool:
        source = self.source(name)
        return source.is_file() and source.read_bytes() == self.bytes[source]


@pytest.fixture
def lib(tmp_path: Path, masters: tuple[Path, Path]) -> Library:
    return Library(tmp_path, masters)


def skip_reasons(lib: Library, *names: str) -> str:
    plan = u.plan_undo(lib.out, [lib.source(n) for n in names or ("Game/a.mp4",)])
    assert not plan.items
    return " ".join(s.reason for s in plan.skipped)


# --- Every state -------------------------------------------------------------------------------


def test_compressed_only_the_copy_is_removed(lib: Library, fake_bin: Bin) -> None:
    before = lib.source().stat()
    [result] = lib.undo()
    assert result.ok and "Recycle Bin" in result.detail
    assert not lib.output().exists() and fake_bin.names == ["a.mp4"]
    assert lib.original_in_place()
    assert lib.source().stat().st_mtime_ns == before.st_mtime_ns
    assert lib.output("Game/b.mp4").exists()
    assert not undo_journal_path(lib.out).exists()


def test_replaced_original_comes_back_and_the_copy_goes(lib: Library, fake_bin: Bin) -> None:
    lib.replace()
    [result] = lib.undo()
    assert result.ok, result
    assert lib.original_in_place() and not lib.held().exists()
    assert not lib.output().exists() and fake_bin.names == ["a.mp4"]
    assert [e.state for e in q.load_entries(lib.out)] == [q.State.RESTORED]


def test_the_copy_is_removed_only_after_the_original_is_back(
    lib: Library, fake_bin: Bin, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib.replace()
    seen: list[bool] = []

    def send(path: Path) -> None:
        seen.append(lib.original_in_place())
        fake_bin.send(path)

    monkeypatch.setattr(recycle, "send_to_bin", send)
    lib.undo()
    assert seen == [True]


def test_replaced_with_another_extension(lib: Library, fake_bin: Bin) -> None:
    source = lib.root / "Game" / "d.ts"
    _remux(lib.original, source, "-map", "0", tag=None)
    copy = _remux(source, lib.out / "Game" / "d.mkv", "-map", "0:v")
    lib.bytes[source] = source.read_bytes()
    stat = source.stat()
    record = CompressedOutput(
        Fingerprint(path_key(source), stat.st_size, stat.st_mtime_ns),
        source,
        str(copy),
        copy.stat().st_size,
    )
    q.confirm_and_replace(q.plan_replace(lib.out, [record]), confirm=lambda _: "replace")
    assert not source.exists() and source.with_suffix(".mkv").exists()
    # Named by the replacement's path, which is what the user sees in the folder.
    plan = u.plan_undo(lib.out, [source.with_suffix(".mkv")])
    assert [r.ok for r in u.undo(plan, confirm=lambda _: True)] == [True]
    assert source.read_bytes() == lib.bytes[source]
    assert not source.with_suffix(".mkv").exists() and not copy.exists()


@pytest.mark.parametrize("moved", [False, True])
def test_a_replace_that_was_cut_short(lib: Library, fake_bin: Bin, moved: bool) -> None:
    lib.replace()
    [entry] = q.load_manifest(lib.source().parent)
    os.rename(lib.source(), lib.output())  # the copy did not move yet
    if not moved:  # nor did the original
        os.rename(lib.held(), lib.source())
    q.save_manifest(lib.source().parent, [q.Entry(**{**q.asdict(entry), "state": q.State.PENDING})])
    [result] = lib.undo()
    assert result.ok, result
    assert lib.original_in_place() and not lib.output().exists()


def test_restored_earlier_counts_as_compressed(lib: Library) -> None:
    lib.replace()
    q.restore(lib.out, [lib.source()])
    assert [r.ok for r in lib.undo()] == [True]
    assert lib.original_in_place() and not lib.output().exists()


def test_purged_original_keeps_the_copy(lib: Library) -> None:
    lib.replace()
    q.save_retention(lib.out, 0)
    assert q.purge(lib.out, now=datetime(2027, 1, 1, tzinfo=UTC)).removed
    assert "was deleted from quarantine" in skip_reasons(lib)
    assert lib.source().exists()


def test_not_compressed_is_said_for_a_named_file_only(lib: Library) -> None:
    lib.output().unlink()
    assert "no compressed copy" in skip_reasons(lib)
    plan = u.plan_undo(lib.out, games=["Game"])
    assert [i.original.name for i in plan.items] == ["b.mp4"] and not plan.skipped


def test_a_missing_original_keeps_the_copy(lib: Library) -> None:
    lib.source().unlink()
    assert "only file left" in skip_reasons(lib)
    assert lib.output().exists()


def test_a_missing_quarantined_original_keeps_the_copy(lib: Library) -> None:
    lib.replace()
    lib.held().unlink()
    assert "only file left" in skip_reasons(lib)
    assert lib.source().exists()  # the copy, in the original's place


@pytest.mark.parametrize("what", ["untagged", "trim", "other time", "another length"])
def test_a_file_that_is_not_the_copy_is_kept(
    lib: Library, what: str, tmp_path: Path, make_clip: Callable[..., Path]
) -> None:
    out = lib.output()
    if what == "untagged":
        _remux(lib.original, out, "-map", "0:v", tag=None)
    elif what == "trim":
        _remux(lib.original, out, "-map", "0:v", tag="trim 0.6")
    elif what == "other time":
        os.utime(out, (STAMP + 100, STAMP + 100))
    else:
        longer = make_clip(tmp_path / "long.mp4", duration=2.0, size="160x90")
        _remux(longer, out)
    skip_reasons(lib)
    assert out.exists()


def test_a_replacement_changed_since_stops_the_undo(lib: Library) -> None:
    lib.replace()
    with lib.source().open("ab") as handle:
        handle.write(b"edited")
    [result] = lib.undo()
    assert not result.ok
    assert lib.held().read_bytes() == lib.bytes[lib.source()]
    assert lib.source().exists()


def test_a_replaced_clip_whose_copy_was_deleted_gets_its_original_back(
    lib: Library, fake_bin: Bin
) -> None:
    lib.replace()
    lib.source().unlink()
    [result] = lib.undo()
    assert result.ok and lib.original_in_place() and not fake_bin.names


def test_a_whole_game(lib: Library, fake_bin: Bin) -> None:
    lib.replace("Game/a.mp4")
    plan = u.plan_undo(lib.out, games=["game"])
    assert sorted(i.original.name for i in plan.items) == ["a.mp4", "b.mp4"]
    assert plan.replaced == 1 and plan.copy_bytes > 0
    assert all(r.ok for r in u.undo(plan, confirm=lambda _: True))
    assert lib.output("Other/c.mp4").exists()
    assert not (lib.out / "Game").exists()  # the emptied folder is tidied away
    assert lib.original_in_place() and lib.original_in_place("Game/b.mp4")


def test_nothing_happens_without_a_yes(lib: Library) -> None:
    lib.replace()
    plan = u.plan_undo(lib.out, [lib.source()])
    for confirm in (None, lambda _: False):
        with pytest.raises(u.UndoRefused):
            u.undo(plan, confirm=confirm)
    assert lib.held().exists() and not undo_journal_path(lib.out).exists()


# --- Checked again right before the removal ----------------------------------------------------


def test_an_original_changed_after_the_question_keeps_the_copy(lib: Library) -> None:
    def change(_plan: u.UndoPlan) -> bool:
        lib.source().write_bytes(b"new")
        return True

    [result] = lib.undo(confirm=change)
    assert not result.ok and lib.output().exists()


def test_an_original_gone_after_the_question_keeps_the_copy(lib: Library) -> None:
    def remove(_plan: u.UndoPlan) -> bool:
        lib.source().unlink()
        return True

    [result] = lib.undo(confirm=remove)
    assert not result.ok and lib.output().exists()


def test_a_copy_changed_after_the_question_is_kept(lib: Library) -> None:
    def change(_plan: u.UndoPlan) -> bool:
        lib.output().write_bytes(b"something else")
        return True

    [result] = lib.undo(confirm=change)
    assert not result.ok and lib.output().read_bytes() == b"something else"


def test_only_files_inside_the_output_folder_are_removed(lib: Library, tmp_path: Path) -> None:
    other = tmp_path / "elsewhere.mp4"
    shutil.copy2(lib.copy, other)
    stat, original = other.stat(), lib.source().stat()
    item = u.UndoItem(
        lib.source(), other, stat.st_size, stat.st_mtime_ns, original.st_size, original.st_mtime_ns
    )
    ok, detail = u._remove_copy(item, other, lib.out)
    assert not ok and "output folder" in detail and other.exists()


def test_the_original_itself_is_never_removed(lib: Library) -> None:
    lib.output().unlink()
    os.link(lib.source(), lib.output())
    stat = lib.source().stat()
    item = u.UndoItem(
        lib.source(), lib.output(), stat.st_size, stat.st_mtime_ns, stat.st_size, stat.st_mtime_ns
    )
    ok, detail = u._remove_copy(item, lib.output(), lib.out)
    assert not ok and "original itself" in detail and lib.output().exists()


# --- No Recycle Bin ----------------------------------------------------------------------------


@pytest.mark.parametrize("second", [None, lambda _: False])
def test_no_bin_and_no_second_yes_changes_nothing(
    lib: Library, fake_bin: Bin, second: u.ConfirmPermanent | None
) -> None:
    lib.replace()
    fake_bin.missing = "its drive has no Recycle Bin"
    [result] = lib.undo(confirm_permanent=second)
    assert not result.ok and "Recycle Bin" in result.detail
    assert lib.held().exists() and lib.source().exists()
    assert [e.state for e in q.load_entries(lib.out)] == [q.State.REPLACED]


def test_no_bin_deletes_permanently_after_a_second_yes(lib: Library, fake_bin: Bin) -> None:
    fake_bin.missing = "its drive has no Recycle Bin"
    asked: list[Sequence[u.UndoItem]] = []

    def yes(items: Sequence[u.UndoItem]) -> bool:
        asked.append(items)
        assert lib.output().exists()  # asked before anything happens
        return True

    [result] = lib.undo(confirm_permanent=yes)
    assert result.ok and "permanently" in result.detail
    assert not lib.output().exists() and not fake_bin.names and len(asked) == 1


def test_a_bin_that_disappears_after_the_question_keeps_the_copy(
    lib: Library, fake_bin: Bin
) -> None:
    def vanish(_plan: u.UndoPlan) -> bool:
        fake_bin.missing = "the Recycle Bin is switched off"
        return True

    [result] = lib.undo(confirm=vanish)
    assert not result.ok and lib.output().exists()


# --- Crashes -----------------------------------------------------------------------------------


class Crash(BaseException):
    pass


def crash_after(monkeypatch: pytest.MonkeyPatch, step: int) -> list[int]:
    """Raise Crash right after the `step`-th thing that changes the disk."""
    done = [0]

    def wrap(owner: object, name: str) -> None:
        real = getattr(owner, name)

        def call(*args: object) -> object:
            result = real(*args)
            done[0] += 1
            if done[0] == step:
                raise Crash
            return result

        monkeypatch.setattr(owner, name, call)

    wrap(u, "write_json_atomically")  # the journal
    wrap(q, "move_new")  # copy out of the way, original back
    wrap(u, "save_manifest")
    wrap(recycle, "send_to_bin")
    return done


CLIPS = ("Game/a.mp4", "Game/b.mp4")  # one replaced, one compressed
STEPS = 7  # journal; 2 moves, manifest, bin for the first clip; bin for the second; and none


def _interrupt(lib: Library, monkeypatch: pytest.MonkeyPatch, step: int) -> bool:
    lib.replace("Game/a.mp4")
    with monkeypatch.context() as patch:
        crash_after(patch, step)
        try:
            lib.undo(*CLIPS)
        except Crash:
            return True
    return False


def _never_neither(lib: Library, fake_bin: Bin) -> None:
    for name in CLIPS:
        source = lib.source(name)
        held = lib.held(name)
        assert lib.original_in_place(name) or held.read_bytes() == lib.bytes[source]
        if not lib.output(name).exists() and name == "Game/b.mp4":
            assert lib.original_in_place(name)


@pytest.mark.parametrize("step", range(1, STEPS))
def test_crash_after_every_step_then_resume(
    lib: Library, monkeypatch: pytest.MonkeyPatch, fake_bin: Bin, step: int
) -> None:
    assert _interrupt(lib, monkeypatch, step)
    _never_neither(lib, fake_bin)
    with pytest.raises(u.UndoError, match="not finished"):
        u.plan_undo(lib.out, [lib.source()])
    results = u.resume_undo(lib.out)
    assert all(r.ok for r in results), results
    for name in CLIPS:
        assert lib.original_in_place(name) and not lib.output(name).exists()
    assert sorted(fake_bin.names) == ["a.mp4", "b.mp4"]
    assert not undo_journal_path(lib.out).exists()
    assert [e.state for e in q.load_entries(lib.out)] == [q.State.RESTORED]


@pytest.mark.parametrize("step", range(1, STEPS))
def test_crash_after_every_step_then_give_up(
    lib: Library, monkeypatch: pytest.MonkeyPatch, fake_bin: Bin, step: int
) -> None:
    assert _interrupt(lib, monkeypatch, step)
    removed = list(fake_bin.names)
    [given_up] = u.cancel_undo(lib.out)  # the clip that was replaced
    assert fake_bin.names == removed and not undo_journal_path(lib.out).exists()
    _never_neither(lib, fake_bin)
    [entry] = q.load_entries(lib.out)
    if entry.state == q.State.REPLACED:  # as it was: the copy in the original's place
        assert lib.held().exists() and lib.source().stat().st_size == entry.replacement_bytes
        assert u.still_replaced(given_up) and "still replaced" in given_up.detail
    else:  # the original went back and stays
        assert entry.state == q.State.RESTORED and lib.original_in_place()
        assert not u.still_replaced(given_up) and "stays there" in given_up.detail
        assert lib.output().exists() or "a.mp4" in removed


def test_there_are_no_more_steps_than_tested(lib: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not _interrupt(lib, monkeypatch, STEPS)


def test_resume_keeps_the_permanent_answer(
    lib: Library, monkeypatch: pytest.MonkeyPatch, fake_bin: Bin
) -> None:
    fake_bin.missing = "its drive has no Recycle Bin"
    with monkeypatch.context() as patch:
        crash_after(patch, 1)
        with pytest.raises(Crash):
            lib.undo(confirm_permanent=lambda _: True)
    assert [r.ok for r in u.resume_undo(lib.out)] == [True]
    assert not lib.output().exists()


def test_purge_keeps_an_original_that_an_undo_is_bringing_back(
    lib: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib.replace()
    q.save_retention(lib.out, 0)
    with monkeypatch.context() as patch:
        crash_after(patch, 1)
        with pytest.raises(Crash):
            lib.undo()
    report = q.purge(lib.out, now=datetime(2027, 1, 1, tzinfo=UTC))
    assert not report.removed and "Undo" in report.results[0].detail
    assert lib.held().exists()


def test_no_layout_move_while_an_undo_is_unfinished(
    lib: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        crash_after(patch, 1)
        with pytest.raises(Crash):
            lib.undo()
    plan = migrate.plan_edit(load_layout(lib.out).named([lib.root / "Game"], "Renamed"))
    with pytest.raises(migrate.MigrationError, match="Undo"):
        migrate.apply(plan)
    assert lib.output().exists()


def test_a_damaged_journal_changes_nothing(lib: Library) -> None:
    undo_journal_path(lib.out).write_text('{"version": 1, "items": [{}]}', encoding="utf-8")
    with pytest.raises(u.UndoError, match="damaged"):
        u.resume_undo(lib.out)
    assert lib.output().exists()


# --- CLI ---------------------------------------------------------------------------------------


def run(*args: object) -> tuple[int, str]:
    result = CliRunner().invoke(cli.app, [str(a) for a in args], env={"COLUMNS": "300"})
    return result.exit_code, result.output


def test_cli_dry_run_and_refusals(lib: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    code, text = run("undo", "--out", lib.out, "--game", "Game", "--dry-run")
    assert code == 0 and "2 clip(s)" in text and lib.output().exists()
    monkeypatch.setattr(cli, "_is_interactive", lambda: False)
    code, text = run("undo", "--out", lib.out, lib.source())
    assert code == 2 and "terminal" in text and lib.output().exists()
    assert run("undo", "--out", lib.out)[0] == 2
    assert run("undo", "--out", lib.out, lib.source(), "--resume")[0] == 2


@pytest.mark.parametrize(("answer", "gone"), [("n", False), ("", False), ("y", True)])
def test_cli_asks_once(
    lib: Library, monkeypatch: pytest.MonkeyPatch, answer: str, gone: bool
) -> None:
    asked: list[str] = []
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or answer)
    code, _ = run("undo", "--out", lib.out, lib.source())
    assert code == (0 if gone else 1)
    assert lib.output().exists() is not gone and len(asked) == 1


@pytest.mark.parametrize(
    ("flag", "status"), [("--cancel", "undo-given-up"), ("--resume", "undone")]
)
def test_the_history_tells_given_up_from_undone(
    lib: Library, monkeypatch: pytest.MonkeyPatch, flag: str, status: str
) -> None:
    Vault.open(default_vault_path(lib.out)).close()
    assert _interrupt(lib, monkeypatch, 1)  # only the journal was written: nothing is undone yet
    code, text = run("undo", "--out", lib.out, flag)
    assert code == 0 and ("undone" in text) is (flag == "--resume")
    with contextlib.closing(sqlite3.connect(default_vault_path(lib.out))) as db:
        rows = db.execute("SELECT DISTINCT o.status, r.preset FROM outcomes o JOIN runs r"
                          " ON r.id = o.run_id").fetchall()  # fmt: skip
    assert rows == [(status, "undo")]
    with Vault.open(default_vault_path(lib.out)) as vault:
        assert vault.compress_runs() == []  # it is no compress run on the Savings page


def test_cli_resume_and_cancel_without_an_unfinished_undo(lib: Library) -> None:
    for flag in ("--resume", "--cancel"):
        code, text = run("undo", "--out", lib.out, flag)
        assert code == 2 and "no unfinished Undo" in text


# --- Whose copy it is --------------------------------------------------------------------------


def test_another_clips_copy_is_not_removed(lib: Library, tmp_path: Path) -> None:
    """The same clip in two folders of one game has one copy: only the first one's Undo has it."""
    backup = tmp_path / "backup" / "Game" / "a.mp4"
    backup.parent.mkdir(parents=True)
    shutil.copy2(lib.source(), backup)
    save_layout(load_layout(lib.out).with_source(tmp_path / "backup", Kind.COLLECTION))
    plan = u.plan_undo(lib.out, [backup])
    assert not plan.items and "same clip" in plan.skipped[0].reason


def test_an_original_replaced_from_another_output_folder_is_left(
    lib: Library, tmp_path: Path
) -> None:
    lib.replace()
    [entry] = q.load_manifest(lib.source().parent)
    elsewhere = str(tmp_path / "other out" / "Game" / "a.mp4")
    q.save_manifest(lib.source().parent, [q.Entry(**{**q.asdict(entry), "output": elsewhere})])
    assert "another output folder" in skip_reasons(lib)
    assert lib.held().exists()


@pytest.mark.parametrize("what", ["untagged", "other time"])
def test_a_replacement_that_is_not_clipdumps_copy_is_not_removed(
    lib: Library, what: str, fake_bin: Bin
) -> None:
    lib.replace()
    if what == "other time":
        os.utime(lib.source(), (STAMP + 100, STAMP + 100))
    else:  # same size and time as the replacement, but not tagged
        data = lib.source().read_bytes()
        lib.source().write_bytes(data.replace(b"compress 0.6", b"xxxxxxxx 0.6"))
        os.utime(lib.source(), (STAMP, STAMP))
    [result] = lib.undo()
    assert result.ok and "kept" in result.detail, result
    assert lib.original_in_place() and lib.output().exists() and not fake_bin.names


# --- Finding out whether there is a Recycle Bin ------------------------------------------------

windows = pytest.mark.skipif(sys.platform != "win32", reason="the Windows Recycle Bin")


@windows
@pytest.mark.parametrize(
    ("drive_type", "values", "why"),
    [
        (2, {}, "no Recycle Bin"),  # a USB stick
        (4, {}, "no Recycle Bin"),  # a network drive
        (3, {"NoRecycleFiles": 1}, "switched off on this computer"),
        (3, {"NukeOnDelete": 1}, "switched off for its drive"),
        (3, {"MaxCapacity": 1}, "too large"),
    ],
)
def test_no_bin_is_noticed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drive_type: int,
    values: dict[str, int],
    why: str,
) -> None:
    import winreg

    monkeypatch.undo()  # the real `bin_problem`
    monkeypatch.setattr(ctypes.windll.kernel32, "GetDriveTypeW", lambda _root: drive_type)
    monkeypatch.setattr(winreg, "OpenKey", lambda *_a: contextlib.nullcontext())
    monkeypatch.setattr(recycle, "_value", lambda _reg, _key, name: values.get(name))
    assert why in recycle.bin_problem(tmp_path / "x", 2 * 1024 * 1024)


@windows
def test_windows_is_asked_to_recycle_and_to_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()
    flags: list[int] = []

    def operate(pointer: object) -> int:
        flags.append(pointer._obj.fFlags)  # type: ignore[attr-defined]
        return 0

    monkeypatch.setattr(ctypes.windll.shell32, "SHFileOperationW", operate)
    recycle.send_to_bin(tmp_path / "not there")
    allow_undo, warn_before_destroying = 0x40, 0x4000
    assert flags[0] & allow_undo and flags[0] & warn_before_destroying


# --- The real Recycle Bin ----------------------------------------------------------------------


@pytest.mark.recycle_bin
def test_the_real_recycle_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Puts one tiny temp file into the Recycle Bin of this machine. Runs only on request:
    `pytest -m recycle_bin`."""
    monkeypatch.undo()  # the real functions
    target = tmp_path / "clipdump test file ü.txt"
    target.write_text("x", encoding="utf-8")
    if recycle.bin_problem(target, 1):
        pytest.skip("no Recycle Bin here")
    recycle.send_to_bin(target)
    assert not target.exists()


def test_sources_outside_the_library_are_not_touched(lib: Library, tmp_path: Path) -> None:
    stray = tmp_path / "stray.mp4"
    shutil.copy2(lib.original, stray)
    plan = u.plan_undo(lib.out, [stray])
    assert not plan.items and "not in any" in plan.skipped[0].reason
    assert Source(lib.root, Kind.COLLECTION) in load_layout(lib.out).sources
