"""Tests for clipdump.core.stats: pure aggregation, plus build_report over a tmp vault."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from clipdump.core.analyze import FileAnalysis
from clipdump.core.overview import FileState, FileStatus, summarize
from clipdump.core.quarantine import Entry, State
from clipdump.core.scan import VideoFile
from clipdump.core.sources import Kind, Layout
from clipdump.core.stats import (
    STATUS_GROUPS,
    StatsError,
    build_report,
    count_by_status,
    history,
    place,
    savings_by_game,
    savings_by_game_of_report,
    savings_of,
    select_games,
    total,
)
from clipdump.core.vault import (
    Fingerprint,
    GameSnapshot,
    Outcome,
    Snapshot,
    Vault,
    default_vault_path,
)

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
            run = v.start_run(
                source_root=str(src), out_dir="o", preset="b", encoder="q", audio="all"
            )
            v.add_snapshot(run, games, source_root=str(src))


def test_build_report_uses_latest_snapshot_and_limits_history(tmp_path: Path) -> None:
    path = default_vault_path(tmp_path / "out")
    src = tmp_path / "src"
    fill(path, src, [game("A", 1, 100)], [game("A", 2, 300)], [game("A", 2, 300), game("B", 1, 50)])

    with Vault.open(path) as v:
        report = build_report(v, history_limit=2)
    assert report is not None
    assert len(report.runs) == 3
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


def test_a_game_is_found_whatever_its_capitals_also_in_old_runs(tmp_path: Path) -> None:
    """Runs by clipdump 0.4 know a game by its name only."""
    vault_path = tmp_path / "vault.db"
    fill(vault_path, tmp_path / "src", [game("Hades", 1, 1000), game("Doom", 1, 10)])
    with Vault.open(vault_path) as v:
        run = v.start_run(out_dir="o", preset="b", encoder="q", audio="all")
        fp = Fingerprint("k", 1000, 1)
        v.record_outcome(
            run,
            Outcome(
                fingerprint=fp, game="Hades", relative="Hades/a.mp4", status="compressed",
                preset="b", encoder="q", settings_key="s", output_bytes=400,
            ),
        )  # fmt: skip
        for name, runs in (("Hades", 1), ("hades", 1), ("doom", 0)):
            report = build_report(v, game=name)
            assert report is not None and len(report.runs) == runs, name


def test_build_report_covers_every_folder_ever_recorded(tmp_path: Path) -> None:
    """Version 0.4 showed only the library root of the latest snapshot."""
    path = default_vault_path(tmp_path / "out")
    Vault.open(path).close()
    with Vault.open(path) as v:
        assert build_report(v) is None

    fill(path, tmp_path / "old", [game("A", 1, 100)])
    fill(path, tmp_path / "new", [game("A", 1, 30)])  # another game with the same name
    with Vault.open(path) as v:
        report = build_report(v)
        only_new = build_report(v, source=tmp_path / "new")
    assert report is not None and only_new is not None
    assert [g.source_bytes for g in report.games] == [100, 30]
    assert [p.totals.source_bytes for p in report.history] == [130, 100]
    assert only_new.totals.source_bytes == 30


def test_games_a_run_did_not_look_at_keep_their_last_numbers(tmp_path: Path) -> None:
    def seen(run_id: int, *games: GameSnapshot) -> Snapshot:
        placed = tuple(dataclasses.replace(g, folder=str(tmp_path / g.game)) for g in games)
        return Snapshot(run_id, T0 + timedelta(days=run_id), "", placed)

    snapshots = [
        seen(3, game("B", 1, 150)),
        seen(2, game("A", 3, 3000, 3, 1000)),
        seen(1, game("A", 2, 2000), game("B", 1, 100)),
    ]
    points = history(snapshots)
    assert [p.totals.source_bytes for p in points] == [3150, 3100, 2100]
    assert [p.totals.saved_bytes for p in points] == [2000, 2000, 0]
    assert [p.library_change for p in points] == [50, 1000, None]
    assert [p.totals.source_bytes for p in history(snapshots, "b")] == [150, 100]


def test_old_snapshots_are_read_under_todays_game_folders(tmp_path: Path) -> None:
    """v0.4 with one game as its library root counted each subfolder as a game of its own."""
    anno, gone = tmp_path / "Anno 1800", tmp_path / "Captures" / "Gone"
    (anno / "2025").mkdir(parents=True)
    gone.parent.mkdir()
    old = Snapshot(1, T0, str(anno), (game("2025", 2, 200), game("Anno 1800", 1, 50)))
    other = Snapshot(2, T0, str(gone.parent), (game("Gone", 1, 999),))
    layout = Layout(tmp_path / "out").with_source(anno, Kind.GAME)
    layout = layout.with_source(gone.parent, Kind.COLLECTION).with_name(anno, "Anno")
    first, second = place([old, other], layout)
    assert [(g.game, g.files, g.source_bytes) for g in first.games] == [("Anno", 3, 250)]
    assert second.games == ()  # deleted since, while its source folder is still there


def test_savings_add_up(tmp_path: Path) -> None:
    def status(size: int, state: FileState, **kwargs: Any) -> FileStatus:
        video = VideoFile(tmp_path / "G" / "a.mp4", tmp_path / "G", size, 0)
        return FileStatus(FileAnalysis(video, estimated_bytes=size // 2), state, **kwargs)

    files = [
        status(1000, FileState.COMPRESSED, output_bytes=600),
        status(300, FileState.REPLACED, original_bytes=1000),
        status(200, FileState.REPLACED, original_bytes=1000, original_deleted=True),
        status(500, FileState.TO_DO),
        status(70, FileState.LARGER),
        status(70, FileState.CONFLICT),
    ]
    s = savings_of(files)
    assert (s.clips, s.compressed, s.original_bytes, s.copy_bytes) == (6, 3, 3000, 1100)
    assert (s.saved, s.freed, s.waiting, s.can_save) == (1900, 800, 1100, 250)
    assert s.reduction == pytest.approx(1900 / 3000)
    assert savings_of([]).reduction == 0.0
    counts = count_by_status(files)
    assert list(counts.values()) == [1, 1, 2, 0, 0, 1, 1] and sum(counts.values()) == len(files)
    assert {state for group in STATUS_GROUPS.values() for state in group} == set(FileState)


# --- Games with several folders ---------------------------------------------------------------


def test_old_numbers_follow_a_merge_and_a_separation(tmp_path: Path) -> None:
    """Snapshots are kept per folder. What a game's folders had adds up under today's name."""
    folders = [tmp_path / name for name in ("A/Valheim", "B/Valheim modded", "C/Hades")]
    layout = Layout(tmp_path / "out")
    for folder in folders:
        folder.mkdir(parents=True)
        layout = layout.with_source(folder, Kind.GAME)
    layout = layout.with_recorded(folders)
    main, modded, hades = folders
    path = default_vault_path(layout.out_dir)
    rows = [game("Valheim", 2, 1000, 2, 400), game("Valheim modded", 3, 600, 3, 100)]
    placed = [
        dataclasses.replace(row, folder=str(folder))
        for row, folder in zip([*rows, game("Hades", 1, 50)], folders, strict=True)
    ]
    with Vault.open(path) as v:
        for some in (placed, placed[:1]):  # the second run only looked at Valheim
            v.add_snapshot(v.start_run(out_dir="o", preset="b", encoder="q", audio="all"), some)

        apart = build_report(v, layout)
        merged = layout.merged([main, modded], "Valheim")
        together = build_report(v, merged)
        one = build_report(v, merged, game="valheim")
        inside = build_report(v, merged, source=modded)
        again = build_report(v, merged.separated(modded))
    assert apart and together and one and inside and again
    assert {g.game: g.source_bytes for g in apart.games} == {
        "Valheim": 1000, "Valheim modded": 600, "Hades": 50,
    }  # fmt: skip
    assert {g.game: g.source_bytes for g in together.games} == {"Valheim": 1600, "Hades": 50}
    assert together.totals == apart.totals and together.history == apart.history
    assert [(g.files, g.saved_bytes) for g in one.games] == [(5, 1100)]
    assert [p.totals.source_bytes for p in one.history] == [1600, 1600]
    assert [(g.game, g.source_bytes) for g in inside.games] == [("Valheim", 600)]
    assert again.games == apart.games

    (valheim, other) = savings_by_game_of_report(together, [])
    assert valheim.folders == (str(main), str(modded)) and other.folders == (str(hades),)
    assert valheim.savings.saved == 1100


def test_deleted_originals_count_for_every_folder_of_a_game(tmp_path: Path) -> None:
    folders = [tmp_path / "A" / "Valheim", tmp_path / "B" / "Valheim"]
    layout, rows, purged = Layout(tmp_path / "out"), [], []
    for number, folder in enumerate(folders):
        folder.mkdir(parents=True)
        (folder / "a.mp4").write_bytes(b"x")
        layout = layout.with_source(folder, Kind.GAME)
        swapped = dataclasses.replace(
            game("Valheim", 1, 40), folder=str(folder), replaced_files=1,
            replaced_source_bytes=100, replaced_bytes=40,
        )  # fmt: skip
        rows.append(swapped)
        clip = str(folder / "a.mp4")
        purged.append(
            Entry(str(number), clip, clip, clip, clip, 100, 40, 0, T0.isoformat(), State.PURGED)
        )
    with Vault.open(default_vault_path(layout.out_dir)) as v:
        v.add_snapshot(v.start_run(out_dir="o", preset="b", encoder="q", audio="all"), rows)
        report = build_report(v, layout)
    assert report is not None and len(report.games) == 1
    (only,) = savings_by_game_of_report(report, purged)
    assert (only.savings.saved, only.savings.freed) == (120, 120)


def test_the_savings_of_a_scan_add_up_the_folders_of_a_game(tmp_path: Path) -> None:
    files = []
    for folder in (tmp_path / "A" / "Valheim", tmp_path / "B" / "valheim"):
        video = VideoFile(folder / "a.mp4", folder, 100, 0, "Valheim")
        files.append(FileStatus(FileAnalysis(video), FileState.COMPRESSED, output_bytes=40))
    (only,) = savings_by_game(summarize(files), files)
    assert (only.savings.clips, only.savings.saved, len(only.folders)) == (2, 120, 2)


def test_a_folder_without_a_usable_name_is_not_added_to_a_game(tmp_path: Path) -> None:
    """`Valheim` is the name the user gave to another folder, so this one is not that game."""
    named, rival = tmp_path / "Recordings", tmp_path / "Old" / "Valheim"
    layout = Layout(tmp_path / "out")
    for folder in (named, rival):
        folder.mkdir(parents=True)
        layout = layout.with_source(folder, Kind.GAME)
    layout = layout.with_name(named, "Valheim")
    rows = [
        dataclasses.replace(game("Valheim", 1, size), folder=str(folder))
        for size, folder in ((100, named), (30, rival))
    ]
    with Vault.open(default_vault_path(layout.out_dir)) as v:
        v.add_snapshot(v.start_run(out_dir="o", preset="b", encoder="q", audio="all"), rows)
        report = build_report(v, layout)
    assert report is not None
    assert [(g.folder, g.source_bytes) for g in report.games] == [
        (str(named), 100),
        (str(rival), 30),
    ]
