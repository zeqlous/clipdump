"""Tests for the vault wired into clipdump.core.batch (probe cache, "larger" memory, ledger).

The rule these protect: the vault only saves time. Whether a file is done is always decided
by the final output existing on disk, and a missing or broken vault never changes a result.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from clipdump.core import batch
from clipdump.core.batch import (
    BatchHooks,
    BatchOptions,
    BatchResult,
    FileResult,
    Status,
    run_batch,
    snapshot_rows,
)
from clipdump.core.encoder import EncodeOptions, EncodeResult, Progress, partial_path
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.scan import VideoFile
from clipdump.core.sources import sources_path
from clipdump.core.stats import build_report
from clipdump.core.vault import GameSnapshot, Vault, default_vault_path
from clipdump.core.verify import VerifyOptions

OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)


def one_clip_tree(tmp_path: Path, clip: Path, name: str = "clip.mp4") -> Path:
    src = tmp_path / "src"
    target = src / "Game" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(clip, target)
    return src


def rows(vault_path: Path, sql: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(vault_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def statuses(result: BatchResult) -> dict[str, Status]:
    return {r.video.relative.as_posix(): r.status for r in result.results}


class BloatedEncoder:
    """Stands in for `encode`: writes a partial bigger than the source, counts calls."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(
        self,
        source: Path | str,
        final: Path | str,
        options: EncodeOptions,
        *,
        on_progress: object = None,
        ffmpeg: str = "ffmpeg",
        cfr: object = None,
        cancel: object = None,
    ) -> EncodeResult:
        self.calls += 1
        partial = partial_path(Path(final))
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(b"x" * (Path(source).stat().st_size + 1000))
        return EncodeResult(partial=partial, size_bytes=partial.stat().st_size, elapsed=0.1)


@pytest.fixture
def bloated(monkeypatch: pytest.MonkeyPatch) -> BloatedEncoder:
    fake = BloatedEncoder()
    monkeypatch.setattr(batch, "encode", fake)
    return fake


# --- "Output was larger" memory ---


def test_larger_is_remembered_and_retried_only_when_something_changed(
    tmp_path: Path, clip_single_audio: Path, bloated: BloatedEncoder
) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    vault_path = default_vault_path(out)

    def run(options: BatchOptions = OPTIONS) -> FileResult:
        with Vault.open(vault_path) as vault:
            (only,) = run_batch(src, out, options, vault=vault).results
        return only

    assert run().status is Status.LARGER
    assert bloated.calls == 1

    remembered = run()
    assert remembered.status is Status.LARGER_KNOWN
    assert "not smaller last time" in remembered.detail and "archive/cpu" in remembered.detail
    assert bloated.calls == 1  # no encode

    assert run(dataclasses.replace(OPTIONS, retry_larger=True)).status is Status.LARGER
    assert bloated.calls == 2

    other_preset = dataclasses.replace(
        OPTIONS, encode=EncodeOptions(get_preset("quality"), Encoder.CPU)
    )
    assert run(other_preset).status is Status.LARGER
    assert bloated.calls == 3
    assert run().status is Status.LARGER_KNOWN  # archive's memory is still there

    clip = src / "Game" / "clip.mp4"
    stat = clip.stat()
    os.utime(clip, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert run().status is Status.LARGER  # a new file version is tried again
    assert bloated.calls == 4


def test_without_a_vault_larger_is_retried_every_time(
    tmp_path: Path, clip_single_audio: Path, bloated: BloatedEncoder
) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio)
    for _ in range(2):
        (only,) = run_batch(src, tmp_path / "out", OPTIONS).results
        assert only.status is Status.LARGER
    assert bloated.calls == 2


# --- The vault is a ledger, never the source of truth ---


@pytest.mark.slow
def test_compress_log_then_delete_vault_changes_nothing(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    vault_path = default_vault_path(out)

    with Vault.open(vault_path) as vault:
        first = run_batch(library, out, OPTIONS, vault=vault)
    assert first.vault_warning is None
    assert first.count(Status.COMPRESSED) == 3

    # Only attempted files are logged, with SSIM scores and the committed output.
    logged = rows(vault_path, "SELECT relative, status, ssim_worst, output_bytes FROM outcomes")
    assert sorted((r[0], r[1]) for r in logged) == [
        ("Game One/clip a.mp4", "compressed"),
        ("Game One/clip b.mp4", "compressed"),
        ("Ünïcode Game/клип 剪辑.mp4", "compressed"),
    ]
    for _, _, ssim_worst, output_bytes in logged:
        assert isinstance(ssim_worst, float) and ssim_worst >= 0.90
        assert isinstance(output_bytes, int) and output_bytes > 0
    with Vault.open(vault_path) as vault:
        (snap1,) = vault.snapshots()
    assert snap1.games == tuple(snapshot_rows(first))

    shutil.rmtree(vault_path.parent)
    with Vault.open(vault_path) as vault:
        second = run_batch(library, out, OPTIONS, vault=vault)
        (snap2,) = vault.snapshots()
    no_vault = run_batch(library, out, OPTIONS)

    assert statuses(second) == statuses(no_vault)
    assert second.count(Status.RESUMED) == 3
    assert snap2.games == snap1.games  # rebuilt from the filesystem, so identical
    assert rows(vault_path, "SELECT COUNT(*) FROM outcomes") == [(0,)]


@pytest.mark.slow
def test_vault_row_without_output_does_not_count_as_done(
    tmp_path: Path, clip_single_audio: Path
) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:
        assert run_batch(src, out, OPTIONS, vault=vault).count(Status.COMPRESSED) == 1
    (out / "Game" / "clip.mp4").unlink()  # the ledger says "compressed"; the disk disagrees
    with Vault.open(default_vault_path(out)) as vault:
        assert run_batch(src, out, OPTIONS, vault=vault).count(Status.COMPRESSED) == 1


# --- Probe cache ---


def test_probe_cache_skips_ffprobe_on_the_second_run(
    tmp_path: Path, clip_hevc_low: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = one_clip_tree(tmp_path, clip_hevc_low)  # skipped: probed, never encoded
    out = tmp_path / "out"
    calls: list[Path] = []
    real = batch.run_ffprobe

    def counting(path: Path | str, **kwargs: object) -> dict[str, object]:
        calls.append(Path(path))
        return real(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(batch, "run_ffprobe", counting)
    for expected_calls in (1, 1):
        with Vault.open(default_vault_path(out)) as vault:
            (only,) = run_batch(src, out, OPTIONS, vault=vault).results
        assert only.status is Status.SKIPPED
        assert len(calls) == expected_calls


# --- Vault failures never break a run ---


def test_a_failing_vault_is_turned_off_and_the_run_completes(
    library: Path, tmp_path: Path, bloated: BloatedEncoder, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:

        def broken(*_args: object) -> None:
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(vault, "record_outcome", broken)
        result = run_batch(library, out, OPTIONS, vault=vault)

    assert len(result.results) == 4
    assert result.count(Status.LARGER) == 3
    assert result.vault_warning is not None and "disk I/O error" in result.vault_warning
    assert bloated.calls == 3


def test_a_vault_error_at_start_still_runs_every_file(
    tmp_path: Path, clip_hevc_low: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = one_clip_tree(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:

        def locked(**_kwargs: object) -> int:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(vault, "start_run", locked)
        result = run_batch(src, out, OPTIONS, vault=vault)
    assert [r.status for r in result.results] == [Status.SKIPPED]
    assert result.vault_warning is not None and "locked" in result.vault_warning


# --- Dry runs and interruptions ---


def test_dry_run_creates_no_vault_and_reads_an_existing_one(
    tmp_path: Path, clip_single_audio: Path, bloated: BloatedEncoder
) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    vault_path = default_vault_path(out)
    dry = dataclasses.replace(OPTIONS, dry_run=True)

    assert Vault.open_readonly(vault_path) is None
    (only,) = run_batch(src, out, dry).results
    assert only.status is Status.PLANNED
    assert not out.exists()

    with Vault.open(vault_path) as vault:
        run_batch(src, out, OPTIONS, vault=vault)  # remembers LARGER
    before = vault_path.read_bytes()

    readonly = Vault.open_readonly(vault_path)
    assert readonly is not None
    with readonly:
        (only,) = run_batch(src, out, dry, vault=readonly).results
    assert only.status is Status.LARGER_KNOWN
    with Vault.open(vault_path) as writable:  # even a writable vault is not written by a dry run
        run_batch(src, out, dry, vault=writable)
    assert vault_path.read_bytes() == before


@pytest.mark.slow
def test_ctrl_c_logs_no_outcome_and_no_snapshot(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    vault_path = default_vault_path(out)

    def interrupt(_: Progress) -> None:
        raise KeyboardInterrupt

    with Vault.open(vault_path) as vault:
        result = run_batch(library, out, OPTIONS, BatchHooks(on_progress=interrupt), vault=vault)
    assert result.interrupted
    assert rows(vault_path, "SELECT interrupted, finished_at IS NOT NULL FROM runs") == [(1, 1)]
    assert rows(vault_path, "SELECT COUNT(*) FROM outcomes") == [(0,)]
    assert rows(vault_path, "SELECT COUNT(*) FROM snapshots") == [(0,)]


def test_single_file_run_takes_no_snapshot(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = one_clip_tree(tmp_path, clip_hevc_low)
    one_clip_tree(tmp_path, clip_hevc_low, "another.mp4")  # so the run sees half of the game
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:
        run_batch(src / "Game" / "clip.mp4", out, OPTIONS, vault=vault)
    assert rows(default_vault_path(out), "SELECT COUNT(*) FROM snapshots") == [(0,)]
    assert rows(default_vault_path(out), "SELECT COUNT(*) FROM runs") == [(1,)]


# --- snapshot_rows (pure) ---


def test_snapshot_rows_counts_each_status_per_game(tmp_path: Path) -> None:
    def video(name: str, size: int) -> VideoFile:
        return VideoFile(tmp_path / name, tmp_path / name.split("/")[0], size, 0)

    result = BatchResult(
        dry_run=False,
        results=[
            FileResult(video("B/new.mp4", 1000), Status.COMPRESSED, output_bytes=300),
            FileResult(video("B/old.mp4", 2000), Status.RESUMED, output_bytes=500),
            FileResult(video("B/hevc.mp4", 100), Status.SKIPPED),
            FileResult(video("A/big.mp4", 400), Status.LARGER, output_bytes=450),
            FileResult(video("A/known.mp4", 50), Status.LARGER_KNOWN),
            FileResult(video("A/bad.mp4", 10), Status.FAILED),
            # Put in place of its original: not "skipped", but compressed and swapped.
            FileResult(video("A/swap.mp4", 40), Status.SKIPPED, replaced_original_bytes=100),
        ],
    )
    assert snapshot_rows(result) == [
        GameSnapshot(
            "B", 3, 3100, 2, 3000, 800, skipped=1, larger=0, failed=0, folder=str(tmp_path / "B")
        ),
        GameSnapshot(
            "A", 4, 500, 0, 0, 0, skipped=0, larger=2, failed=1,
            replaced_files=1, replaced_source_bytes=100, replaced_bytes=40,
            folder=str(tmp_path / "A"),
        ),
    ]  # fmt: skip


# --- Several source folders sharing one --out ---------------------------------------------
# Regressions from v0.1, where output paths followed the scanned folder and any existing file
# counted as done.


@pytest.mark.slow
def test_another_clips_output_does_not_count_as_done(
    tmp_path: Path, clip_single_audio: Path, clip_two_audio: Path
) -> None:
    """Two game folders called Game share one folder, so their clips want one path. The copy
    stays the first one's, and even when the list of folders is lost, it is not "done" for the
    second."""
    out = tmp_path / "out"
    run_batch(one_clip_tree(tmp_path / "a", clip_single_audio), out, OPTIONS)
    before = state(out / "Game" / "clip.mp4")
    second = one_clip_tree(tmp_path / "b", clip_two_audio)
    (blocked,) = run_batch(second, out, OPTIONS).results
    assert blocked.status is Status.CONFLICT and str(tmp_path / "a") in blocked.detail
    assert state(out / "Game" / "clip.mp4") == before

    sources_path(out).unlink()
    (only,) = run_batch(second, out, OPTIONS).results
    assert only.status is Status.CONFLICT and "length differs" in only.detail
    assert state(out / "Game" / "clip.mp4") == before


def state(path: Path) -> tuple[bytes, int]:
    return path.read_bytes(), path.stat().st_mtime_ns


@pytest.mark.slow
def test_subfolder_run_recognises_the_library_runs_outputs(
    tmp_path: Path, clip_single_audio: Path
) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio)
    run_batch(src, tmp_path / "out", OPTIONS)
    (only,) = run_batch(src / "Game", tmp_path / "out", OPTIONS).results
    assert only.status is Status.RESUMED


def two_game_tree(tmp_path: Path, clip: Path) -> Path:
    """The same relative name in two game folders."""
    src = tmp_path / "src"
    for game in ("Game One", "Game Two"):
        (src / game).mkdir(parents=True)
        shutil.copy2(clip, src / game / "clip.mp4")
    return src


@pytest.mark.slow
def test_same_name_in_two_game_folders(tmp_path: Path, clip_single_audio: Path) -> None:
    src = two_game_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    assert run_batch(src, out, OPTIONS).count(Status.COMPRESSED) == 2
    assert (out / "Game One" / "clip.mp4").is_file()
    assert (out / "Game Two" / "clip.mp4").is_file()
    assert run_batch(src, out, OPTIONS).count(Status.RESUMED) == 2

    (only,) = run_batch(src / "Game Two", out, OPTIONS).results
    assert only.status is Status.RESUMED
    assert only.video.game == "Game Two"
    assert only.output == (out / "Game Two" / "clip.mp4").resolve()
    assert not (out / "clip.mp4").exists()


@pytest.mark.slow
def test_a_game_folder_first_then_the_collection_above_it(
    tmp_path: Path, clip_single_audio: Path
) -> None:
    """The author's case, an error in v0.4: the same clip goes to the same place either way."""
    src = two_game_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    (first,) = run_batch(src / "Game One", out, OPTIONS).results
    copy = (out / "Game One" / "clip.mp4").resolve()
    assert first.output == copy
    before = state(copy)
    result = run_batch(src, out, OPTIONS)
    assert [r.status for r in result.results] == [Status.RESUMED, Status.COMPRESSED]
    assert state(copy) == before
    assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*.mp4")) == [
        "Game One/clip.mp4",
        "Game Two/clip.mp4",
    ]
    assert run_batch(None, out, OPTIONS).count(Status.RESUMED) == 2  # both folders are listed


def test_a_run_snapshots_the_games_it_saw_completely(tmp_path: Path, clip_hevc_low: Path) -> None:
    """A run on one game updates that game, and never looks like the size of everything."""
    src = two_game_tree(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:
        run_batch(src, out, OPTIONS, vault=vault)
        whole = build_report(vault)
        shutil.copy2(clip_hevc_low, src / "Game One" / "new.mp4")
        run_batch(src / "Game One", out, OPTIONS, vault=vault)
        run_batch(src / "Game One" / "new.mp4", out, OPTIONS, vault=vault)  # one clip of two
        assert [[g.game for g in s.games] for s in vault.snapshots()] == [
            ["Game One"],
            ["Game One", "Game Two"],
        ]
        report = build_report(vault)
    assert whole is not None and report is not None
    assert [(g.game, g.files) for g in report.games] == [("Game One", 2), ("Game Two", 1)]
    size = clip_hevc_low.stat().st_size
    assert [p.totals.source_bytes for p in report.history] == [3 * size, 2 * size]
    assert report.history[0].library_change == size  # not "minus Game Two"


def test_dry_run_records_no_folders(tmp_path: Path, clip_single_audio: Path) -> None:
    src = two_game_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    run_batch(src, out, dataclasses.replace(OPTIONS, dry_run=True))
    assert not out.exists()


# --- Limiting a run to some games or files (the GUI's selection) ---


def test_only_limits_the_run_and_keeps_output_paths(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    dry = dataclasses.replace(OPTIONS, dry_run=True)
    everything = run_batch(library, out, dry)
    some = run_batch(library, out, dry, only=[library / "Game One", library / "Ünïcode Game"])
    assert set(statuses(some)) == {
        "Game One/clip a.mp4",
        "Game One/clip b.mp4",
        "Ünïcode Game/клип 剪辑.mp4",
    }
    planned = {r.video.path: r.output for r in everything.results}
    assert all(planned[r.video.path] == r.output for r in some.results)  # same output paths

    one = run_batch(library, out, dry, only=[library / "Game One" / "clip b.mp4"])
    assert list(statuses(one)) == ["Game One/clip b.mp4"]
    assert run_batch(library, out, dry, only=[]).results == []


def test_a_collections_loose_clips_are_chosen_without_its_games(
    library: Path, tmp_path: Path, clip_single_audio: Path
) -> None:
    """The collection is the game folder of its loose clips, and also holds every other game."""
    loose = library / "loose.mp4"
    shutil.copy2(clip_single_audio, loose)
    out = tmp_path / "out"
    dry = dataclasses.replace(OPTIONS, dry_run=True)
    assert list(statuses(run_batch(library, out, dry, only=[library]))) == [
        "Clips Library/loose.mp4"
    ]
    both = run_batch(library, out, dry, only=[library, library / "Game One" / "clip b.mp4"])
    assert sorted(statuses(both)) == ["Clips Library/loose.mp4", "Game One/clip b.mp4"]

    loose.unlink()  # gone since the scan: the game must not turn into "everything below"
    assert run_batch(library, out, dry, only=[library]).results == []


def test_a_run_on_part_of_a_game_takes_no_snapshot(tmp_path: Path, clip_hevc_low: Path) -> None:
    src = one_clip_tree(tmp_path, clip_hevc_low)
    one_clip_tree(tmp_path, clip_hevc_low, "another.mp4")
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:
        run_batch(src, out, OPTIONS, vault=vault, only=[src / "Game" / "clip.mp4"])
    assert rows(default_vault_path(out), "SELECT COUNT(*) FROM snapshots") == [(0,)]
    assert rows(default_vault_path(out), "SELECT COUNT(*) FROM runs") == [(1,)]


def test_a_run_over_a_chosen_game_updates_its_numbers(tmp_path: Path, clip_hevc_low: Path) -> None:
    """The app compresses chosen games with `only`; a whole game chosen that way counts."""
    src = two_game_tree(tmp_path, clip_hevc_low)
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:
        run_batch(src, out, OPTIONS, vault=vault)
        run_batch(None, out, OPTIONS, vault=vault, only=[src / "Game One"])
        assert len(vault.snapshots()) == 2
