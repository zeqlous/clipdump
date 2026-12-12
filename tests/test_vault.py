"""Tests for clipdump.core.vault. No ffmpeg needed: every vault lives in pytest's tmp_path."""

from __future__ import annotations

import dataclasses
import os
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from clipdump.core.batch import Status
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.scan import VideoFile
from clipdump.core.vault import (
    LARGER,
    MIGRATIONS,
    SCHEMA_VERSION,
    Fingerprint,
    GameSnapshot,
    Outcome,
    Vault,
    VaultError,
    default_vault_path,
    fingerprint,
    path_key,
    settings_key,
)

FP = Fingerprint(path_key="d:\\clips\\game\\a.mp4", size_bytes=1000, mtime_ns=123)
PROBE = {"format": {"duration": "3.0"}, "streams": [{"codec_type": "video"}]}


@pytest.fixture
def vault_path(tmp_path: Path) -> Path:
    return default_vault_path(tmp_path / "out")


@pytest.fixture
def vault(vault_path: Path) -> Iterator[Vault]:
    with Vault.open(vault_path) as v:
        yield v


# --- Opening, versioning ---


def test_open_creates_folder_and_schema(vault_path: Path) -> None:
    assert vault_path == vault_path.parent.parent / ".clipdump" / "vault.db"
    with Vault.open(vault_path) as v:
        assert v.schema_version == SCHEMA_VERSION == 2
        assert not v.readonly
    assert vault_path.is_file()


def test_reopening_keeps_data(vault_path: Path) -> None:
    with Vault.open(vault_path) as v:
        v.store_probe(FP, PROBE)
    with Vault.open(vault_path) as v:
        assert v.schema_version == SCHEMA_VERSION
        assert v.cached_probe(FP) == PROBE


def test_newer_schema_is_refused(vault_path: Path) -> None:
    Vault.open(vault_path).close()
    conn = sqlite3.connect(vault_path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(VaultError, match="newer clipdump"):
        Vault.open(vault_path)
    with pytest.raises(VaultError, match="newer clipdump"):
        Vault.open_readonly(vault_path)


def test_garbage_file_is_refused(vault_path: Path) -> None:
    vault_path.parent.mkdir(parents=True)
    vault_path.write_bytes(b"definitely not sqlite" * 100)
    with pytest.raises(VaultError, match="not a usable vault"):
        Vault.open(vault_path)
    with pytest.raises(VaultError, match="not a usable vault"):
        Vault.open_readonly(vault_path)


def test_readonly_on_missing_vault_creates_nothing(tmp_path: Path) -> None:
    path = default_vault_path(tmp_path / "out")
    assert Vault.open_readonly(path) is None
    assert not (tmp_path / "out").exists()


def test_readonly_reads_but_refuses_writes(vault_path: Path) -> None:
    with Vault.open(vault_path) as v:
        v.store_probe(FP, PROBE)
    before = vault_path.read_bytes()
    ro = Vault.open_readonly(vault_path)
    assert ro is not None
    with ro:
        assert ro.readonly
        assert ro.cached_probe(FP) == PROBE
        with pytest.raises(VaultError, match="read-only"):
            ro.store_probe(FP, PROBE)
    assert vault_path.read_bytes() == before


def test_readonly_handles_awkward_path_characters(tmp_path: Path) -> None:
    path = default_vault_path(tmp_path / "out #1 50% Ünï")
    Vault.open(path).close()
    ro = Vault.open_readonly(path)
    assert ro is not None
    ro.close()


# --- Fingerprints ---


def test_fingerprint_from_video(tmp_path: Path) -> None:
    clip = tmp_path / "Game" / "a.mp4"
    video = VideoFile(clip, tmp_path / "Game", size_bytes=10, mtime_ns=99)
    assert fingerprint(video) == Fingerprint(path_key(clip), 10, 99)


def test_path_key_is_absolute_and_case_normalised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert path_key("Game/A.mp4") == path_key(tmp_path / "Game" / "A.mp4")
    if os.name == "nt":
        assert path_key(tmp_path / "GAME" / "a.MP4") == path_key(tmp_path / "game" / "A.mp4")


# --- Probe cache ---


def test_probe_cache_hit_and_miss_on_changed_fingerprint(vault: Vault) -> None:
    assert vault.cached_probe(FP) is None
    vault.store_probe(FP, PROBE)
    assert vault.cached_probe(FP) == PROBE

    resized = Fingerprint(FP.path_key, FP.size_bytes + 1, FP.mtime_ns)
    touched = Fingerprint(FP.path_key, FP.size_bytes, FP.mtime_ns + 1)
    assert vault.cached_probe(resized) is None
    assert vault.cached_probe(touched) is None


def test_storing_a_new_version_replaces_the_old_row(vault: Vault, vault_path: Path) -> None:
    vault.store_probe(FP, PROBE)
    touched = Fingerprint(FP.path_key, FP.size_bytes, FP.mtime_ns + 1)
    vault.store_probe(touched, {"format": {}, "streams": []})

    assert vault.cached_probe(FP) is None
    assert vault.cached_probe(touched) == {"format": {}, "streams": []}
    conn = sqlite3.connect(vault_path)
    assert conn.execute("SELECT COUNT(*) FROM probes").fetchone()[0] == 1
    conn.close()


def test_damaged_cache_entry_is_a_miss(vault: Vault, vault_path: Path) -> None:
    vault.store_probe(FP, PROBE)
    conn = sqlite3.connect(vault_path)
    conn.execute("UPDATE probes SET ffprobe_json = '{not json'")
    conn.commit()
    conn.close()
    assert vault.cached_probe(FP) is None


# --- Settings key ---


def test_settings_key_tracks_effective_settings() -> None:
    balanced = get_preset("balanced")
    key = settings_key(balanced, Encoder.QSV, "all")
    assert key == settings_key(balanced, Encoder.QSV, "all")
    assert len(key) == 16
    assert key != settings_key(get_preset("archive"), Encoder.QSV, "all")
    assert key != settings_key(balanced, Encoder.CPU, "all")
    assert key != settings_key(balanced, Encoder.QSV, "first")
    # Calibration tweaks a number but keeps the name: still a different key.
    tuned = dataclasses.replace(balanced, qsv_quality=balanced.qsv_quality + 1)
    assert key != settings_key(tuned, Encoder.QSV, "all")


# --- Runs, outcomes, "larger" memory ---


class FakeClock:
    """Starts at a fixed instant and moves one minute per reading."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(minutes=1)
        return self.now


def outcome(status: str, key: str = "k1", fp: Fingerprint = FP, **extra: object) -> Outcome:
    return Outcome(
        fingerprint=fp,
        game="Game",
        relative="Game/a.mp4",
        status=status,
        preset="balanced",
        encoder="qsv",
        settings_key=key,
        **extra,  # type: ignore[arg-type]
    )


def table(vault_path: Path, sql: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(vault_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_larger_status_matches_batch() -> None:
    assert Status.LARGER.value == LARGER


def test_run_lifecycle_is_logged(vault_path: Path, tmp_path: Path) -> None:
    with Vault.open(vault_path, clock=FakeClock()) as v:
        run = v.start_run(
            out_dir=tmp_path / "out",
            preset="balanced", encoder="qsv", audio="all",
        )  # fmt: skip
        v.finish_run(run, interrupted=True)
    ((started, finished, out_dir, interrupted),) = table(
        vault_path, "SELECT started_at, finished_at, out_dir, interrupted FROM runs"
    )
    assert started == "2026-12-01T09:01:00+00:00"
    assert finished == "2026-12-01T09:02:00+00:00"
    assert out_dir == str((tmp_path / "out").resolve())
    assert interrupted == 1


def test_outcome_stores_ssim_and_output(vault: Vault, vault_path: Path) -> None:
    run = vault.start_run(out_dir="o", preset="b", encoder="q", audio="all")
    vault.record_outcome(
        run,
        outcome("compressed", output_path="o/a.mp4", output_bytes=400, ssim_scores=(0.99, 0.97)),
    )
    ((worst, scores, out_bytes, out_path),) = table(
        vault_path, "SELECT ssim_worst, ssim_scores, output_bytes, output_path FROM outcomes"
    )
    assert out_path == str(Path("o/a.mp4").resolve())  # stored absolute, whatever was given
    assert worst == pytest.approx(0.97)
    assert scores == "[0.99, 0.97]"
    assert out_bytes == 400


def test_larger_is_remembered_per_fingerprint_and_settings(vault_path: Path) -> None:
    with Vault.open(vault_path, clock=FakeClock()) as v:
        run = v.start_run(out_dir="o", preset="b", encoder="q", audio="all")
        v.record_outcome(run, outcome(LARGER, output_bytes=1200))

        record = v.larger_before(FP, "k1")
        assert record is not None
        assert record.recorded_at == datetime(2026, 12, 1, 9, 2, tzinfo=UTC)
        assert (record.preset, record.encoder, record.output_bytes) == ("balanced", "qsv", 1200)

        assert v.larger_before(FP, "other settings") is None
        assert v.larger_before(dataclasses.replace(FP, mtime_ns=124), "k1") is None
        assert v.larger_before(dataclasses.replace(FP, size_bytes=999), "k1") is None


def test_latest_outcome_wins(vault: Vault) -> None:
    run = vault.start_run(out_dir="o", preset="b", encoder="q", audio="all")
    vault.record_outcome(run, outcome(LARGER))
    vault.record_outcome(run, outcome("failed"))  # e.g. a --retry-larger that failed verify
    assert vault.larger_before(FP, "k1") is None
    vault.record_outcome(run, outcome(LARGER))
    assert vault.larger_before(FP, "k1") is not None


def test_readonly_vault_can_answer_larger_lookups(vault_path: Path) -> None:
    with Vault.open(vault_path) as v:
        run = v.start_run(out_dir="o", preset="b", encoder="q", audio="all")
        v.record_outcome(run, outcome(LARGER))
    ro = Vault.open_readonly(vault_path)
    assert ro is not None
    with ro:
        assert ro.larger_before(FP, "k1") is not None
        with pytest.raises(VaultError, match="read-only"):
            ro.start_run(out_dir="o", preset="b", encoder="q", audio="all")


# --- Snapshots ---


def game(name: str, files: int = 2, **counts: int) -> GameSnapshot:
    values: dict[str, Any] = {
        "source_bytes": 1000 * files, "compressed_files": files,
        "compressed_source_bytes": 1000 * files, "output_bytes": 400 * files,
        "skipped": 0, "larger": 0, "failed": 0,
    } | counts  # fmt: skip
    return GameSnapshot(game=name, files=files, **values)


def test_game_snapshot_saving() -> None:
    assert game("A", files=2).saved_bytes == 1200


def test_snapshots_round_trip_newest_first(vault_path: Path, tmp_path: Path) -> None:
    a = game("A", files=3, replaced_files=1, replaced_source_bytes=900, replaced_bytes=300)
    a = dataclasses.replace(a, folder=str(tmp_path / "A"))
    with Vault.open(vault_path, clock=FakeClock()) as v:
        assert v.snapshots() == []
        for games in ([game("A"), game("B", files=1)], [a]):
            run = v.start_run(out_dir="o", preset="b", encoder="q", audio="all")
            v.add_snapshot(run, games)

        history = v.snapshots()
        assert [[g.game for g in s.games] for s in history] == [["A"], ["A", "B"]]
        assert history[0].games == (a,)  # every column, the folder included
        assert a.saved_bytes == 3 * 600 + 600
        assert history[0].taken_at > history[1].taken_at
        assert history[1].games[1] == game("B", files=1)


def test_compress_runs_are_summed_up_without_the_quarantine_log(
    vault_path: Path, tmp_path: Path
) -> None:
    with Vault.open(vault_path, clock=FakeClock()) as v:
        run = v.start_run(out_dir="o", preset="balanced", encoder="qsv", audio="all")
        folder = tmp_path / "Game"
        v.record_outcome(run, outcome("compressed", output_bytes=400, elapsed=60.0))
        v.record_outcome(run, outcome("failed", elapsed=5.0, game_folder=folder))
        v.finish_run(run, interrupted=False)
        killed = v.start_run(out_dir="o", preset="archive", encoder="cpu", audio="all")
        swap = v.start_run(out_dir="o", preset="replace", encoder="-", audio="-")
        v.record_outcome(swap, outcome("replaced", output_bytes=400))
        newest, oldest = v.compress_runs()
    assert (newest.run_id, newest.finished, newest.games) == (killed, False, ())
    assert (oldest.compressed, oldest.failed, oldest.finished) == (1, 1, True)
    assert (oldest.saved_bytes, oldest.elapsed) == (FP.size_bytes - 400, 65.0)
    assert oldest.games == (("Game", ""), ("Game", str(folder.resolve())))


# --- Upgrading a vault made by clipdump 0.4 ---


def test_a_vault_of_version_1_is_upgraded_and_still_understood(
    vault_path: Path, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    vault_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(vault_path)
    conn.executescript(MIGRATIONS[0] + "PRAGMA user_version = 1;")
    conn.execute(
        "INSERT INTO runs VALUES (1, '2026-12-01T09:00:00+00:00', '2026-12-01T09:05:00+00:00',"
        " ?, 'o', 'balanced', 'qsv', 'all', 0)",
        (str(root),),
    )
    conn.execute(
        "INSERT INTO outcomes VALUES (1, 1, ?, 1000, 123, 'Game', 'Game/a.mp4', 'compressed',"
        " 'balanced', 'qsv', 'k1', ?, 400, 0.97, '[0.97]', '', 60.0, '2026-12-01T09:05:00+00:00')",
        (path_key(root / "Game" / "a.mp4"), str(tmp_path / "out" / "Game" / "a.mp4")),
    )
    conn.execute(
        "INSERT INTO snapshots VALUES (1, 1, '2026-12-01T09:05:00+00:00', ?, 'Game',"
        " 1, 1000, 1, 1000, 400, 0, 0, 0)",
        (str(root),),
    )
    conn.commit()
    conn.close()

    with pytest.raises(VaultError, match="needs upgrading"):
        Vault.open_readonly(vault_path)  # reading never changes the file
    with Vault.open(vault_path) as v:
        assert v.schema_version == SCHEMA_VERSION
        (done,) = v.compressed_outputs()
        (snapshot,) = v.snapshots()
        (run,) = v.compress_runs()
    assert done.source == root / "Game" / "a.mp4" and done.output_bytes == 400
    assert snapshot.source_root == str(root)
    assert snapshot.games[0].saved_bytes == 600 and snapshot.games[0].folder == ""
    assert run.games == (("Game", ""),) and run.elapsed == 60.0
