"""The start screen: the output folders used before, and setting up a new one. Nothing is
scanned from here; opening a folder shows what the last scan found."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame

from clipdump.core.sources import SourcesError, load_layout
from clipdump.gui.controls import (
    ElidedText,
    Item,
    button,
    card,
    clear_layout,
    column,
    row,
    text,
)
from clipdump.gui.pages.base import Page
from clipdump.gui.session import Recent, Session
from clipdump.gui.theme import XS, M
from clipdump.gui.words import listing, moment

SHOWN_SOURCES = 4


def describe_folder(out: Path) -> tuple[str, bool]:
    """(where its clips come from, or why it cannot be opened; whether it can)"""
    if not out.is_dir():
        return "The folder is not there now. Is its drive connected?", False
    try:
        layout = load_layout(out)
    except SourcesError:
        return "Its list of folders could not be read.", True
    if layout.legacy_root is not None:
        return "Made by an older version: it is updated when you open it.", True
    names = [s.path.name or str(s.path) for s in layout.sources]
    if not names:
        return "No clip folders yet.", True
    if len(names) > SHOWN_SOURCES:
        names = [*names[:SHOWN_SOURCES], f"{len(names) - SHOWN_SOURCES} more"]
    return f"Clips from {listing(names)}", True


def opened_words(opened: datetime | None) -> str:
    return f"Last opened {moment(opened)}" if opened else ""


class StartPage(Page):
    title = "Start"
    open_wanted = Signal(object)  # an output folder (Path)
    new_wanted = Signal()

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.recent = column(gap=M)
        self.new_button = button(
            "Add folders for a new setup...", self.new_wanted.emit, kind="primary"
        )
        self.compose(
            "Start",
            "Open a library you used before, or set up a new one. Nothing is scanned until you "
            "ask.",
            self.recent,
            row(self.new_button, None),
        )
        session.folders_changed.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        clear_layout(self.recent)
        recent = self.session.recent()
        if recent:
            self.recent.addWidget(text("Recent output folders", "section"))
        for entry in recent:
            self.recent.addWidget(self._card(entry))

    def _card(self, entry: Recent) -> QFrame:
        out = entry.out
        sources, there = describe_folder(out)
        open_button = button("Open", lambda: self.open_wanted.emit(out))
        open_button.setEnabled(there)
        remove = button(
            "Remove from list",
            lambda: self._remove(out),
            kind="link",
            tip="Only forgets it here. No file is touched.",
        )
        items: list[Item] = [
            row((ElidedText(out.name or str(out), "strong"), 1), remove, open_button),
            ElidedText(str(out), "small", "text2"),
            text(sources, wrap=True) if there else text(sources, tone="warn", wrap=True),
        ]
        if entry.opened is not None:
            items.append(text(opened_words(entry.opened), "small"))
        return card(*items, gap=XS)

    def _remove(self, out: Path) -> None:
        self.session.forget(out)
        self.refresh()
