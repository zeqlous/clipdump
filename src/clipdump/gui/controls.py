"""The building blocks every page is made of (docs/ux/design-system.md): text in the six type
roles, cards, buttons, the segmented switch, stat tiles, and row/column layouts on the spacing
grid. Looks come from `theme.py`; no clipdump logic lives here."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QPainter, QPaintEvent, QPen, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QBoxLayout,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from clipdump.gui import theme
from clipdump.gui.theme import XS, L, M, S

# A layout item: a widget, a layout, a number (pixels of space), None (stretch), or
# (widget or layout, stretch factor).
Item = QWidget | QLayout | int | None | tuple[QWidget | QLayout, int]


# --- Text -------------------------------------------------------------------------------------


def text(
    content: str = "",
    role: str = "body",
    tone: str | None = None,
    *,
    wrap: bool = False,
    selectable: bool = False,
) -> QLabel:
    label = QLabel(content)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setProperty("role", role)
    label.setProperty("tone", tone or ("text2" if role == "small" else "text"))
    label.setFont(theme.font(role))  # so size hints are right before the stylesheet is applied
    if wrap:
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    if selectable:
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def set_property(widget: QWidget, name: str, value: object) -> None:
    """Change a property the stylesheet looks at, and have the look follow."""
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def set_text(label: QLabel, content: str, tone: str | None = None) -> None:
    label.setText(content)
    if tone is not None:
        set_property(label, "tone", tone)


class ElidedText(QLabel):
    """One line that is shortened in the middle when there is no room (paths, clip names); the
    full text is in the tooltip then. `text()` always returns the full text."""

    def __init__(self, content: str = "", role: str = "body", tone: str = "text") -> None:
        super().__init__()
        self._full = ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setProperty("role", role)
        self.setProperty("tone", tone)
        self.setFont(theme.font(role))
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setText(content)

    def setText(self, content: str) -> None:
        self._full = content
        self.updateGeometry()
        self._elide()

    def text(self) -> str:
        return self._full

    def sizeHint(self) -> QSize:
        width = self.fontMetrics().horizontalAdvance(self._full) + 2
        return QSize(width, super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:
        return QSize(min(120, self.sizeHint().width()), super().sizeHint().height())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        shown = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideMiddle, max(self.width(), 1)
        )
        super().setText(shown)
        self.setToolTip(self._full if shown != self._full else "")


# --- Layouts ----------------------------------------------------------------------------------


def _fill(layout: QBoxLayout, items: Sequence[Item], gap: int, margins: Sequence[int]) -> None:
    layout.setSpacing(gap)
    layout.setContentsMargins(*margins)
    horizontal = isinstance(layout, QHBoxLayout)
    for item in items:
        stretch = 0
        if isinstance(item, tuple):
            item, stretch = item
        if item is None:
            layout.addStretch(1)
        elif isinstance(item, int):
            layout.addSpacing(item)
        elif isinstance(item, QLayout):
            layout.addLayout(item, stretch)
        elif horizontal and isinstance(item, QAbstractButton | QComboBox | QLineEdit | Segments):
            layout.addWidget(item, stretch, Qt.AlignmentFlag.AlignVCenter)
        else:
            layout.addWidget(item, stretch)


def _margins(margin: int | Sequence[int]) -> Sequence[int]:
    return (margin,) * 4 if isinstance(margin, int) else margin


def row(*items: Item, gap: int = S, margin: int | Sequence[int] = 0) -> QHBoxLayout:
    layout = QHBoxLayout()
    _fill(layout, items, gap, _margins(margin))
    return layout


def column(*items: Item, gap: int = S, margin: int | Sequence[int] = 0) -> QVBoxLayout:
    layout = QVBoxLayout()
    _fill(layout, items, gap, _margins(margin))
    return layout


def centered(left: QLayout, middle: QLayout, right: QLayout, *, gap: int = S) -> QGridLayout:
    """One row whose middle is in the middle of the whole, however wide the sides are (as long
    as there is room; a row with two stretches would only center it between them)."""
    layout = QGridLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(gap)
    for place, (part, stretch) in enumerate(((left, 1), (middle, 0), (right, 1))):
        layout.addLayout(part, 0, place)
        layout.setColumnStretch(place, stretch)
    return layout


def holder(layout: QLayout, *, width: int | None = None) -> QWidget:
    """A plain widget around a layout, so the whole can be hidden or given a width."""
    widget = QWidget()
    widget.setLayout(layout)
    if width is not None:
        widget.setFixedWidth(width)
    return widget


def box(
    look: str,
    *items: Item,
    gap: int = S,
    margin: int | Sequence[int] = L,
    horizontal: bool = False,
) -> QFrame:
    frame = QFrame()
    frame.setProperty("look", look)
    layout = QHBoxLayout(frame) if horizontal else QVBoxLayout(frame)
    _fill(layout, items, gap, _margins(margin))
    return frame


def card(*items: Item, gap: int = S, margin: int | Sequence[int] = L) -> QFrame:
    return box("card", *items, gap=gap, margin=margin)


def rule() -> QFrame:
    line = box("rule", margin=0)
    line.setFixedHeight(1)
    return line


def clear_layout(layout: QLayout) -> None:
    """Remove and delete everything in a layout (to fill it again)."""
    while (item := layout.takeAt(0)) is not None:
        inner = item.layout()
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.deleteLater()
        elif inner is not None:
            clear_layout(inner)


# --- Controls ---------------------------------------------------------------------------------


def button(
    label: str, on_click: Callable[[], object] | None = None, *, kind: str = "", tip: str = ""
) -> QPushButton:
    """`kind`: "primary" (one per page), "link", "compact" (outlined with little padding, for a
    group of small buttons), "play" (round, for the player), or "" for an outlined button."""
    widget = QPushButton(label)
    widget.setProperty("kind", kind)
    widget.setFont(theme.font("strong" if kind == "primary" else "body"))
    widget.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    widget.setAutoDefault(False)
    if kind == "link":
        widget.setCursor(Qt.CursorShape.PointingHandCursor)
    if tip:
        widget.setToolTip(tip)
    if on_click is not None:
        widget.clicked.connect(lambda: on_click())
    return widget


def combo(
    items: Sequence[tuple[str, object]],
    on_change: Callable[[], object] | None = None,
    *,
    width: int | None = None,
) -> QComboBox:
    widget = QComboBox()
    widget.setMaxVisibleItems(10)  # longer lists scroll
    widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
    for label, value in items:
        widget.addItem(label, value)
    if width is not None:
        widget.setMinimumWidth(width)
    if on_change is not None:
        widget.currentIndexChanged.connect(lambda _index: on_change())
    return widget


def choose(widget: QComboBox, value: object) -> None:
    """Select the entry holding `value` (the first one if there is none)."""
    widget.setCurrentIndex(max(widget.findData(value), 0))


def checkbox(label: str, *, checked: bool = False) -> QCheckBox:
    widget = QCheckBox(label)
    widget.setChecked(checked)
    return widget


def field(placeholder: str = "", *, width: int | None = None, content: str = "") -> QLineEdit:
    widget = QLineEdit(content)
    widget.setPlaceholderText(placeholder)
    if width is not None:
        widget.setFixedWidth(width)
    return widget


def labelled(label: str, widget: QWidget) -> QVBoxLayout:
    """A small caption above its control."""
    return column(text(label, "small"), widget, gap=XS)


def progress_bar() -> QProgressBar:
    bar = QProgressBar()
    bar.setTextVisible(False)
    bar.setFixedHeight(8)
    bar.setRange(0, 100)
    return bar


class Segments(QFrame):
    """The switch between the views of a page. `changed` gives the chosen value."""

    changed = Signal(object)

    def __init__(self, options: Sequence[tuple[str, object]]) -> None:
        super().__init__()
        self.setProperty("look", "segments")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._values = [value for _label, value in options]
        self._group = QButtonGroup(self)
        self.buttons: list[QPushButton] = []
        for index, (label, _value) in enumerate(options):
            widget = button(label, kind="segment")
            widget.setCheckable(True)
            widget.setFont(theme.font("strong"))  # wide enough for the bold, chosen look
            self._group.addButton(widget, index)
            self.buttons.append(widget)
        _fill(QHBoxLayout(self), self.buttons, XS, (4, 4, 4, 4))
        self.buttons[0].setChecked(True)
        self._group.idClicked.connect(lambda index: self.changed.emit(self._values[index]))

    @property
    def value(self) -> object:
        return self._values[self._group.checkedId()]

    def choose(self, value: object) -> None:
        """Show `value` as chosen, and tell listeners if it was not already."""
        index = self._values.index(value)
        if index != self._group.checkedId():
            self.buttons[index].setChecked(True)
            self.changed.emit(value)

    def set_label(self, value: object, label: str) -> None:
        self.buttons[self._values.index(value)].setText(label)


class Tile(QFrame):
    """One key number with a caption and a line of explanation."""

    def __init__(self, caption: str, note: str = "") -> None:
        super().__init__()
        self.setProperty("look", "card")
        self.caption = text(caption, "small")
        self.value = text("0", "figure")
        self.note = text(note, "small", wrap=True)
        _fill(QVBoxLayout(self), (self.caption, self.value, self.note), XS, (16, 12, 16, 12))

    def show_value(self, value: str, note: str | None = None, *, tone: str = "text") -> None:
        set_text(self.value, value, tone)
        if note is not None:
            self.note.setText(note)


def tiles(*widgets: Tile) -> QHBoxLayout:
    return row(*((widget, 1) for widget in widgets), gap=L)


class Choice(QFrame):
    """A card with a radio button: one of a few options, with room to explain each. A click
    anywhere on the card chooses it."""

    chosen = Signal()

    def __init__(self, title: str, *content: Item, aside: QLabel | None = None) -> None:
        super().__init__()
        self.setProperty("look", "choice")
        self.setProperty("on", "false")
        self.radio = QRadioButton(title)
        self.radio.setAutoExclusive(False)  # the cards are not siblings; `exclusive` does it
        self.radio.setFont(theme.font())
        self.radio.toggled.connect(self._toggled)
        self.aside = aside
        head: list[Item] = [self.radio, None]
        if aside is not None:
            head.append(aside)
        _fill(QVBoxLayout(self), (row(*head), *content), XS, (11, 7, 11, 11))

    def _toggled(self, on: bool) -> None:
        set_property(self, "on", "true" if on else "false")
        if on:
            self.chosen.emit()

    def mousePressEvent(self, event: object) -> None:
        self.radio.setChecked(True)
        self.radio.setFocus()


def exclusive(choices: Sequence[Choice]) -> None:
    """Make the cards behave as one group: choosing one clears the others."""
    group = QButtonGroup(choices[0])
    group.setExclusive(True)
    for choice in choices:
        group.addButton(choice.radio)


class Swatch(QWidget):
    """The colored square of a legend."""

    def __init__(self, token: str) -> None:
        super().__init__()
        self.token = token
        self.setFixedSize(12, 12)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(theme.color(self.token))
        painter.drawRoundedRect(QRectF(0, 0, 12, 12), 3, 3)


class Badge(QWidget):
    """A step's number in a ring: grey, teal when it is next, with a teal arc while it runs, amber
    when it needs an answer; a tick when done. Never filled: a filled badge looked more like "you
    are here" than the highlight of the open page did."""

    SIZE = 22

    def __init__(self, number: int) -> None:
        super().__init__()
        self.number = number
        self.look = "idle"  # "idle", "next", "running", "done" or "warn"
        self.setFixedSize(self.SIZE, self.SIZE)

    def show_look(self, look: str) -> None:
        self.look = look
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        ring = {"idle": "control", "running": "rest", "warn": "warn"}.get(self.look, "accent")
        painter.setPen(QPen(theme.color(ring), 1.5))
        inside = QRectF(1, 1, self.SIZE - 2, self.SIZE - 2)
        painter.drawEllipse(inside)
        ink = {"idle": "text2", "warn": "warn"}.get(self.look, "accent")
        painter.setPen(QPen(theme.color(ink), 2))
        if self.look == "running":
            painter.drawArc(inside, 90 * 16, -120 * 16)  # Qt counts in 1/16 of a degree
        if self.look == "done":
            tick = [QPointF(6.5, 11.5), QPointF(9.8, 14.8), QPointF(15.8, 8.2)]
            painter.drawPolyline(tick)
            return
        painter.setFont(theme.font("heading"))
        painter.drawText(inside, Qt.AlignmentFlag.AlignCenter, str(self.number))


def legend(*entries: tuple[str, str]) -> QHBoxLayout:
    """(color token, name) pairs."""
    items: list[Item] = []
    for token, name in entries:
        if items:
            items.append(S)
        items += [Swatch(token), text(name, "small")]
    return row(*items, gap=6)


def notice(title: str, *content: Item) -> QFrame:
    """The box for something to check before going on."""
    return box("notice", text(title, "strong"), *content, gap=XS, margin=(L, M, L, M))
