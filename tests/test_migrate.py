"""core/migrate.py: moving finished copies to new addresses, and surviving a crash in between.

The old output folders here are built the way clipdump 0.4 left them: `library-root` marker,
copies at the clip's path relative to that root, version 1 vault, retention period in the
quarantine folder. The copies themselves come from a real compress run.
"""

from __future__ import annotations

import dataclasses
import json
import os
import random
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from clipdump.core import migrate
from clipdump.core.batch import BatchError, BatchOptions, Status, run_batch
from clipdump.core.encoder import EncodeOptions
from clipdump.core.exclude import set_excluded
from clipdump.core.lock import LockError
from clipdump.core.migrate import (
    MigrationError,
    apply,
    is_interrupted,
    old_layout,
    plan_edit,
    plan_update,
    resume,
    rollback,
)
from clipdump.core.overview import FileState, build_overview
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.quarantine import (
    Entry,
    QuarantineError,
    confirm_and_replace,
    load_retention,
    plan_replace,
    purge,
    quarantine_root,
    restore,
    retention_preview,
    save_manifest,
)
from clipdump.core.scan import output_path, scan_layout
from clipdump.core.sources import (
    Game,
    Kind,
    Layout,
    Source,
    SourcesError,
    backup_path,
    journal_path,
    load_layout,
    marker_path,
    resolve_scope,
    save_layout,
    sources_path,
)
from clipdump.core.suggest import suggestions
from clipdump.core.vault import MIGRATIONS, Vault, default_vault_path
from clipdump.core.verify import VerifyOptions

OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)


@pytest.fixture(scope="module")
def compressed(
    tmp_path_factory: pytest.TempPathFactory, make_clip: Callable[..., Path]
) -> tuple[Path, Path]:
    """(a tiny clip, its compressed copy), made once by a real run."""
    root = tmp_path_factory.mktemp("compressed")
    clip = make_clip(root / "G" / "clip.mp4", duration=1.0, size="160x90")
    (result,) = run_batch(root / "G", root / "out", OPTIONS).results
    assert result.status is Status.COMPRESSED and result.output is not None
    return clip, result.output


class Old:
    """An output folder made by clipdump 0.4, whose library root was `root`."""

    def __init__(self, tmp_path: Path, pair: tuple[Path, Path], root: str, *clips: str) -> None:
        self.root = (tmp_path / root).resolve()
        self.out = (tmp_path / "out").resolve()
        for number, name in enumerate(clips):
            stamp = 1_700_000_000_000_000_000 + number * 1_000_000_000
            clip, copy = self.root / name, (self.out / name).with_suffix(".mp4")
            for source, target in ((pair[0], clip), (pair[1], copy)):
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                os.utime(target, ns=(stamp, stamp))
        marker = marker_path(self.out)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"version": 1, "library_root": str(self.root)}), "utf-8")
        conn = sqlite3.connect(default_vault_path(self.out))
        conn.executescript(MIGRATIONS[0] + "PRAGMA user_version = 1;")
        conn.close()

    def copies(self) -> dict[str, int]:
        """Every copy with its modified time, which says which clip it was made from."""
        return {
            p.relative_to(self.out).as_posix(): p.stat().st_mtime_ns
            for p in self.out.rglob("*.mp4")
            if ".clipdump" not in p.parts
        }

    def sources(self) -> dict[str, tuple[bytes, int]]:
        return {
            p.relative_to(self.root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in self.root.rglob("*")
            if p.is_file()
        }


@pytest.fixture
def game(tmp_path: Path, compressed: tuple[Path, Path]) -> Old:
    """The author's case: the library root was one game. It even holds a folder of its own
    name, so one copy's new path is another copy's old path."""
    return Old(tmp_path, compressed, "Captures/Anno", *MOVED)


MOVED = {
    "a.mp4": "Anno/a.mp4",
    "b.mp4": "Anno/b.mp4",
    "2025/c.mp4": "Anno/2025/c.mp4",
    "Anno/a.mp4": "Anno/Anno/a.mp4",
}


LATER = datetime(2026, 12, 12, tzinfo=UTC)


def replaced_by_0_4(game: Old) -> Path:
    """Replace b.mp4 the way 0.4 did, with the manifest it wrote. Returns the original."""
    clip, copy, folder = game.root / "b.mp4", game.out / "b.mp4", quarantine_root(game.root)
    folder.mkdir()
    sizes = clip.stat().st_size, copy.stat().st_size
    mtime = clip.stat().st_mtime_ns
    clip.rename(folder / "b.mp4")
    copy.rename(clip)
    entry = {
        "id": "1", "original": str(clip), "quarantined": str(folder / "b.mp4"),
        "replacement": str(clip), "output": str(copy),
        "original_bytes": sizes[0], "replacement_bytes": sizes[1],
        "original_mtime_ns": mtime, "replaced_at": "2026-12-01T00:00:00+00:00",
        "state": "replaced", "restored_at": None, "purged_at": None,
    }  # fmt: skip
    (folder / "manifest.json").write_text(json.dumps({"version": 1, "entries": [entry]}), "utf-8")
    return folder / "b.mp4"


def moved(before: dict[str, int]) -> dict[str, int]:
    return {MOVED[name]: mtime for name, mtime in before.items()}


# --- Planning ---------------------------------------------------------------------------------


@pytest.mark.slow
def test_planning_changes_nothing_and_explains_itself(game: Old) -> None:
    before = game.copies()
    old = old_layout(game.out)
    assert old is not None and (old.root, old.connected) == (game.root, True)
    plan = plan_update(game.out, Kind.GAME)
    assert {m.old.as_posix(): m.new.as_posix() for m in plan.moves} == MOVED
    assert plan.left == ()
    assert game.copies() == before and not sources_path(game.out).exists()
    assert not journal_path(game.out).exists()


def test_a_collection_only_moves_its_loose_clips(
    tmp_path: Path, compressed: tuple[Path, Path]
) -> None:
    old = Old(tmp_path, compressed, "Captures", "Anno/a.mp4", "Halo/b.mp4", "loose.mp4")
    plan = plan_update(old.out, Kind.COLLECTION)
    assert [(m.old.as_posix(), m.new.as_posix()) for m in plan.moves] == [
        ("loose.mp4", "Captures/loose.mp4")
    ]
    assert {g.output for g in plan.layout.games} == {"Anno", "Halo", "Captures"}


def test_only_files_made_by_clipdump_move(game: Old, clip_hevc_low: Path) -> None:
    """A copy whose original was deleted has the tag; the user's own video has neither."""
    (game.root / "b.mp4").unlink()
    shutil.copyfile(clip_hevc_low, game.out / "holiday.mp4")
    (game.out / "notes.mp4").write_bytes(b"not a video")
    plan = plan_update(game.out, Kind.GAME)
    assert "b.mp4" in {m.old.as_posix() for m in plan.moves}
    assert {x.path.as_posix(): x.reason for x in plan.left} == {
        "holiday.mp4": "clipdump did not make it",
        "notes.mp4": "clipdump did not make it",
    }
    apply(plan)
    assert (game.out / "holiday.mp4").is_file() and (game.out / "notes.mp4").is_file()


def test_an_occupied_target_is_never_overwritten(game: Old) -> None:
    blocker = game.out / "Anno" / "Anno" / "a.mp4"
    blocker.parent.mkdir(parents=True)
    blocker.write_bytes(b"something else")
    before = game.copies()
    plan = plan_update(game.out, Kind.GAME)
    # Anno/a.mp4 cannot move, so the file that wanted its place stays too.
    assert {x.path.as_posix() for x in plan.left} >= {"Anno/a.mp4", "a.mp4"}
    apply(plan)
    after = game.copies()
    assert blocker.read_bytes() == b"something else"
    assert after["a.mp4"] == before["a.mp4"] and after["Anno/a.mp4"] == before["Anno/a.mp4"]
    assert after["Anno/b.mp4"] == before["b.mp4"]


def test_a_target_that_appears_after_the_plan_is_not_overwritten(game: Old) -> None:
    plan = plan_update(game.out, Kind.GAME)
    late = game.out / "Anno" / "b.mp4"
    late.write_bytes(b"late")
    report = apply(plan)
    assert late.read_bytes() == b"late" and (game.out / "b.mp4").is_file()
    assert [p.path.as_posix() for p in report.problems] == ["b.mp4"] and report.moved == 3


# --- The update -------------------------------------------------------------------------------


def test_the_update_of_a_real_old_output_folder(game: Old) -> None:
    before, sources = game.copies(), game.sources()
    report = apply(plan_update(game.out, Kind.GAME))
    assert report.moved == 4 and report.problems == ()
    assert game.copies() == moved(before)  # same files, modified times kept
    assert game.sources() == sources
    assert not (game.out / "2025").exists()  # emptied folders are tidied
    assert not journal_path(game.out).exists()

    layout = load_layout(game.out)
    assert not layout.needs_update
    assert layout.sources == (Source(game.root, Kind.GAME),)
    result = run_batch(None, game.out, OPTIONS)  # nothing is compressed again
    assert result.count(Status.RESUMED) == len(result.results) == 4
    # ... and not through the collection above it either.
    above = run_batch(game.root.parent, game.out, OPTIONS, kind=Kind.COLLECTION)
    assert above.count(Status.RESUMED) == len(above.results) == 4
    ro = Vault.open_readonly(default_vault_path(game.out))  # upgraded along the way
    assert ro is not None
    ro.close()


def test_compress_replace_and_purge_are_off_until_the_update_is_done(game: Old) -> None:
    before, sources = game.copies(), game.sources()
    for target in (None, game.root, game.root.parent):
        with pytest.raises(BatchError, match="has to be updated first"):
            run_batch(target, game.out, OPTIONS)
    with pytest.raises(QuarantineError, match="has to be updated first"):
        plan_replace(game.out, [])
    assert purge(game.out).results == ()
    assert game.copies() == before and game.sources() == sources

    # Looking around still works, with the old paths.
    overview = build_overview(game.out, get_preset("balanced"))
    assert {f.state for f in overview.files} == {FileState.COMPRESSED}


def test_every_door_to_the_old_layout_is_shut_by_itself(
    game: Old, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each of these refuses on its own, not because something it calls later would."""
    folder = quarantine_root(game.root)
    folder.mkdir()
    (folder / "settings.json").write_text('{"version": 1, "retention_days": 1}', "utf-8")
    layout, before = load_layout(game.out), game.copies()
    with pytest.raises(SourcesError, match="has to be updated first"):
        resolve_scope(game.out)
    with pytest.raises(SourcesError, match="has to be updated first"):
        save_layout(layout)
    with pytest.raises(QuarantineError, match="has to be updated first"):
        retention_preview(game.out, 1)
    with pytest.raises(MigrationError, match="has to be updated first"):
        plan_edit(layout)
    assert not sources_path(game.out).exists() and game.copies() == before


def test_an_old_output_folder_deletes_no_original_that_is_due(game: Old) -> None:
    original = replaced_by_0_4(game)
    (quarantine_root(game.root) / "settings.json").write_text(
        '{"version": 1, "retention_days": 1}', "utf-8"
    )
    assert load_retention(game.out) == 1
    assert purge(game.out, now=LATER).results == ()
    assert original.is_file()
    apply(plan_update(game.out, Kind.GAME))
    assert len(purge(game.out, now=LATER, dry_run=True).results) == 1  # it really was due


def test_a_video_that_only_shares_the_name_of_a_clip_stays(game: Old, clip_hevc_low: Path) -> None:
    """Not clipdump's (no tag) and not from that moment: somebody else put it there."""
    mine = game.out / "b.mp4"
    shutil.copyfile(clip_hevc_low, mine)
    content = mine.read_bytes()
    plan = plan_update(game.out, Kind.GAME)
    assert [(x.path.as_posix(), x.reason) for x in plan.left] == [
        ("b.mp4", "clipdump did not make it")
    ]
    apply(plan)
    assert mine.read_bytes() == content


def test_the_retention_period_is_carried_over(game: Old) -> None:
    folder = quarantine_root(game.root)
    folder.mkdir()
    (folder / "settings.json").write_text('{"version": 1, "retention_days": 30}', "utf-8")
    assert load_retention(game.out) == 30
    apply(plan_update(game.out, Kind.GAME))
    assert load_layout(game.out).retention_days == 30 == load_retention(game.out)


def test_originals_replaced_before_the_update_can_be_restored_after_it(game: Old) -> None:
    """The manifest here is what 0.4 wrote: the copy's old address in `output`."""
    old_output = game.out / "b.mp4"
    original, size = (game.root / "b.mp4").read_bytes(), old_output.stat().st_size
    replaced_by_0_4(game)

    apply(plan_update(game.out, Kind.GAME))
    (restored,) = restore(game.out, None)
    assert restored.ok, restored.detail
    assert (game.root / "b.mp4").read_bytes() == original
    assert (game.out / "Anno" / "b.mp4").stat().st_size == size  # not at its old path
    assert not old_output.exists()


def test_an_unplugged_library_root_is_guessed_from_the_copies(game: Old) -> None:
    game.root.rename(game.root.with_name("elsewhere"))
    old = old_layout(game.out)
    assert old is not None and not old.connected
    assert (old.found.kind, old.found.sure) == (Kind.GAME, False)
    before = game.copies()
    assert apply(plan_update(game.out, Kind.GAME)).moved == 4  # recognised by their tag
    assert game.copies() == moved(before)


def test_an_output_folder_without_a_marker_can_name_its_old_root(game: Old) -> None:
    """v0.1 recorded none."""
    marker_path(game.out).unlink()
    assert old_layout(game.out) is None
    with pytest.raises(MigrationError, match="does not need an update"):
        plan_update(game.out, Kind.GAME)
    before = game.copies()
    apply(plan_update(game.out, Kind.GAME, root=game.root))
    assert game.copies() == moved(before)


def test_the_update_takes_the_output_lock(
    game: Old, held_elsewhere: Callable[..., AbstractContextManager[None]]
) -> None:
    plan = plan_update(game.out, Kind.GAME)
    before = game.copies()
    with held_elsewhere(game.out, "compress"), pytest.raises(LockError):
        apply(plan)
    assert game.copies() == before and not journal_path(game.out).exists()


# --- Crashes ----------------------------------------------------------------------------------


class Crash(BaseException):
    """The power goes out: nothing after this point runs, not even error handling."""


def crash_after(monkeypatch: pytest.MonkeyPatch, moves: int) -> None:
    """The next `apply` dies right before move number `moves` + 1. If there is none, right
    before the new layout is recorded."""
    real = migrate.move_new
    count = 0

    def dying(source: Path, target: Path) -> None:
        nonlocal count
        if count == moves:
            raise Crash
        count += 1
        real(source, target)

    def no_layout(*_: object) -> None:
        raise Crash

    monkeypatch.setattr(migrate, "move_new", dying)
    monkeypatch.setattr(migrate, "_finish", no_layout)


@pytest.mark.parametrize("undo", [False, True], ids=["resume", "rollback"])
@pytest.mark.parametrize("done", range(5))
def test_a_crash_at_any_point_can_be_finished_or_undone(
    game: Old, monkeypatch: pytest.MonkeyPatch, done: int, undo: bool
) -> None:
    before, sources = game.copies(), game.sources()
    plan = plan_update(game.out, Kind.GAME)
    with monkeypatch.context() as patched:
        crash_after(patched, done)
        with pytest.raises(Crash):
            apply(plan)

    # Nothing is lost, and nothing else may run on the half-moved folder.
    assert sorted(game.copies().values()) == sorted(before.values())
    assert is_interrupted(game.out) and load_layout(game.out).needs_update
    with pytest.raises(BatchError, match="interrupted"):
        run_batch(None, game.out, OPTIONS)
    with pytest.raises(QuarantineError, match="interrupted"):
        plan_replace(game.out, [])
    with pytest.raises(QuarantineError, match="interrupted"):
        restore(game.out, None)
    with pytest.raises(MigrationError, match="interrupted"):
        apply(plan)

    report = rollback(game.out) if undo else resume(game.out)
    assert report.problems == () and report.moved == 4
    assert not is_interrupted(game.out)
    assert game.sources() == sources
    if undo:
        assert game.copies() == before
        assert load_layout(game.out).legacy_root == game.root  # the update is still to do
        assert apply(plan_update(game.out, Kind.GAME)).moved == 4
    assert game.copies() == moved(before)
    assert run_batch(None, game.out, OPTIONS).count(Status.RESUMED) == 4


@pytest.mark.parametrize("undo", [False, True], ids=["resume", "rollback"])
def test_a_crash_after_the_new_layout_was_recorded(
    game: Old, monkeypatch: pytest.MonkeyPatch, undo: bool
) -> None:
    """The last moment: sources.json is there, the journal too."""
    before = game.copies()
    plan = plan_update(game.out, Kind.GAME)
    real = migrate.save_layout

    def then_die(layout: Layout) -> None:
        real(layout)
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "save_layout", then_die)
        with pytest.raises(Crash):
            apply(plan)
    assert sources_path(game.out).exists() and load_layout(game.out).needs_update

    if undo:
        rollback(game.out)
        assert game.copies() == before and not sources_path(game.out).exists()
        assert load_layout(game.out).legacy_root == game.root
    else:
        resume(game.out)
        assert game.copies() == moved(before) and not load_layout(game.out).needs_update


def test_the_journal_is_on_disk_before_the_first_move(
    game: Old, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    real = migrate.move_new

    def watching(source: Path, target: Path) -> None:
        seen.append(journal_path(game.out).is_file())
        real(source, target)

    monkeypatch.setattr(migrate, "move_new", watching)
    apply(plan_update(game.out, Kind.GAME))
    assert seen == [True] * 4


def test_without_a_journal_nothing_moves(game: Old, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_: object) -> None:
        raise OSError("disk full")

    before = game.copies()
    plan = plan_update(game.out, Kind.GAME)
    monkeypatch.setattr(migrate, "write_json_atomically", full)
    with pytest.raises(MigrationError, match="Nothing was moved"):
        apply(plan)
    assert game.copies() == before


def test_resume_does_not_mistake_one_file_for_another(
    game: Old, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anno/a.mp4 moved away and a.mp4 took its place; then the first one was deleted. The file
    now at Anno/a.mp4 is another clip's copy and must stay where it is."""
    before = game.copies()
    plan = plan_update(game.out, Kind.GAME)
    with monkeypatch.context() as patched:
        crash_after(patched, 4)
        with pytest.raises(Crash):
            apply(plan)
    (game.out / "Anno" / "Anno" / "a.mp4").unlink()
    report = resume(game.out)
    assert [p.path.as_posix() for p in report.problems] == ["Anno/a.mp4"]
    assert game.copies()["Anno/a.mp4"] == before["a.mp4"]


@pytest.mark.parametrize("bad", ["", "{}", "[]", "up", "absolute"])
def test_a_damaged_journal_moves_nothing(
    game: Old, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: str
) -> None:
    plan = plan_update(game.out, Kind.GAME)
    with monkeypatch.context() as patched:
        crash_after(patched, 1)
        with pytest.raises(Crash):
            apply(plan)
    journal = journal_path(game.out)
    if bad in ("up", "absolute"):
        data = json.loads(journal.read_text(encoding="utf-8"))
        data["moves"][0]["new"] = "../a.mp4" if bad == "up" else str(tmp_path / "a.mp4")
        bad = json.dumps(data)
    journal.write_text(bad, encoding="utf-8")
    before = game.copies()
    for action in (resume, rollback):
        with pytest.raises(MigrationError, match="damaged"):
            action(game.out)
    assert game.copies() == before and journal.exists()


@pytest.mark.parametrize("action", [resume, rollback])
def test_an_interrupted_move_blocks_other_work_and_waits_for_it(
    game: Old,
    monkeypatch: pytest.MonkeyPatch,
    held_elsewhere: Callable[..., AbstractContextManager[None]],
    action: Callable[[Path], object],
) -> None:
    plan = plan_update(game.out, Kind.GAME)
    with monkeypatch.context() as patched:
        crash_after(patched, 2)
        with pytest.raises(Crash):
            apply(plan)
    before = game.copies()
    with pytest.raises(MigrationError, match="finish or undo that first"):
        plan_update(game.out, Kind.GAME)  # a new plan would forget the half that has moved
    with held_elsewhere(game.out, "migrate"), pytest.raises(LockError):
        action(game.out)
    assert game.copies() == before and is_interrupted(game.out)


def test_nothing_to_finish(tmp_path: Path) -> None:
    with pytest.raises(MigrationError, match="no interrupted update"):
        resume(tmp_path)


# --- Edits of the source folders --------------------------------------------------------------


@pytest.fixture
def new(game: Old) -> Old:
    """The same folder after the update."""
    apply(plan_update(game.out, Kind.GAME))
    return game


def test_an_edit_that_changes_no_address_moves_nothing(new: Old) -> None:
    before = new.copies()
    scope = resolve_scope(new.out, new.root.parent, kind=Kind.COLLECTION)
    plan = plan_edit(scope.layout)
    assert plan.moves == ()
    apply(plan)
    assert new.copies() == before and len(load_layout(new.out).sources) == 2


def test_splitting_a_game_off_and_joining_it_again(new: Old) -> None:
    before = new.copies()
    split = load_layout(new.out).with_source(new.root / "2025", Kind.GAME)
    assert apply(plan_edit(split)).moved == 1
    assert "2025/c.mp4" in new.copies() and "Anno/2025/c.mp4" not in new.copies()
    assert run_batch(None, new.out, OPTIONS).count(Status.RESUMED) == 4
    joined = load_layout(new.out).without_source(new.root / "2025")
    assert apply(plan_edit(joined)).moved == 1
    assert new.copies() == before


def test_changing_the_kind_and_the_name(new: Old) -> None:
    """As a collection, the folder Anno inside Anno is a game too: same name, so they share one
    folder, and the two clips called a.mp4 would share a path. So that copy stays."""
    changed = load_layout(new.out).with_source(new.root, Kind.COLLECTION)
    plan = plan_edit(changed)
    assert {m.new.as_posix() for m in plan.moves} == {"2025/c.mp4"}
    assert [x.path.as_posix() for x in plan.left] == ["Anno/Anno/a.mp4"]
    assert "wants, the same place" in plan.left[0].reason
    named = plan_edit(changed.with_name(new.root / "Anno", "Inner"))
    assert apply(named).moved == 2
    assert "Inner/a.mp4" in new.copies()
    assert run_batch(None, new.out, OPTIONS).count(Status.RESUMED) == 4


def test_a_plan_made_for_other_folders_is_refused(new: Old) -> None:
    layout = load_layout(new.out)
    plan = plan_edit(layout.with_source(new.root / "2025", Kind.GAME))
    save_layout(layout.with_name(new.root, "Renamed meanwhile"))
    before = new.copies()
    with pytest.raises(MigrationError, match="changed since"):
        apply(plan)
    assert new.copies() == before


@pytest.mark.parametrize(("then", "now"), [(30, None), (None, 30)], ids=["off", "on"])
def test_an_edit_keeps_the_retention_that_is_set_now(
    shared: Shared, then: int | None, now: int | None
) -> None:
    """The app keeps a layout in memory. An edit of that older copy once turned a retention period
    on again that the user had turned off, and the next purge deleted the originals."""
    save_layout(replace(shared.apart, retention_days=then))
    read_earlier = load_layout(shared.out)
    save_layout(replace(read_earlier, retention_days=now))
    apply(plan_edit(read_earlier.with_source(shared.root / "C", Kind.COLLECTION)))
    recorded = load_layout(shared.out)
    assert recorded.retention_days == now and len(recorded.sources) == 3


def test_an_edit_keeps_what_was_excluded_or_included_since(shared: Shared) -> None:
    clip = shared.a / "a.mp4"
    read_earlier = load_layout(shared.out)
    set_excluded(shared.out, [clip], ["Rust (B)"], excluded=True)
    apply(plan_edit(read_earlier.merged([shared.a, shared.b], "Rust")))  # this one moves copies
    recorded = load_layout(shared.out)
    assert recorded.excluded_clips == (clip,) and recorded.excluded_games == (shared.b,)
    assert len(recorded.folders_called("Rust")) == 2

    set_excluded(shared.out, [clip], [], excluded=False)
    apply(plan_edit(recorded.with_source(shared.root / "C", Kind.COLLECTION)))
    assert load_layout(shared.out).excluded_clips == ()


@pytest.mark.parametrize("change", ["folder", "name", "apart"])
def test_an_edit_of_a_list_that_changed_since_it_was_read_is_refused(
    shared: Shared, change: str
) -> None:
    read_earlier = load_layout(shared.out)
    others = {
        "folder": read_earlier.with_source(shared.root / "C", Kind.COLLECTION),
        "name": read_earlier.with_name(shared.b, "Mine"),
        "apart": read_earlier.with_kept_apart([(shared.a, shared.root / "C")]),
    }
    save_layout(others[change])
    with pytest.raises(MigrationError, match="changed since"):
        plan_edit(read_earlier.without_source(shared.a))
    assert load_layout(shared.out) == others[change]
    again = load_layout(shared.out).without_source(shared.a)  # read again: now it works
    apply(plan_edit(again))
    assert shared.a not in {s.path for s in load_layout(shared.out).sources}


def test_a_change_while_the_plan_is_made_is_noticed(
    shared: Shared, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planning a large library takes a while: what `apply` compares with is read at its start."""
    real = migrate._videos

    def meanwhile(out: Path) -> Iterator[Path]:
        save_layout(replace(load_layout(out), retention_days=5))
        return real(out)

    monkeypatch.setattr(migrate, "_videos", meanwhile)
    plan = plan_edit(shared.together)
    with pytest.raises(MigrationError, match="changed since"):
        apply(plan)
    assert load_layout(shared.out).retention_days == 5


@pytest.mark.parametrize("undo", [False, True], ids=["resume", "rollback"])
def test_a_crash_during_an_edit(new: Old, monkeypatch: pytest.MonkeyPatch, undo: bool) -> None:
    before, recorded = new.copies(), load_layout(new.out)
    plan = plan_edit(recorded.with_name(new.root, "Anno 1800"))
    with monkeypatch.context() as patched:
        crash_after(patched, 2)
        with pytest.raises(Crash):
            apply(plan)
    if undo:
        rollback(new.out)
        assert new.copies() == before and load_layout(new.out) == recorded
    else:
        resume(new.out)
        assert {p.split("/")[0] for p in new.copies()} == {"Anno 1800"}
    assert run_batch(None, new.out, OPTIONS).count(Status.RESUMED) == 4


@pytest.mark.slow
def test_replace_works_after_a_move(new: Old) -> None:
    """The vault recorded where the copy was; the rule says where it is."""
    with Vault.open(default_vault_path(new.out)) as vault:
        shutil.copyfile(new.root / "a.mp4", new.root / "fresh.mp4")
        run_batch(None, new.out, OPTIONS, vault=vault)
        records = vault.compressed_outputs()
    apply(plan_edit(load_layout(new.out).with_name(new.root, "Anno 1800")))
    plan = plan_replace(new.out, records)
    assert [c.output for c in plan.candidates] == [new.out / "Anno 1800" / "fresh.mp4"]
    (done,) = confirm_and_replace(plan, confirm=lambda r: r.word)
    assert done.ok


def test_two_copies_are_never_planned_onto_one_target(tmp_path: Path) -> None:
    wanted = {
        Path(name): migrate.Move(Path(name), Path("Game/clip.mp4"), 1, 0)
        for name in ("a.mp4", "b.mp4")
    }
    moves, left = migrate._in_order(wanted, tmp_path)  # pyright: ignore[reportPrivateUsage]
    assert [m.old for m in moves] == [Path("a.mp4")]
    assert [x.path for x in left] == [Path("b.mp4")]


def test_a_name_on_record_still_says_whose_copies_these_are(new: Old) -> None:
    """The folder was taken off the list and comes back under another name."""
    listed = load_layout(new.out)
    save_layout(listed.without_source(new.root))
    back = load_layout(new.out).with_source(new.root, Kind.GAME).with_name(new.root, "Again")
    assert {m.new.parts[0] for m in plan_edit(back).moves} == {"Again"}


# --- Games with several folders ---------------------------------------------------------------


class Shared:
    """Two folders of one game, listed as A then B, each with a name of its own at first:
    `Rust` and `Rust (B)`. Copies are placeholders: their modified time says whose they are."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path.resolve()
        self.out = self.root / "out"
        self.a, self.b = self.root / "A" / "Rust", self.root / "B" / "Rust"
        sources = (Source(self.a, Kind.GAME), Source(self.b, Kind.GAME))
        self.apart = Layout(self.out, sources).with_name(self.b, "Rust (B)")
        self.apart = self.apart.with_recorded([self.a])
        self.together = self.apart.merged([self.a, self.b], "Rust")

    def put(self, name: str, second: int, content: bytes = b"x") -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        stamp = 1_700_000_000_000_000_000 + second * 1_000_000_000
        os.utime(path, ns=(stamp, stamp))
        return path

    def copies(self) -> dict[str, int]:
        return {
            p.relative_to(self.out).as_posix(): p.stat().st_mtime_ns // 10**9 - 1_700_000_000
            for p in self.out.rglob("*.mp4")
        }

    def done(self) -> set[str]:
        """The clips that have their finished copy."""
        layout = load_layout(self.out)
        return {
            v.path.relative_to(self.root).as_posix()
            for v in scan_layout(layout)
            if not v.problem
            and output_path(v, self.out).exists()
            and output_path(v, self.out).stat().st_mtime_ns == v.mtime_ns
        }


@pytest.fixture
def shared(tmp_path: Path) -> Shared:
    """a: only in A. b, 2025/c: only in B. both: a different clip in each."""
    game = Shared(tmp_path)
    for name, second in {"a": 1, "both": 2}.items():
        game.put(f"A/Rust/{name}.mp4", second)
        game.put(f"out/Rust/{name}.mp4", second, b"copy")
    for name, second in {"b": 3, "2025/c": 4, "both": 5}.items():
        game.put(f"B/Rust/{name}.mp4", second)
        game.put(f"out/Rust (B)/{name}.mp4", second, b"copy")
    save_layout(game.apart)
    return game


APART = {
    "Rust/a.mp4": 1,
    "Rust/both.mp4": 2,
    "Rust (B)/b.mp4": 3,
    "Rust (B)/2025/c.mp4": 4,
    "Rust (B)/both.mp4": 5,
}
TOGETHER = {
    "Rust/a.mp4": 1,
    "Rust/both.mp4": 2,
    "Rust/b.mp4": 3,
    "Rust/2025/c.mp4": 4,
    "Rust (B)/both.mp4": 5,  # its place belongs to A's clip
}


def test_merging_moves_the_copies_together(shared: Shared) -> None:
    assert shared.copies() == APART and len(shared.done()) == 5
    plan = plan_edit(shared.together)
    assert [x.path.as_posix() for x in plan.left] == ["Rust (B)/both.mp4"]
    assert str(shared.a / "both.mp4") in plan.left[0].reason
    assert apply(plan).moved == 2
    assert shared.copies() == TOGETHER
    assert shared.done() == {"A/Rust/a.mp4", "A/Rust/both.mp4", "B/Rust/b.mp4", "B/Rust/2025/c.mp4"}


def test_separating_gives_every_folder_its_copies_back(shared: Shared) -> None:
    apply(plan_edit(shared.together))
    apply(plan_edit(load_layout(shared.out).with_name(shared.b, "Rust (B)")))
    assert shared.copies() == APART and len(shared.done()) == 5


def test_separating_by_giving_the_first_folder_another_name(shared: Shared) -> None:
    apply(plan_edit(shared.together))
    plan = plan_edit(load_layout(shared.out).with_name(shared.a, "Mine"))
    assert {m.new.as_posix() for m in plan.moves} == {"Mine/a.mp4", "Mine/both.mp4"}


def test_a_new_name_for_the_whole_game_moves_every_copy(shared: Shared) -> None:
    """Even a copy whose path two clips want: they wanted the same one before. And a copy whose
    original is gone, since all folders of the game lead to the same new path."""
    apply(plan_edit(shared.together))
    (shared.a / "a.mp4").unlink()
    shutil.copyfile(shared.a / "both.mp4", shared.b / "a.mp4")
    os.utime(shared.b / "a.mp4", ns=(10**18, 10**18))
    renamed = load_layout(shared.out).merged([shared.b], "Rust 2")
    plan = plan_edit(renamed)
    assert {m.new.as_posix() for m in plan.moves} == {
        "Rust 2/both.mp4",
        "Rust 2/b.mp4",
        "Rust 2/2025/c.mp4",
    }
    # a.mp4 has no tag (it is a placeholder) and no original: not known to be clipdump's.
    assert [(x.path.as_posix(), x.reason) for x in plan.left] == [
        ("Rust/a.mp4", "clipdump did not make it")
    ]


def test_a_copy_of_unknown_origin_stays_when_games_are_separated(
    shared: Shared, compressed: tuple[Path, Path]
) -> None:
    shared.put("B/Rust/twice.mp4", 7)
    shared.put("A/Rust/twice.mp4", 7)
    shared.put("out/Rust/twice.mp4", 7, b"copy")
    apply(plan_edit(shared.together))
    gone = shared.out / "Rust" / "gone.mp4"
    shutil.copyfile(compressed[1], gone)  # a real copy, with the tag, whose original is deleted
    plan = plan_edit(load_layout(shared.out).with_name(shared.b, "Rust (B)"))
    left = {x.path.as_posix(): x.reason for x in plan.left}
    assert "its original is gone" in left["Rust/gone.mp4"]
    assert "more than one clip fits it" in left["Rust/twice.mp4"]
    apply(plan)
    assert gone.is_file() and (shared.out / "Rust" / "twice.mp4").is_file()


def test_merging_does_not_take_the_place_of_a_replaced_clip(shared: Shared) -> None:
    """A's clip was replaced, and the compressed file is not there either: only the manifest
    knows that a restore will need that place."""
    original, held = shared.a / "gone.mp4", quarantine_root(shared.a) / "gone.mp4"
    shared.put("B/Rust/gone.mp4", 8)
    shared.put("out/Rust (B)/gone.mp4", 8, b"copy")
    shared.put(held.relative_to(shared.root).as_posix(), 9)
    entry = Entry(
        id="1", original=str(original), quarantined=str(held), replacement=str(original),
        output=str(shared.out / "Rust" / "gone.mp4"), original_bytes=1, replacement_bytes=1,
        original_mtime_ns=0, replaced_at="2026-12-01T00:00:00+00:00", state="replaced",
    )  # fmt: skip
    save_manifest(shared.a, [entry])
    plan = plan_edit(shared.together)
    reasons = {x.path.as_posix(): x.reason for x in plan.left}
    assert str(original) in reasons["Rust (B)/gone.mp4"]
    (quarantine_root(shared.a) / "manifest.json").write_text("damaged", "utf-8")
    with pytest.raises(MigrationError, match="damaged"):
        plan_edit(shared.together)


@pytest.mark.parametrize("undo", [False, True], ids=["resume", "rollback"])
@pytest.mark.parametrize("separate", [False, True], ids=["merge", "separate"])
@pytest.mark.parametrize("done", range(3))
def test_a_crash_while_merging_or_separating(
    shared: Shared, monkeypatch: pytest.MonkeyPatch, done: int, separate: bool, undo: bool
) -> None:
    if separate:
        apply(plan_edit(shared.together))
    before, recorded = shared.copies(), load_layout(shared.out)
    after = APART if separate else TOGETHER
    target = recorded.with_name(shared.b, "Rust (B)") if separate else shared.together
    plan = plan_edit(target)
    assert len(plan.moves) == 2
    with monkeypatch.context() as patched:
        crash_after(patched, done)
        with pytest.raises(Crash):
            apply(plan)
    assert sorted(shared.copies().values()) == [1, 2, 3, 4, 5]  # nothing is lost
    assert load_layout(shared.out).needs_update
    if undo:
        rollback(shared.out)
        assert shared.copies() == before and load_layout(shared.out) == recorded
    else:
        resume(shared.out)
        assert shared.copies() == after and not load_layout(shared.out).needs_update


def test_random_merges_lose_nothing_and_can_be_taken_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every copy survives, and separating gives every clip back the copy it had. Half of the
    moves are cut short somewhere and finished or undone."""
    rng = random.Random(7)
    blocked = 0

    def edit(layout: Layout) -> None:
        plan = plan_edit(layout)
        if plan.moves and rng.random() < 0.5:
            before = game.copies()
            with monkeypatch.context() as patched:
                crash_after(patched, rng.randint(0, len(plan.moves)))
                with pytest.raises(Crash):
                    apply(plan)
            if rng.random() < 0.5:
                assert resume(game.out).problems == ()
                return
            rollback(game.out)
            assert game.copies() == before
            plan = plan_edit(layout)
        assert apply(plan).problems == ()

    for number in range(40):
        game = Shared(tmp_path / str(number))
        for second in range(rng.randint(2, 10)):
            folder, output = rng.choice([("A", "Rust"), ("B", "Rust (B)")])
            name = f"{rng.choice(['', '2025/'])}{rng.choice('wxyz')}.mp4"
            game.put(f"{folder}/Rust/{name}", second)  # a later one overwrites an earlier one
            game.put(f"out/{output}/{name}", second, b"copy")
        save_layout(game.apart)
        copies, finished = game.copies(), game.done()
        assert len(finished) == len(copies)
        edit(game.together)
        assert sorted(game.copies().values()) == sorted(copies.values())
        blocked += len(finished - game.done())
        edit(load_layout(game.out).with_name(game.b, "Rust (B)"))
        assert game.copies() == copies and game.done() == finished
    assert blocked > 10


# --- A folder, and a journal, of clipdump 0.5 -------------------------------------------------


def as_version_2(data: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in data.items() if k != "kept_apart"} | {"version": 2}


def left_by_0_5(shared: Shared, monkeypatch: pytest.MonkeyPatch, *, at_the_end: bool) -> bytes:
    """0.5 was renaming B's game when the power went out. Returns the list it had on disk."""
    path = sources_path(shared.out)
    plan = plan_edit(shared.apart.with_name(shared.b, "Other"))
    with monkeypatch.context() as patched:
        crash_after(patched, 3 if at_the_end else 1)
        with pytest.raises(Crash):
            apply(plan)
    journal = json.loads(journal_path(shared.out).read_text("utf-8"))
    journal["layout"] = as_version_2(journal["layout"])
    journal["before"]["layout"] = as_version_2(journal["before"]["layout"])
    journal_path(shared.out).write_text(json.dumps(journal), "utf-8")
    now = journal["layout"] if at_the_end else journal["before"]["layout"]
    path.write_text(json.dumps(now), "utf-8")
    return path.read_bytes()


@pytest.mark.parametrize("at_the_end", [False, True])
def test_undoing_a_move_that_0_5_began_keeps_the_copy_for_going_back(
    shared: Shared, monkeypatch: pytest.MonkeyPatch, at_the_end: bool
) -> None:
    """The list in `sources.v2.json` has to be the one that fits the copies after the undo, also
    if 0.5 had written the new list already."""
    left_by_0_5(shared, monkeypatch, at_the_end=at_the_end)
    rollback(shared.out)
    assert shared.copies() == APART
    assert load_layout(shared.out) == dataclasses.replace(shared.apart, kept_apart=())
    kept = json.loads(backup_path(shared.out).read_text("utf-8"))
    assert kept["version"] == 2 and {"folder": str(shared.b), "output": "Rust (B)"} in kept["games"]


def test_an_undo_that_cannot_keep_the_copy_can_be_tried_again(
    shared: Shared, monkeypatch: pytest.MonkeyPatch
) -> None:
    left_by_0_5(shared, monkeypatch, at_the_end=False)

    def fail(*_args: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr("clipdump.core.sources.move_new", fail)
        with pytest.raises(MigrationError, match="try again"):
            rollback(shared.out)
    assert is_interrupted(shared.out)
    assert json.loads(sources_path(shared.out).read_text("utf-8"))["version"] == 2
    rollback(shared.out)
    assert backup_path(shared.out).exists() and not is_interrupted(shared.out)


def test_finishing_a_move_that_0_5_began(shared: Shared, monkeypatch: pytest.MonkeyPatch) -> None:
    before = left_by_0_5(shared, monkeypatch, at_the_end=False)
    assert resume(shared.out).problems == ()
    assert len(shared.done()) == 5
    assert {p.split("/")[0] for p in shared.copies()} == {"Rust", "Other"}
    assert backup_path(shared.out).read_bytes() == before


def test_opening_a_0_5_folder_with_two_folders_of_one_name_moves_nothing(shared: Shared) -> None:
    """0.5 made the user name the second one. 0.6 may suggest merging them, not do it."""
    data = as_version_2(json.loads(sources_path(shared.out).read_text("utf-8")))
    sources_path(shared.out).write_text(json.dumps(data), "utf-8")
    layout = load_layout(shared.out)
    plan = plan_edit(layout)
    assert plan.moves == () and plan.left == ()
    assert [s.folders for s in suggestions(layout)] == [(shared.a, shared.b)]
    apply(plan)
    assert shared.copies() == APART and len(shared.done()) == 5


def test_copies_from_a_folder_that_scans_skip_now_still_move(tmp_path: Path) -> None:
    """0.5 compressed what was in `replay_cache`. Merging the game must not leave that behind."""
    out, folder = (tmp_path / "out").resolve(), (tmp_path / "Valheim modded").resolve()
    for file in (folder / "replay_cache" / "a.mp4", out / folder.name / "replay_cache" / "a.mp4"):
        file.parent.mkdir(parents=True)
        file.write_bytes(b"x")
        os.utime(file, (1_700_000_000, 1_700_000_000))
    old = Layout(out, (Source(folder, Kind.GAME),), (Game(folder, folder.name),))
    save_layout(old)
    (move,) = plan_edit(old.merged([folder], "Valheim")).moves
    assert move.new == Path("Valheim", "replay_cache", "a.mp4")
