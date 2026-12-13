"""Savings page and its history chart: the last scan, and a read-only view of the vault."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core.overview import LibraryOverview
from clipdump.core.sources import Kind, Layout, load_layout, save_layout
from clipdump.core.stats import savings_of
from clipdump.core.vault import GameSnapshot, Vault, default_vault_path
from clipdump.gui import theme
from clipdump.gui.charts import HistoryChart, Line, nice_ceiling, nice_size_ceiling
from clipdump.gui.pages.savings import SavingsPage
from clipdump.gui.session import Session
from clipdump.gui.table import Table
from clipdump.gui.words import size, span

from .conftest import Shown
from .support import cut_texts, settle

MakeOverview = Callable[[Session], LibraryOverview]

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
    session.set_out_dir(out)
    return out


def shown_page(qtbot: QtBot, session: Session) -> SavingsPage:
    page = SavingsPage(session)
    qtbot.addWidget(page)
    page.refresh()
    settle(qtbot, page)
    return page


def cells(table: Table, column: int) -> list[str]:
    return [row.cells[column].text for row in table.rows]


def test_shows_games_totals_and_history(
    qtbot: QtBot, session: Session, out: Path, shown: Shown
) -> None:
    page = shown_page(qtbot, session)
    assert shown.messages == []
    assert cells(page.games, 0) == ["All games", "Valorant", "Elden Ring"]
    assert cells(page.games, 1) == ["7", "5", "2"]
    assert cells(page.games, 3) == ["12.0 GB", "7.0 GB", "5.0 GB"]
    assert page.saved.value.text() == "12.0 GB"  # 16 GB of originals, 4 GB of copies
    assert page.compressed.value.text() == "6"
    assert page.compressed.note.text() == "of 7 in 2 games"
    assert page.reduction.note.text() == "16.0 GB became 4.0 GB"
    assert len(page.runs.rows) == 3 and page.runs_tile.value.text() == "3"
    assert len(page.chart._times) == 3
    assert page.chart._lines[0].values == (8 * GB, 13 * GB, 16 * GB)
    assert page.chart._lines[1].values == (0, 9 * GB, 12 * GB)
    assert [page.game.itemText(i) for i in range(page.game.count())] == [
        "All games", "Elden Ring", "Valorant",
    ]  # fmt: skip


def test_filtering_to_one_game(qtbot: QtBot, session: Session, out: Path) -> None:
    page = shown_page(qtbot, session)
    page.game.setCurrentIndex(page.game.findText("Elden Ring"))
    settle(qtbot, page)
    assert cells(page.games, 0) == ["Elden Ring"]
    assert page.saved.value.text() == "5.0 GB"
    assert page.records is not None and page.records.report is not None
    assert len(page.records.report.history) == 2  # the first snapshot had no Elden Ring
    assert "after three compress runs. So far there are 2" in page.chart.empty_text
    assert page.game.currentText() == "Elden Ring"
    assert page.game.count() == 3  # the others can still be chosen
    page.game.setCurrentIndex(0)
    settle(qtbot, page)
    assert len(page.games.rows) == 3


def test_a_game_with_two_folders_is_one_row(
    qtbot: QtBot, session: Session, out: Path, tmp_path: Path
) -> None:
    other = tmp_path / "more" / "Valorant"
    save_layout(load_layout(out).with_source(other, Kind.GAME).with_recorded([other]))
    fill(default_vault_path(out), tmp_path / "more", [game("Valorant", 3, 4 * GB, 3, 1 * GB)])
    session.reload()
    page = shown_page(qtbot, session)
    assert cells(page.games, 0) == ["All games", "Valorant", "Elden Ring"]
    assert cells(page.games, 3) == ["15.0 GB", "10.0 GB", "5.0 GB"]
    page.game.setCurrentIndex(page.game.findText("Valorant"))
    settle(qtbot, page)
    assert page.saved.value.text() == "10.0 GB"
    page.folder.setCurrentIndex(page.folder.findData(str(other)))  # the part in that folder
    settle(qtbot, page)
    assert page.saved.value.text() == "3.0 GB"


def test_the_folder_filter_covers_everything_on_the_page(
    qtbot: QtBot, session: Session, out: Path, tmp_path: Path
) -> None:
    other = tmp_path / "more" / "Fortnite"
    save_layout(load_layout(out).with_source(other, Kind.GAME).with_recorded([other]))
    fill(default_vault_path(out), tmp_path / "more", [game("Fortnite", 3, 4 * GB, 3, 1 * GB)])
    session.reload()
    page = shown_page(qtbot, session)
    assert page.saved.value.text() == "15.0 GB"  # all source folders together
    page.folder.setCurrentIndex(page.folder.findText("Fortnite"))
    settle(qtbot, page)
    assert cells(page.games, 0) == ["Fortnite"]
    assert page.saved.value.text() == "3.0 GB"
    assert [page.game.itemText(i) for i in range(page.game.count())] == ["All games", "Fortnite"]


def test_a_run_over_one_game_updates_its_numbers_and_keeps_the_others(
    qtbot: QtBot, session: Session, out: Path, tmp_path: Path
) -> None:
    """The two v0.4 bugs: the page stayed old after a run, and runs over selected games never
    counted (nor may they count as everything)."""
    page = shown_page(qtbot, session)
    fill(default_vault_path(out), tmp_path / "lib", [game("Elden Ring", 2, 6 * GB, 2, 2 * GB)])
    page.show()
    session.library_changed.emit()  # what every finished run sends
    settle(qtbot, page)
    assert cells(page.games, 0) == ["All games", "Valorant", "Elden Ring"]
    assert cells(page.games, 3) == ["11.0 GB", "7.0 GB", "4.0 GB"]
    assert page.compressed.note.text() == "of 7 in 2 games"
    assert page.chart._lines[0].values[-1] == 16 * GB  # not 6 GB


def test_a_scan_is_preferred_and_every_clip_has_one_status(
    qtbot: QtBot, session: Session, out: Path, make_overview: MakeOverview
) -> None:
    page = shown_page(qtbot, session)
    assert page.can_save.value.text() == "..."
    page.show()
    overview = make_overview(session)
    settle(qtbot, page)
    assert len(page.games.rows) == len(overview.games) + 1
    counted = sum(int(label.text().replace(",", "")) for label in page.counts.values())
    assert counted == len(overview.files)
    total = savings_of(overview.files)
    assert total.saved == total.freed + total.waiting
    assert page.saved.value.text() == size(total.saved)
    assert page.can_save.value.text() == size(total.can_save) != "..."
    assert "Scanned today" in page.purpose_label.text()
    target = overview.games[3]
    page.game.setCurrentIndex(page.game.findText(target.game))
    settle(qtbot, page)
    counted = sum(int(label.text().replace(",", "")) for label in page.counts.values())
    assert counted == target.files


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_nothing_is_cut(
    qtbot: QtBot, qapp: QApplication, session: Session, out: Path, tmp_path: Path,
    make_overview: MakeOverview, dark: bool,
) -> None:  # fmt: skip
    theme.apply(qapp, dark=dark)
    page = shown_page(qtbot, session)
    page.resize(880, 720)  # what the smallest window leaves for a page
    page.show()
    make_overview(session)
    for view in ("games", "runs"):
        page.view.choose(view)
        settle(qtbot, page)
        qtbot.wait(20)
        assert cut_texts(page) == []
    default_vault_path(out).unlink()
    session.library_changed.emit()
    settle(qtbot, page)
    qtbot.wait(20)
    assert page.time.value.text() == "not recorded"
    assert cut_texts(page) == []


def test_reading_never_creates_or_changes_the_vault(
    qtbot: QtBot, session: Session, tmp_path: Path, shown: Shown
) -> None:
    out = tmp_path / "empty-out"
    save_layout(Layout(out).with_source(tmp_path / "lib", Kind.COLLECTION))
    session.set_out_dir(out)
    page = shown_page(qtbot, session)
    assert "log of past runs is not in the output folder" in page.problem_text.text()
    assert page.time.value.text() == page.runs_tile.value.text() == "not recorded"
    assert not default_vault_path(out).exists()
    assert shown.messages == []


def test_a_vault_without_snapshots_says_so(qtbot: QtBot, session: Session, tmp_path: Path) -> None:
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)):
        pass
    save_layout(Layout(out).with_source(tmp_path / "lib", Kind.COLLECTION))
    session.set_out_dir(out)
    page = shown_page(qtbot, session)
    assert page.runs_tile.value.text() == "0"
    assert page.runs_tile.note.text() == "none so far"
    assert "So far there are 0" in page.chart.empty_text


def test_a_broken_vault_does_not_hide_the_rest(
    qtbot: QtBot, session: Session, out: Path, make_overview: MakeOverview, shown: Shown
) -> None:
    default_vault_path(out).write_bytes(b"this is not a database at all" * 50)
    overview = make_overview(session)
    page = shown_page(qtbot, session)
    assert "could not be read" in page.problem_text.text() and not page.problem.isHidden()
    assert page.saved.value.text() == size(savings_of(overview.files).saved)
    assert shown.errors == []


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
    chart.set_data(times, [Line("Library size", (GB, 2 * GB, 3 * GB), "done")])
    assert not chart.grab().isNull()
    assert "Library size: 2.0 GB" in chart.tooltip_text(1)
    assert chart._index_at(10_000) is None


def test_span() -> None:
    assert [span(s) for s in (0, 20, 600, 3900, 360_000)] == [
        "0 min", "less than 1 min", "10 min", "1 h 05 min", "100 h 00 min",
    ]  # fmt: skip
