"""The whole window: every page at the smallest size, and pages that follow each other's runs."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QFocusEvent
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core.overview import LibraryOverview
from clipdump.core.sources import Kind, Layout, save_layout
from clipdump.gui import theme
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages.edit import EditPage
from clipdump.gui.pages.overview import OverviewPage
from clipdump.gui.pages.settings import SettingsPage
from clipdump.gui.session import Session

from .conftest import Shown
from .support import cut_texts, press, settle


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_no_page_cuts_text_or_scrolls_sideways_at_the_smallest_size(
    qtbot: QtBot,
    qapp: QApplication,
    session: Session,
    tmp_path: Path,
    make_overview: Callable[[Session], LibraryOverview],
    shown: Shown,
    dark: bool,
) -> None:
    theme.apply(qapp, dark=dark)
    clips, out = tmp_path / "Captures", tmp_path / "out"
    clips.mkdir()
    save_layout(Layout(out).with_source(clips, Kind.COLLECTION))
    session.set_out_dir(out)
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.resize(window.minimumSize())
    window.show()
    window.show_page(OverviewPage)
    assert cut_texts(window) == [], "not scanned yet"
    make_overview(session)
    for index, page in enumerate(window.pages):
        window._show(index)
        settle(qtbot, page)
        qtbot.wait(20)
        assert cut_texts(window) == [], page.title
        body = page.scroller.widget()
        assert body is not None
        assert body.minimumSizeHint().width() <= page.scroller.viewport().width(), page.title
    # The player's row with the longest times it can show: an hour, zoomed in.
    window.show_page(EditPage)
    edit_page = window.page(EditPage)
    assert isinstance(edit_page, EditPage)
    player = edit_page.player
    player._duration_changed(3_600_000)
    player._show_position(3_599_999)
    player.timeline.zoom_in()
    QApplication.processEvents()
    assert cut_texts(window) == [], "player, one hour, zoomed"
    assert window.size() == window.minimumSize()  # no page forced it wider
    assert shown.errors == []
    window.close()


def test_the_theme_is_chosen_on_the_settings_page_and_remembered(
    qtbot: QtBot, qapp: QApplication, session: Session
) -> None:
    theme.install(qapp)  # listens to Windows, as in the app
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    page = window.page(SettingsPage)
    assert isinstance(page, SettingsPage)
    window.show_page(SettingsPage)
    assert page.theme.value == "system"
    try:
        press(page, "Dark")
        assert theme.is_dark() and session.theme == "dark"
        qapp.styleHints().colorSchemeChanged.emit(Qt.ColorScheme.Light)
        assert theme.is_dark()  # a chosen theme ignores Windows
        press(page, "Light")
        assert not theme.is_dark()
        press(page, "System")
        qapp.styleHints().colorSchemeChanged.emit(Qt.ColorScheme.Dark)
        assert theme.is_dark() and session.theme == "system"
    finally:
        theme.set_mode(qapp, "system")
        theme.apply(qapp, dark=False)
    again = SettingsPage(session)
    qtbot.addWidget(again)
    assert again.theme.value == "system"
    window.close()


def test_the_focus_ring_is_for_the_keyboard(qtbot: QtBot, session: Session) -> None:
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    open_page, other = window.nav[window.stack.currentIndex()], window.nav[1]
    assert open_page.property("ring") != "true"  # opened, not tabbed to
    other.setFocus(Qt.FocusReason.TabFocusReason)
    QApplication.sendEvent(other, QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.TabFocusReason))
    assert other.property("ring") == "true"
    QApplication.sendEvent(other, QFocusEvent(QEvent.Type.FocusOut))
    assert other.property("ring") == "false"
