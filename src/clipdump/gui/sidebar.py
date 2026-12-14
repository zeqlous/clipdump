"""The buttons of the sidebar: a page's name, and for the four steps a badge and a line that
says where the step stands (the words carry the meaning; color is never the only sign)."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFocusEvent
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QSizePolicy

from clipdump.gui import theme
from clipdump.gui.controls import Badge, column, set_property, set_text, text
from clipdump.gui.steps import NAMES, Step
from clipdump.gui.theme import XS, S


class NavButton(QPushButton):
    """A page in the sidebar. The focus ring only shows for someone using the keyboard: after a
    click the highlighted page already says where you are."""

    def __init__(self, title: str) -> None:
        super().__init__(title)
        self.setProperty("kind", "nav")
        self.setFont(theme.font())
        self.setAutoDefault(False)
        self.setCheckable(True)
        self.setFixedHeight(40)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def focusInEvent(self, event: QFocusEvent) -> None:
        tabbed = event.reason() in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
        )
        set_property(self, "ring", "true" if tabbed else "false")
        super().focusInEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:
        set_property(self, "ring", "false")
        super().focusOutEvent(event)


class StepButton(NavButton):
    """One of the four steps."""

    def __init__(self, step: Step) -> None:
        super().__init__("")
        self.setProperty("step", "true")  # two lines: a taller button
        self.step = step
        self.badge = Badge(int(step))
        self.name = text(NAMES[step])
        self.status = text("", "small")
        self.setAccessibleName(NAMES[step])
        layout = QHBoxLayout(self)
        layout.setContentsMargins(S, XS, XS, XS)
        layout.setSpacing(S)
        layout.addWidget(self.badge)
        layout.addLayout(column(self.name, self.status, gap=0), 1)
        for widget in (self.badge, self.name, self.status):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedHeight(48)

    def show_status(self, words: str, tone: str, look: str) -> None:
        set_text(self.status, words, tone)
        self.badge.show_look(look)
