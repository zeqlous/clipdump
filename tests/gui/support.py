"""Helpers for GUI tests: waiting for a page, and the "nothing is cut off" check."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType

import pytest
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QWidget,
)
from pytestqt.qtbot import QtBot

from clipdump.core.paths import VIDEO_EXTENSIONS
from clipdump.gui import theme
from clipdump.gui.controls import ElidedText
from clipdump.gui.pages.base import Page
from clipdump.gui.session import Session
from clipdump.gui.steps import Step
from clipdump.gui.table import PAD, Table


def settle(qtbot: QtBot, page: Page, timeout: int = 60_000) -> None:
    """Wait until the page runs nothing in the background any more."""

    def quiet() -> bool:
        return not page.busy and not any(task.isRunning() for task in page._lookups)

    qtbot.waitUntil(quiet, timeout=timeout)
    QApplication.processEvents()  # the results of the last lookup
    qtbot.waitUntil(quiet, timeout=timeout)
    QApplication.processEvents()


def settle_steps(qtbot: QtBot, session: Session) -> None:
    """Wait until the four steps have been read for what is there now."""
    QApplication.processEvents()
    qtbot.waitUntil(lambda: not session.reading_steps, timeout=30_000)
    QApplication.processEvents()


def watch_running(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, name: str, session: Session
) -> list[dict[Step, str]]:
    """What the sidebar said was running each time `module.name` did its work. The question before
    closing only knows what is announced there."""
    seen: list[dict[Step, str]] = []
    real = getattr(module, name)

    def watched(*args: object, **kwargs: object) -> object:
        seen.append(dict(session.running))
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, watched)
    return seen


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


def _advance(font: QFont, content: str) -> int:
    return QFontMetrics(font).horizontalAdvance(content)


def _may_be_shortened(label: ElidedText) -> bool:
    """Only paths and clip names may be shortened; prose in an ElidedText must still fit."""
    content = label.text()
    return "\\" in content or "/" in content or content.lower().endswith(tuple(VIDEO_EXTENSIONS))


def _cut_label(label: QLabel) -> str | None:
    if isinstance(label, ElidedText):
        if _may_be_shortened(label):
            return None
        wide = _advance(label.font(), label.text()) > label.contentsRect().width()
        return f"text shortened ({label.width()} wide)" if wide else None
    if label.wordWrap():
        if label.heightForWidth(label.width()) > label.height() + 1:
            return f"text cut ({label.height()} high)"
        # A single word wider than the label cannot wrap: it is cut at the side.
        widest = max(label.fontMetrics().horizontalAdvance(w) for w in label.text().split())
        return "word cut" if widest > label.contentsRect().width() else None
    widest = max(label.fontMetrics().horizontalAdvance(x) for x in label.text().split("\n"))
    if widest > label.contentsRect().width() or label.sizeHint().width() > label.width() + 1:
        return f"text cut ({label.width()} wide)"
    if label.sizeHint().height() > label.height() + 1:
        return f"text cut ({label.height()} high)"
    return None


def _cut_table(table: Table) -> list[str]:
    """Headings and cells are painted, so they are measured with the fonts the table paints
    them with. Only the cells of the stretching column (names) may be shortened."""
    problems: list[str] = []
    for index, column in enumerate(table.columns):
        section = index + table.model_.offset
        if table.isColumnHidden(section):
            continue
        room = table.columnWidth(section) - 2 * PAD
        arrow = " \u25be" if table.sorted_by == index else ""
        if _advance(theme.font("heading"), column.title + arrow) > room:
            problems.append(f"heading cut: {column.title}")
        if column.stretch:
            if table.columnWidth(section) < 100:
                problems.append(f"column cut: {column.title}")
            continue
        for shown in table.rows:
            font = theme.font("strong" if shown.pinned else "body")
            content = shown.cells[index].text
            if _advance(font, content) > room:
                problems.append(f"cell cut in {column.title}: {content}")
                break
    return problems


def cut_texts(widget: QWidget) -> list[str]:
    """Every text that does not fit where it is shown. Paths and clip names may be shortened
    (ElidedText, and the stretching column of a table), nothing else."""
    problems: list[str] = []
    for label in widget.findChildren(QLabel):
        if label.isVisibleTo(widget) and label.text():
            why = _cut_label(label)
            if why is not None:
                problems.append(f"{why}: {label.text()}")
    for button in widget.findChildren(QAbstractButton):
        if button.isVisibleTo(widget) and button.text():
            hint = button.sizeHint()
            content = button.text().replace("&", "")
            if (
                hint.width() > button.width() + 1
                or hint.height() > button.height() + 1
                or button.fontMetrics().horizontalAdvance(content) > button.width()
            ):
                problems.append(f"button cut: {button.text()}")
    for box in widget.findChildren(QComboBox):
        if not box.isVisibleTo(widget):
            continue
        # Any entry can be chosen, so each must fit the closed box: 40 px go to the padding
        # and the arrow.
        for index in range(box.count()):
            if box.fontMetrics().horizontalAdvance(box.itemText(index)) + 40 > box.width():
                problems.append(f"drop-down cut: {box.itemText(index)}")
    for edit in widget.findChildren(QLineEdit):
        shown = edit.placeholderText()
        if edit.isVisibleTo(widget) and shown:
            needed = edit.fontMetrics().horizontalAdvance(shown) + 20
            if needed > edit.width():
                problems.append(f"field cut: {shown}")
    for table in widget.findChildren(Table):
        if table.isVisibleTo(widget):
            problems += _cut_table(table)
    return problems


def make_names(root: Path, *names: str) -> Path:
    """Files that only have a clip's name: enough for everything that looks at names."""
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    return root.resolve()
