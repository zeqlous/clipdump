"""The whole window: every page at the smallest size, and pages that follow each other's runs."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QFocusEvent, QShortcut
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core.hwdetect import HardwareReport
from clipdump.core.overview import LibraryOverview
from clipdump.core.presets import Encoder
from clipdump.core.sources import Kind, Layout, save_layout
from clipdump.gui import theme
from clipdump.gui.app import read_arguments
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages import edit
from clipdump.gui.pages.add import AddClipsPage
from clipdump.gui.pages.edit import CUT, JOIN, EditPage
from clipdump.gui.pages.folders import FoldersPage
from clipdump.gui.pages.overview import OverviewPage
from clipdump.gui.pages.savings import SavingsPage
from clipdump.gui.pages.settings import SettingsPage
from clipdump.gui.session import Session, _cache_dir, open_settings
from clipdump.gui.sidebar import Area, NavButton
from clipdump.gui.steps import Step

from .conftest import Shown
from .support import cut_texts, press, settle, texts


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
    window.open_editor(JOIN)
    assert cut_texts(window) == [], "join"
    window.open_editor(CUT)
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
    window.show_page(SavingsPage)
    open_page, other = window._button_of(window.savings), window.nav[1]
    assert open_page.property("ring") != "true"  # opened, not tabbed to
    other.setFocus(Qt.FocusReason.TabFocusReason)
    QApplication.sendEvent(other, QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.TabFocusReason))
    assert other.property("ring") == "true"
    QApplication.sendEvent(other, QFocusEvent(QEvent.Type.FocusOut))
    assert other.property("ring") == "false"


@pytest.fixture
def window(qtbot: QtBot, session: Session) -> Iterator[MainWindow]:
    made = MainWindow(session)
    qtbot.addWidget(made)
    made.show()
    made.open_area(Area.STORAGE)
    yield made
    # A window that still has work running refuses to close, and then nobody waits for its threads:
    # Qt ends the whole process if one is still running when Python closes.
    assert made.close()


def highlighted(window: MainWindow) -> list[NavButton]:
    return [b for b in window.nav if b.isChecked()]


def test_each_area_shows_only_its_own_pages(window: MainWindow) -> None:
    assert window.sidebar.title.text() == "Storage optimization"
    shown = texts(window.sidebar)
    assert "Free up space" in shown and "Savings" in shown and "Settings" in shown
    assert "Cut or share" not in shown and "Join clips" not in shown
    window.sidebar.switch.click()
    assert window.sidebar.title.text() == "Clip editing"
    assert window.current_page is window.edit
    shown = texts(window.sidebar)
    assert "Cut or share" in shown and "Join clips" in shown and "Settings" in shown
    for step in window.steps.values():
        assert not step.isVisible()
    assert "Savings" not in shown and "Summary" not in shown


def test_exactly_one_entry_is_highlighted_and_it_is_the_open_page(window: MainWindow) -> None:
    for page in window.pages:
        if page is window.home:
            continue  # it has no sidebar
        window._open(page)
        assert highlighted(window) == [window._button_of(page)], page.title
        assert window._button_of(page).isVisible(), page.title
    window.open_editor(CUT)
    assert highlighted(window) == [window.cut]
    window.open_editor(JOIN)
    assert highlighted(window) == [window.join]
    assert window.edit.title_label.text() == "Join clips" and window.edit.join_box.isVisible()


def test_the_open_steps_name_is_bold(window: MainWindow) -> None:
    """Measured on the painted label: the button's own bold font does not reach it."""
    step = window.steps[Step.COMPRESS]
    assert step.name.fontInfo().weight() < 600
    window.show_page(type(window.compress))
    assert step.name.fontInfo().weight() >= 600
    window.show_page(OverviewPage)
    assert step.name.fontInfo().weight() < 600


def test_switching_areas_comes_back_to_the_page_it_left(window: MainWindow) -> None:
    window.show_page(SavingsPage)
    window.open_area(Area.CLIPS)
    window.join.click()
    window.open_area(Area.STORAGE)
    assert window.current_page is window.savings
    window.open_area(Area.CLIPS)
    assert window.current_page is window.edit and window.join.isChecked()
    # Settings belongs to both: opening it does not leave the area.
    window.show_page(SettingsPage)
    assert window.sidebar.area is Area.CLIPS
    window.sidebar.switch.click()
    assert window.sidebar.area is Area.STORAGE and window.current_page is window.savings


def test_manage_folders_is_a_part_of_step_one(window: MainWindow) -> None:
    assert all("older" not in b.text() for b in window.nav)
    window.show_page(FoldersPage)
    assert window.steps[Step.ADD].isChecked()
    press(window.folders, "\u2039 Add clips")
    assert isinstance(window.current_page, AddClipsPage)
    window.show_page(FoldersPage)
    window.current_page.go_back()  # Esc
    assert isinstance(window.current_page, AddClipsPage)


def test_work_in_the_other_area_stays_visible(window: MainWindow) -> None:
    session, work = window.session, window.sidebar.work
    session.set_running(Step.COMPRESS, "212 of 1,386 done")
    assert not work.isVisible()  # the step itself says it
    assert window.steps[Step.COMPRESS].badge.look == "running"
    window.open_area(Area.CLIPS)
    assert work.isVisible() and work.text() == "Compress: 212 of 1,386 done"
    session.set_clip_job("encoding, 45%")
    assert "encoding" not in work.text()  # the page itself says it
    window.open_area(Area.STORAGE)
    assert work.text() == "Clip editing: encoding, 45%"
    session.set_clip_job("")
    assert not work.isVisible()
    session.set_running(Step.COMPRESS, None)


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_the_longest_work_line_fits(qapp: QApplication, window: MainWindow, dark: bool) -> None:
    theme.apply(qapp, dark=dark)
    window.resize(window.minimumSize())
    window.session.set_running(Step.REVIEW, "Scanning 12,345 of 12,345")
    window.session.set_running(Step.COMPRESS, "12,345 of 12,345 done")
    window.session.set_running(Step.FREE, "12,345 of 12,345 replaced")
    window.session.set_clip_job("pass 2/2 (retry 1 at a lower bitrate), 100%")
    for area in (Area.CLIPS, Area.STORAGE):
        window.open_area(area)
        QApplication.processEvents()
        assert cut_texts(window.sidebar) == [], area
    for step in (Step.REVIEW, Step.COMPRESS, Step.FREE):
        window.session.set_running(step, None)
    window.session.set_clip_job("")


def test_arrows_move_the_ring_and_enter_opens(qtbot: QtBot, window: MainWindow) -> None:
    window.activateWindow()
    first = window.nav[0]
    first.setFocus()
    qtbot.keyClick(first, Qt.Key.Key_Down)
    qtbot.keyClick(window.nav[1], Qt.Key.Key_Down)
    assert window.current_page is window.start  # passing an entry does not open it
    assert highlighted(window) == [first]
    assert window.focusWidget() is window.nav[2] and window.nav[2].property("ring") == "true"
    qtbot.keyClick(window.nav[2], Qt.Key.Key_Return)
    assert window.current_page is window.overview
    # From the last entry of the area to Settings, never into the area that is not shown.
    window.show_page(SavingsPage)
    savings = window._button_of(window.savings)
    qtbot.keyClick(savings, Qt.Key.Key_Down)
    assert window.focusWidget() is window._button_of(window.settings)


def test_an_open_clip_takes_the_keys_at_once(
    qtbot: QtBot, window: MainWindow, clip_keyframes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    only_cpu = HardwareReport(listed=frozenset({Encoder.CPU}), working=frozenset({Encoder.CPU}))
    monkeypatch.setattr(edit, "detect_encoders", lambda: only_cpu)
    monkeypatch.setattr(edit, "detect_export_encoders", lambda _codec: only_cpu)
    window.open_editor(CUT)
    assert window.focusWidget() is window.cut  # nothing to play yet
    window.edit.open_clip(clip_keyframes)
    settle(qtbot, window.edit)
    assert window.focusWidget() is window.edit.player
    window.open_area(Area.STORAGE)
    window.open_area(Area.CLIPS)
    assert window.focusWidget() is window.edit.player


def test_every_entry_opens_its_page_and_has_no_shortcut(window: MainWindow) -> None:
    for button in window.nav:
        button.click()
        assert highlighted(window) == [button]
    # The author found keys for pages unnecessary (2026-12-27).
    keys = {s.key().toString() for s in window.findChildren(QShortcut)}
    assert keys == {"Ctrl+F", "Esc"}


def test_a_test_profile_keeps_its_own_settings() -> None:
    """Only names are compared: nothing is written to the real settings."""
    assert read_arguments(["app"]) == ("", [], ["app"])
    assert read_arguments(["app", "--profile", "test", "-style", "x"]) == (
        "test", [], ["app", "-style", "x"],
    )  # fmt: skip
    with pytest.raises(SystemExit):
        read_arguments(["app", "--profile", "..\\x"])
    usual, test = open_settings(), open_settings("test")
    assert usual.fileName() != test.fileName()
    assert _cache_dir(usual).name == "scans" and _cache_dir(test).name == "scans-test"
