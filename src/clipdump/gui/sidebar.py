"""The sidebar. The app has two areas, Storage optimization and Clip editing, and the sidebar only
shows the pages of the one that is open, so clip editing never looks like a step of the library.

Exactly one entry is highlighted: the open page (a bar at the left, a tint and a bold name). The
badges of the four steps are outlines, so a step's state never looks like "you are here". The
words under a step carry its state; color is never the only sign."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import Enum

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QFocusEvent, QKeyEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from clipdump.gui import theme
from clipdump.gui.controls import (
    Badge,
    Item,
    button,
    column,
    holder,
    row,
    rule,
    set_property,
    set_text,
    text,
)
from clipdump.gui.steps import NAMES, Step
from clipdump.gui.theme import XL, XS, L, M, S

WIDTH = 232


class Area(Enum):
    """The two halves of the app; the value is the name the user sees."""

    STORAGE = "Storage optimization"
    CLIPS = "Clip editing"

    @property
    def other(self) -> Area:
        return Area.CLIPS if self is Area.STORAGE else Area.STORAGE


class NavButton(QPushButton):
    """A page in the sidebar. The focus ring only shows for someone using the keyboard: after a
    click the highlighted page already says where you are.

    Up and Down only move the ring, and Enter or Space opens the page. Qt's own behavior for a
    group of buttons is to press each one on the way, which opened every page passed."""

    moved = Signal(int)  # -1: to the entry above, 1: to the one below

    def __init__(self, title: str) -> None:
        super().__init__(title)
        self.setProperty("kind", "nav")
        self.setFont(theme.font())
        self.setAutoDefault(False)
        self.setCheckable(True)
        self.setFixedHeight(40)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        match event.key():
            case Qt.Key.Key_Up | Qt.Key.Key_Left:
                self.moved.emit(-1)
            case Qt.Key.Key_Down | Qt.Key.Key_Right:
                self.moved.emit(1)
            case Qt.Key.Key_Return | Qt.Key.Key_Enter:
                self.click()
            case _:
                super().keyPressEvent(event)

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

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self.isChecked():  # the bar that marks the open page, as in a table's chosen row
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.color("accent"))
            painter.drawRoundedRect(QRectF(0, S, 4, self.height() - 2 * S), 2, 2)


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
        layout.setContentsMargins(M, XS, XS, XS)
        layout.setSpacing(S)
        layout.addWidget(self.badge)
        layout.addLayout(column(self.name, self.status, gap=0), 1)
        for widget in (self.badge, self.name, self.status):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedHeight(48)
        self.toggled.connect(self._show_open)

    def _show_open(self, is_open: bool) -> None:
        """The name is a label of its own, so the button's bold text does not reach it."""
        role = "strong" if is_open else "body"
        self.name.setFont(theme.font(role))
        set_property(self.name, "role", role)

    def show_status(self, words: str, tone: str, look: str) -> None:
        set_text(self.status, words, tone)
        self.badge.show_look(look)


class SwitchButton(QPushButton):
    """Leads to the other area. Outlined and in two lines, so it does not look like a page."""

    def __init__(self) -> None:
        super().__init__("")
        self.setProperty("kind", "switch")
        self.setAutoDefault(False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(56)
        self.name = text("", "strong")
        caption = text("Switch to", "small")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(M, XS, XS, XS)
        layout.setSpacing(0)
        for widget in (caption, self.name):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            layout.addWidget(widget)

    def show_area(self, area: Area) -> None:
        self.name.setText(area.value)
        self.setAccessibleName(f"Switch to {area.value}")


class Sidebar(QFrame):
    switch_wanted = Signal(object)  # the Area to go to
    home_wanted = Signal()

    def __init__(self, menus: Mapping[Area, Sequence[Item]], shared: NavButton, brand: str) -> None:
        """`menus`: what each area shows. `shared`: the page both have (Settings)."""
        super().__init__()
        self.setProperty("look", "sidebar")
        self.setFixedWidth(WIDTH)
        self.area = Area.STORAGE
        self.title = text("", "section")
        self._shared = shared
        self._menus: dict[Area, QWidget] = {}
        self._group = QButtonGroup(self)  # one entry is open, whichever area it is in
        self._stack = QStackedWidget()
        for area, items in menus.items():
            menu = holder(column(*items, None, gap=XS))
            self._menus[area] = menu
            self._stack.addWidget(menu)
        self.buttons = [
            item
            for items in (*menus.values(), (shared,))
            for item in items
            if isinstance(item, NavButton)
        ]
        for entry in self.buttons:
            self._group.addButton(entry)
            entry.moved.connect(lambda by, start=entry: self._move_ring(start, by))
        self.work = text("", "small", wrap=True)
        self.work.hide()
        self.switch = SwitchButton()
        self.switch.clicked.connect(lambda: self.switch_wanted.emit(self.area.other))
        self.home = button(
            "\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK} Home",
            self.home_wanted.emit,
            kind="link",
            tip="Ctrl+0",
        )
        layout = column(
            row(self.home, None, text(brand, "small")),
            self.title,
            M,
            (self._stack, 1),
            self.work,
            self.switch,
            XS,
            rule(),
            XS,
            shared,
            gap=XS,
            margin=(L, XL, L, L),
        )
        self.setLayout(layout)
        self.show_area(self.area)

    def show_area(self, area: Area) -> None:
        self.area = area
        self.title.setText(area.value)
        self.switch.show_area(area.other)
        self._stack.setCurrentWidget(self._menus[area])

    def show_work(self, words: str) -> None:
        """What is running in the area that is not shown."""
        self.work.setText(words)
        self.work.setVisible(bool(words))

    def _move_ring(self, start: NavButton, by: int) -> None:
        shown = [
            b for b in self.buttons if b is self._shared or self._menus[self.area].isAncestorOf(b)
        ]
        place = shown.index(start) + by
        if 0 <= place < len(shown):
            # The Tab reason: that is what shows the ring.
            shown[place].setFocus(Qt.FocusReason.TabFocusReason)
