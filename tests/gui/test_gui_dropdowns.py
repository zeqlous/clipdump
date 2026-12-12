"""Every drop-down shows up to 10 entries at once, at the design system's item height."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QComboBox, QWidget
from pytestqt.qtbot import QtBot

import clipdump.gui
from clipdump.core.hwdetect import HardwareReport
from clipdump.core.presets import Encoder
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages import compress, edit
from clipdump.gui.session import Session

from .support import settle

ITEM_HEIGHT = 32  # docs/ux/design-system.md, "Drop-down list"
SHOWN_AT_ONCE = 10
CPU_ONLY = HardwareReport(listed=frozenset({Encoder.CPU}), working=frozenset({Encoder.CPU}))


@pytest.fixture(autouse=True)
def cpu_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opening the pages would otherwise test this machine's encoders."""
    monkeypatch.setattr(compress, "detect_encoders", lambda: CPU_ONLY)
    monkeypatch.setattr(edit, "detect_encoders", lambda: CPU_ONLY)
    monkeypatch.setattr(edit, "detect_export_encoders", lambda _codec: CPU_ONLY)


def test_drop_downs_are_only_built_by_the_shared_helper() -> None:
    """`controls.combo` sets up the list; a combo box made elsewhere would miss that."""
    gui = Path(clipdump.gui.__file__).parent
    made = [
        path.name
        for path in gui.rglob("*.py")
        for _ in range(path.read_text(encoding="utf-8").count("QComboBox("))
    ]
    assert made == ["controls.py"]


def popup_problems(box: QComboBox) -> list[str]:
    box.showPopup()
    QApplication.processEvents()
    view, model = box.view(), box.model()
    viewport = view.viewport()
    problems = []
    if view.verticalScrollBar().maximum() != 0:
        problems.append("has to be scrolled")
    for index in range(box.count()):
        place = view.visualRect(model.index(index, 0))
        label = box.itemText(index)
        if place.height() < ITEM_HEIGHT:
            problems.append(f"{label}: {place.height()} px high")
        if place.top() < 0 or place.bottom() >= viewport.height():
            problems.append(f"{label}: not in the list's visible part")
        if view.fontMetrics().horizontalAdvance(label) + 20 > viewport.width():
            problems.append(f"{label}: cut at the side")
    box.hidePopup()
    return problems


def test_every_drop_down_shows_its_entries_without_scrolling(
    qtbot: QtBot, session: Session
) -> None:
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    boxes = window.findChildren(QComboBox)
    assert len(boxes) >= 8  # the pages build theirs up front; folder cards add more
    for box in boxes:
        page = next(p for p in window.pages if p.isAncestorOf(box))
        window._show(window.pages.index(page))
        settle(qtbot, page)  # entries found in the background must be in before it opens
        parent: QWidget | None = box
        while parent is not None and parent is not page:  # some sit in parts not open yet
            parent.setVisible(True)
            parent = parent.parentWidget()
        QApplication.processEvents()
        assert box.count() == 0 or popup_problems(box) == []  # as the app fills it
        for extra in range(box.count(), SHOWN_AT_ONCE):
            box.addItem(f"Entry {extra}", extra)
        assert popup_problems(box) == []  # and with as many entries as must still fit
    window.close()
