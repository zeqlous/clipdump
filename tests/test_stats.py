"""Tests for clipdump.core.stats: pure aggregation, plus build_report over a tmp vault."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from clipdump.core.stats import StatsError, build_report, history, select_games, total
from clipdump.core.vault import GameSnapshot, Snapshot, Vault, default_vault_path

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def game(name: str, files: int, source: int, done: int = 0, out: int = 0) -> GameSnapshot:
    return GameSnapshot(
        game=name, files=files, source_bytes=source, compressed_files=done,
        compressed_source_bytes=source if done else 0, output_bytes=out,
        skipped=1, larger=0, failed=0,
    )  # fmt: skip


def snap(run_id: int, *games: GameSnapshot) -> Snapshot:
    return Snapshot(run_id, T0 + timedelta(days=run_id), "D:\\Clips", games)


def test_total_sums_every_column() -> None:
    t = total([game("A", 2, 1000, 2, 400), game("B", 1, 500)])
    assert (t.game, t.files, t.source_bytes, t.compressed_files) == ("Total", 3, 1500, 2)
    assert (t.output_bytes, t.saved_bytes, t.skipped) == (400, 600, 2)


def test_select_games_is_case_insensitive() -> None:
    games = [game("Valorant", 1, 1), game("Elden Ring", 1, 1)]
    assert [g.game for g in select_games(games, "elden ring")] == ["Elden Ring"]
    assert select_games(games, None) == games
    assert select_games(games, "nope") == []


def test_history_computes_library_change_newest_first() -> None:
    snapshots = [
        snap(3, game("A", 3, 3000), game("B", 1, 100)),
        snap(2, game("A", 2, 2000)),
        snap(1, game("A", 2, 2500), game("B", 1, 100)),
    ]
    points = history(snapshots)
    assert [p.totals.source_bytes for p in points] == [3100, 2000, 2600]
    assert [p.library_change for p in points] == [1100, -600, None]

    only_b = history(snapshots, "b")  # snapshot 2 has no B, so it is left out
    assert [p.taken_at for p in only_b] == [T0 + timedelta(days=3), T0 + timedelta(days=1)]
    assert [p.library_change for p in only_b] == [0, None]


def fill(vault_path: Path, src: Path, *runs: list[GameSnapshot]) -> None:
    with Vault.open(vault_path) as v:
        for games in runs:
            run = v.start_run(source_root=src, out_dir="o", preset="b", encoder="q", audio="all")
            v.add_snapshot(run, src, games)


def test_build_report_uses_latest_snapshot_and_limits_history(tmp_path: Path) -> None:
    path = default_vault_path(tmp_path / "out")
    src = tmp_path / "src"
    fill(path, src, [game("A", 1, 100)], [game("A", 2, 300)], [game("A", 2, 300), game("B", 1, 50)])

    with Vault.open(path) as v:
        report = build_report(v, history_limit=2)
    assert report is not None
    assert report.source_root == str(src.resolve())
    assert report.other_roots == ()
    assert [g.game for g in report.games] == ["A", "B"]
    assert report.totals.source_bytes == 350
    assert [p.library_change for p in report.history] == [50, 200]  # the oldest still has one

    with Vault.open(path) as v:
        hidden = build_report(v, history_limit=0)
        assert hidden is not None and hidden.history == () and len(hidden.games) == 2
        only_b = build_report(v, game="B")
        assert only_b is not None and [g.game for g in only_b.games] == ["B"]
        with pytest.raises(StatsError, match="no game named 'Z'"):
            build_report(v, game="Z")


def test_build_report_reports_other_roots_and_empty_vault(tmp_path: Path) -> None:
    path = default_vault_path(tmp_path / "out")
    Vault.open(path).close()
    with Vault.open(path) as v:
        assert build_report(v) is None

    fill(path, tmp_path / "old", [game("A", 1, 1)])
    fill(path, tmp_path / "new", [game("N", 1, 1)])
    with Vault.open(path) as v:
        report = build_report(v)
    assert report is not None
    assert report.source_root == str((tmp_path / "new").resolve())
    assert report.other_roots == (str((tmp_path / "old").resolve()),)


def test_a_subfolder_run_does_not_replace_the_library_in_stats(tmp_path: Path) -> None:
    path = default_vault_path(tmp_path / "out")
    library = tmp_path / "lib"
    fill(path, library, [game("A", 2, 200), game("B", 1, 100)])
    fill(path, library / "A", [game("A", 2, 200)])
    with Vault.open(path) as v:
        report = build_report(v)
    assert report is not None
    assert report.source_root == str(library.resolve())
    assert [g.game for g in report.games] == ["A", "B"]
    assert report.other_roots == (str((library / "A").resolve()),)
