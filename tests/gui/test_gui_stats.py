"""Stats page and its history chart: read-only view of the vault's snapshots."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

from clipdump.core.sources import Kind, Layout, save_layout
from clipdump.core.vault import GameSnapshot, Vault, default_vault_path
from clipdump.gui.history_chart import HistoryChart, Line, nice_ceiling, nice_size_ceiling
from clipdump.gui.pages.stats import StatsPage
from clipdump.gui.session import Session
from clipdump.gui.widgets import accent

from .conftest import Shown

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
GB = 2**30


def game(name: str, files: int, source: int, done: int = 0, out: int = 0) -> GameSnapshot:
    return GameSnapshot(
        game=name, files=files, source_bytes=source, compressed_files=done,
        compressed_source_bytes=source if done else 0, output_bytes=out,
        skipped=0, larger=0, failed=0,
    )  # fmt: skip


def fill(vault_path: Path, src: Path, *runs: list[GameSnapshot]) -> None:
    times: Iterator[datetime] = (T0 + timedelta(days=i) for i in range(100))
    with Vault.open(vault_path, clock=lambda: next(times)) as v:
        for games in runs:
            run = v.start_run(out_dir="o", preset="b", encoder="q", audio="all")
            v.add_snapshot(run, [replace(g, folder=str(src / g.game)) for g in games])


@pytest.fixture
def out(tmp_path: Path, session: Session) -> Path:
    out = tmp_path / "out"
    layout = Layout(out).with_source(tmp_path / "lib", Kind.COLLECTION)
    folders = [tmp_path / "lib" / name for name in ("Valorant", "Elden Ring")]
    save_layout(layout.with_recorded(folders))
    fill(
        default_vault_path(out),
        tmp_path / "lib",
        [game("Valorant", 4, 8 * GB)],
        [game("Valorant", 5, 10 * GB, 2, 1 * GB), game("Elden Ring", 1, 3 * GB)],
        [game("Valorant", 5, 10 * GB, 5, 3 * GB), game("Elden Ring", 2, 6 * GB, 1, GB)],
    )
    session.set_folders(tmp_path / "lib", out)
    return out


def shown_page(qtbot: QtBot, session: Session) -> StatsPage:
    page = StatsPage(session)
    qtbot.addWidget(page)
    page.refresh()
    qtbot.waitUntil(lambda: not page.busy, timeout=10_000)
    return page


def cells(page_table: object, column: int) -> list[str]:
    table = page_table  # QTableWidget
    return [table.item(r, column).text() for r in range(table.rowCount())]  # type: ignore[attr-defined]


def test_shows_games_totals_and_history(
    qtbot: QtBot, session: Session, out: Path, shown: Shown
) -> None:
    page = shown_page(qtbot, session)
    assert shown.messages == []
    assert sorted(cells(page.games, 0)) == ["Elden Ring", "Valorant"]
    assert "Total: 7 file(s), 16.0 GB; 6 compressed" in page.totals.text()
    assert page.history.rowCount() == 3
    assert cells(page.history, 5)[0] == "+3.0 GB"  # 13 GB -> 16 GB
    assert len(page.chart._times) == 3
    assert page.chart._lines[0].values == (8 * GB, 13 * GB, 16 * GB)
    assert [page.game.itemText(i) for i in range(page.game.count())] == [
        "All games", "Valorant", "Elden Ring",
    ]  # fmt: skip


def test_filtering_to_one_game(qtbot: QtBot, session: Session, out: Path) -> None:
    page = shown_page(qtbot, session)
    page.game.setCurrentIndex(page.game.findData("Elden Ring"))
    page.refresh()
    qtbot.waitUntil(lambda: not page.busy, timeout=10_000)
    assert cells(page.games, 0) == ["Elden Ring"]
    assert page.history.rowCount() == 2  # the first snapshot had no Elden Ring
    assert page.game.currentData() == "Elden Ring"


def test_reading_never_creates_or_changes_the_vault(
    qtbot: QtBot, session: Session, tmp_path: Path, shown: Shown
) -> None:
    out = tmp_path / "empty-out"
    session.set_folders(tmp_path / "lib", out)
    page = shown_page(qtbot, session)
    assert "no vault" in page.where.text().lower()
    assert not default_vault_path(out).exists()
    assert shown.messages == []


def test_a_vault_without_snapshots_says_so(qtbot: QtBot, session: Session, tmp_path: Path) -> None:
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)):
        pass
    session.set_folders(tmp_path / "lib", out)
    page = shown_page(qtbot, session)
    assert "No snapshots yet" in page.where.text()


def test_nice_ceiling() -> None:
    assert nice_ceiling(0) == 1.0
    assert nice_ceiling(7) == 10
    assert nice_ceiling(130) == 200
    assert nice_ceiling(2400) == 2500
    assert nice_ceiling(5000) == 5000
    assert nice_size_ceiling(900 * 2**20) == 1000 * 2**20  # prints as 1000.0 MB
    assert nice_size_ceiling(1.3 * GB) == 2 * GB


def test_chart_paints_and_explains_hover(qtbot: QtBot) -> None:
    chart = HistoryChart()
    qtbot.addWidget(chart)
    chart.resize(600, 260)
    chart.grab()  # empty: paints the hint without failing
    times = [T0, T0 + timedelta(days=1), T0 + timedelta(days=5)]
    chart.set_data(times, [Line("Library size", (GB, 2 * GB, 3 * GB), accent)])
    assert not chart.grab().isNull()
    assert "Library size: 2.0 GB" in chart.tooltip_text(1)
    assert chart._index_at(10_000) is None
