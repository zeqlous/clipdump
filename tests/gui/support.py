"""Helpers for GUI tests: waiting for a page, and the "nothing is cut off" check."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QWidget,
)
from pytestqt.qtbot import QtBot

from clipdump.gui.controls import ElidedText
from clipdump.gui.pages.base import Page
from clipdump.gui.table import Table


def settle(qtbot: QtBot, page: Page, timeout: int = 60_000) -> None:
    """Wait until the page runs nothing in the background any more."""

    def quiet() -> bool:
        return not page.busy and not any(task.isRunning() for task in page._lookups)

    qtbot.waitUntil(quiet, timeout=timeout)
    QApplication.processEvents()  # the results of the last lookup
    qtbot.waitUntil(quiet, timeout=timeout)
    QApplication.processEvents()


def texts(widget: QWidget) -> str:
    """Everything the widget shows, for "is it said somewhere" checks."""
    found = [w.text() for w in widget.findChildren(QLabel) if w.isVisibleTo(widget)]
    found += [w.text() for w in widget.findChildren(QAbstractButton) if w.isVisibleTo(widget)]
    return "\n".join(found)


def press(widget: QWidget, label: str) -> None:
    """Click the visible button called `label`."""
    buttons = [
        b
        for b in widget.findChildren(QAbstractButton)
        if b.text() == label and b.isVisibleTo(widget)
    ]
    assert buttons, f"no button {label!r} in:\n{texts(widget)}"
    assert buttons[0].isEnabled(), f"{label!r} is disabled"
    buttons[0].click()


def cut_texts(widget: QWidget) -> list[str]:
    """Every text that does not fit where it is shown. Paths and clip names may be shortened
    (ElidedText, and the stretching column of a table), nothing else."""
    problems: list[str] = []
    for label in widget.findChildren(QLabel):
        if not label.isVisibleTo(widget) or not label.text() or isinstance(label, ElidedText):
            continue
        if label.wordWrap():
            needed = label.heightForWidth(label.width())
            if needed > label.height() + 1:
                problems.append(f"text cut ({label.height()} < {needed} high): {label.text()}")
        elif label.sizeHint().width() > label.width() + 1:
            problems.append(f"text cut ({label.width()} wide): {label.text()}")
        if label.sizeHint().height() > label.height() + 1 and not label.wordWrap():
            problems.append(f"text cut ({label.height()} high): {label.text()}")
    for button in widget.findChildren(QAbstractButton):
        if button.isVisibleTo(widget) and button.text():
            hint = button.sizeHint()
            if hint.width() > button.width() + 1 or hint.height() > button.height() + 1:
                problems.append(f"button cut: {button.text()}")
    for box in widget.findChildren(QComboBox):
        needed = box.fontMetrics().horizontalAdvance(box.currentText()) + 40
        if box.isVisibleTo(widget) and needed > box.width():
            problems.append(f"drop-down cut: {box.currentText()}")
    for edit in widget.findChildren(QLineEdit):
        shown = edit.placeholderText()
        if edit.isVisibleTo(widget) and shown:
            needed = edit.fontMetrics().horizontalAdvance(shown) + 20
            if needed > edit.width():
                problems.append(f"field cut: {shown}")
    for table in widget.findChildren(Table):
        if not table.isVisibleTo(widget):
            continue
        for index, column in enumerate(table.columns):
            section = index + table.model_.offset
            if table.isColumnHidden(section):
                continue
            needed = 100 if column.stretch else table.needed_width(index)
            if table.columnWidth(section) < needed:
                problems.append(f"column cut: {column.title}")
    return problems


def make_names(root: Path, *names: str) -> Path:
    """Files that only have a clip's name: enough for everything that looks at names."""
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    return root.resolve()
