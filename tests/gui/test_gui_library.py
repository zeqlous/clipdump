"""Library page and main window."""

from __future__ import annotations

from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

from clipdump.core.library import marker_path
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages.library import LibraryPage
from clipdump.gui.session import Session

from .conftest import Shown


def wait_idle(qtbot: QtBot, page: LibraryPage, timeout: int = 60_000) -> None:
    qtbot.waitUntil(lambda: not page.busy, timeout=timeout)


def scan(qtbot: QtBot, session: Session, library: Path, out: Path) -> LibraryPage:
    page = LibraryPage(session)
    qtbot.addWidget(page)
    page.library_picker.set_path(library)
    page.out_picker.set_path(out)
    page.scan()
    wait_idle(qtbot, page)
    return page


def cell(page: LibraryPage, row: int, column: int, *, files: bool = False) -> str:
    table = page.files if files else page.games
    item = table.item(row, column)
    assert item is not None
    return item.text()


def test_scan_fills_the_game_table_chart_and_file_list(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path, shown: Shown
) -> None:
    out = tmp_path / "out"
    page = scan(qtbot, session, library, out)

    assert shown.messages == []
    assert session.overview is not None
    assert page.games.rowCount() == 3
    games = {cell(page, r, 0) for r in range(3)}
    assert games == {"Game One", "Ünïcode Game", "Already Small"}
    assert sorted(page.chart.labels()) == sorted(games)
    assert "4 clip(s) in 3 game(s)" in page.status.text()

    page.show_game("Game One")
    assert page.files.rowCount() == 2
    statuses = {cell(page, r, 4, files=True) for r in range(2)}
    assert statuses == {"not compressed"}
    assert {cell(page, r, 1, files=True) for r in range(2)} == {"h264"}
    assert not out.exists()  # scanning wrote nothing
    # The folders are remembered for next time.
    assert (session.library, session.out_dir) == (library, out)


def test_same_library_and_output_folder_is_a_clear_dialog(
    qtbot: QtBot, session: Session, library: Path, shown: Shown
) -> None:
    scan(qtbot, session, library, library)
    (kind, title, message) = shown.messages[0]
    assert kind == "error" and title == "Could not do that"
    assert "different" in message and "Traceback" not in message


def test_a_damaged_marker_is_a_clear_dialog(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path, shown: Shown
) -> None:
    out = tmp_path / "out"
    marker = marker_path(out)
    marker.parent.mkdir(parents=True)
    marker.write_text("{not json", encoding="utf-8")
    scan(qtbot, session, library, out)
    (kind, _title, message) = shown.messages[0]
    assert kind == "error" and "damaged" in message and "Traceback" not in message


def test_a_folder_outside_the_recorded_root_explains_what_to_do(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path, shown: Shown
) -> None:
    out = tmp_path / "out"
    marker = marker_path(out)
    marker.parent.mkdir(parents=True)
    other = tmp_path / "elsewhere"
    other.mkdir()
    marker.write_text(f'{{"version": 1, "library_root": "{other.as_posix()}"}}', "utf-8")
    scan(qtbot, session, library, out)
    (_kind, title, message) = shown.messages[0]
    assert title == "Library and output folder don't match"
    assert "In the app" in message


def test_missing_ffprobe_is_reported_per_file_not_as_a_crash(
    qtbot: QtBot,
    session: Session,
    library: Path,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipdump.core import probe

    monkeypatch.setattr(probe.shutil, "which", lambda _name: None)
    page = scan(qtbot, session, library, tmp_path / "out")
    assert shown.errors == []
    page.show_game("Game One")
    assert {cell(page, r, 4, files=True) for r in range(2)} == {"unreadable"}


def test_choosing_no_folders_asks_for_them(qtbot: QtBot, session: Session, shown: Shown) -> None:
    page = LibraryPage(session)
    qtbot.addWidget(page)
    page.scan()
    assert shown.titles() == ["Choose folders"]
    assert not page.busy


def test_cancelling_a_scan(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path, shown: Shown
) -> None:
    page = LibraryPage(session)
    qtbot.addWidget(page)
    page.library_picker.set_path(library)
    page.out_picker.set_path(tmp_path / "out")
    page.scan()
    page.cancel_task()
    wait_idle(qtbot, page)
    assert shown.errors == []
    # Either the cancel landed (most runs) or the tiny scan had already finished.
    assert "cancelled" in page.status.text() or session.overview is not None


def test_main_window_lists_the_pages_and_closes_cleanly(qtbot: QtBot, session: Session) -> None:
    window = MainWindow(session)
    qtbot.addWidget(window)
    titles = [window.sidebar.item(i).text() for i in range(window.sidebar.count())]
    assert titles[0] == "Library"
    window.close()
