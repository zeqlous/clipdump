"""Small reusable widgets: sortable tables, a folder/file picker, theme-aware colors, and the
size-per-game bar chart. Presentation only: no clipdump logic lives here."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QMouseEvent, QPainter, QPaintEvent, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolTip,
    QWidget,
)

from clipdump.core.units import format_size

# --- Colors -----------------------------------------------------------------------------------

# Categorical slot 1 (blue) of the reference chart palette, stepped for each surface.
_ACCENT_LIGHT = "#257de0"
_ACCENT_DARK = "#338ced"
# Second series (orange), for the stats chart.
_SECOND_LIGHT = "#f47230"
_SECOND_DARK = "#e76624"


def is_dark(widget: QWidget) -> bool:
    return widget.palette().color(QPalette.ColorRole.Window).lightness() < 128


def accent(widget: QWidget) -> QColor:
    return QColor(_ACCENT_DARK if is_dark(widget) else _ACCENT_LIGHT)


def second_series(widget: QWidget) -> QColor:
    return QColor(_SECOND_DARK if is_dark(widget) else _SECOND_LIGHT)


def neutral(widget: QWidget) -> QColor:
    """The "rest of the bar" gray: visible on the surface, clearly not a data color."""
    return QColor("#5a5a5a") if is_dark(widget) else QColor("#d0d0d0")


def warning_color(widget: QWidget) -> QColor:
    return QColor("#f2a600") if is_dark(widget) else QColor("#a35d00")


def error_color(widget: QWidget) -> QColor:
    return QColor("#eb6263") if is_dark(widget) else QColor("#c62828")


# --- Tables -----------------------------------------------------------------------------------


class SortItem(QTableWidgetItem):
    """A cell that shows text but sorts by a separate key (bytes, seconds...)."""

    def __init__(self, text: str, key: object = None) -> None:
        super().__init__(text)
        self._key = text.casefold() if key is None else key
        self.setFlags(self.flags() & ~Qt.ItemFlag.ItemIsEditable)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, SortItem):
            mine, theirs = self._key, other._key
            if type(mine) is type(theirs):
                return mine < theirs  # type: ignore[operator]
            return str(mine) < str(theirs)
        return super().__lt__(other)


@dataclass(frozen=True, slots=True)
class Cell:
    text: str
    key: object = None  # sort key; None sorts by the text
    tooltip: str = ""
    numeric: bool = False  # right-aligned
    color: QColor | None = None


def size_cell(size: int | None) -> Cell:
    return Cell("-" if size is None else format_size(size), size or 0, numeric=True)


def count_cell(count: int) -> Cell:
    return Cell(str(count) if count else "-", count, numeric=True)


def make_table(headers: Sequence[str], *, stretch: int | None = None) -> QTableWidget:
    """A read-only, sortable table that selects whole rows. Columns fit their contents;
    column `stretch` (default: the last) takes the spare width."""
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(list(headers))
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setAlternatingRowColors(True)
    table.setSortingEnabled(True)
    table.verticalHeader().setVisible(False)
    # One line per row: elide in the middle so a path keeps its file name visible.
    table.setWordWrap(False)
    table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    if stretch is None:
        header.setStretchLastSection(True)
    else:
        header.setSectionResizeMode(stretch, QHeaderView.ResizeMode.Stretch)
    table.verticalHeader().setDefaultSectionSize(table.fontMetrics().height() + 8)
    header.setHighlightSections(False)
    return table


def fill_table(
    table: QTableWidget, rows: Sequence[Sequence[Cell]], *, data: Sequence[object] = ()
) -> None:
    """Replace the table's rows. `data[i]` (optional) is stored on row i's first cell under
    Qt.UserRole, so a selection can be mapped back to the object it shows."""
    sorting = table.isSortingEnabled()
    table.setSortingEnabled(False)
    table.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            item = SortItem(cell.text, cell.key)
            if cell.numeric:
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if cell.tooltip:
                item.setToolTip(cell.tooltip)
            if cell.color is not None:
                item.setForeground(cell.color)
            if c == 0 and r < len(data):
                item.setData(Qt.ItemDataRole.UserRole, data[r])
            table.setItem(r, c, item)
    table.setSortingEnabled(sorting)


def selected_data(table: QTableWidget) -> list[object]:
    rows = sorted({index.row() for index in table.selectedIndexes()})
    found = []
    for row in rows:
        item = table.item(row, 0)
        if item is not None:
            found.append(item.data(Qt.ItemDataRole.UserRole))
    return found


# --- Path picker ------------------------------------------------------------------------------


class PathPicker(QWidget):
    """A path field with a Browse button. `changed` fires when the user edits or picks."""

    changed = Signal()

    def __init__(self, caption: str, *, folder: bool = True, placeholder: str = "") -> None:
        super().__init__()
        self._caption = caption
        self._folder = folder
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(placeholder)
        self.edit.editingFinished.connect(self.changed.emit)
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.edit, 1)
        layout.addWidget(browse)

    @property
    def path(self) -> Path | None:
        text = self.edit.text().strip().strip('"')
        return Path(text) if text else None

    def set_path(self, path: Path | None) -> None:
        self.edit.setText(str(path) if path else "")

    def _browse(self) -> None:
        start = str(self.path or "")
        if self._folder:
            chosen = QFileDialog.getExistingDirectory(self, self._caption, start)
        else:
            chosen, _ = QFileDialog.getOpenFileName(self, self._caption, start)
        if chosen:
            self.set_path(Path(chosen))
            self.changed.emit()


# --- Size per game chart ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Bar:
    label: str
    total: int  # bytes on disk
    part: int  # bytes of compressed files (drawn in the accent color)
    tooltip: str = ""


class SizeBars(QWidget):
    """Horizontal bars, one per game, largest first: total size on disk, with the share of
    it that is already compressed in the accent color. A legend sits on top; each bar is
    labelled with its size and compressed share; hovering shows the details."""

    activated = Signal(str)  # a bar's label was double-clicked

    ROW = 24
    BAR = 14
    TOP = 28  # room for the legend

    def __init__(self) -> None:
        super().__init__()
        self._bars: list[Bar] = []
        self.setMouseTracking(True)
        self.setMinimumWidth(320)

    def set_bars(self, bars: Sequence[Bar]) -> None:
        self._bars = sorted(bars, key=lambda b: b.total, reverse=True)
        self.updateGeometry()
        self.setMinimumHeight(self.sizeHint().height())
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(480, self.TOP + max(len(self._bars), 1) * self.ROW + 8)

    def _label_width(self) -> int:
        metrics = QFontMetrics(self.font())
        widest = max((metrics.horizontalAdvance(b.label) for b in self._bars), default=60)
        return min(widest + 12, max(self.width() // 3, 90))

    def _row_at(self, pos: QPoint) -> int | None:
        row = (pos.y() - self.TOP) // self.ROW
        return row if 0 <= row < len(self._bars) and pos.y() >= self.TOP else None

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        text = self.palette().color(QPalette.ColorRole.WindowText)
        muted = self.palette().color(QPalette.ColorRole.PlaceholderText)
        metrics = QFontMetrics(self.font())
        fill, rest = accent(self), neutral(self)

        # Legend
        x = 4
        for color, name in ((fill, "Compressed"), (rest, "Not compressed")):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(QRect(x, 8, 12, 12), 2, 2)
            painter.setPen(text)
            painter.drawText(x + 18, 8 + metrics.ascent() - 1, name)
            x += 18 + metrics.horizontalAdvance(name) + 16

        if not self._bars:
            painter.setPen(muted)
            painter.drawText(4, self.TOP + metrics.ascent(), "Scan a library to see its games.")
            return

        label_w = self._label_width()
        value_w = metrics.horizontalAdvance("999.9 GB · 100%") + 12
        track_w = max(self.width() - label_w - value_w - 8, 40)
        largest = max(b.total for b in self._bars) or 1
        for i, bar in enumerate(self._bars):
            top = self.TOP + i * self.ROW
            mid = top + self.ROW // 2
            painter.setPen(text)
            name = metrics.elidedText(bar.label, Qt.TextElideMode.ElideRight, label_w - 8)
            painter.drawText(4, mid + metrics.ascent() // 2 - 1, name)

            width = max(int(track_w * bar.total / largest), 2)
            y = mid - self.BAR // 2
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rest)
            painter.drawRoundedRect(QRect(label_w, y, width, self.BAR), 3, 3)
            if bar.part > 0 and bar.total > 0:
                done = max(int(width * bar.part / bar.total), 2)
                painter.setBrush(fill)
                painter.drawRoundedRect(QRect(label_w, y, done, self.BAR), 3, 3)
                if done < width - 2:  # a 2 px surface gap between the two segments
                    painter.setBrush(self.palette().color(QPalette.ColorRole.Window))
                    painter.drawRect(QRect(label_w + done, y, 2, self.BAR))

            share = bar.part / bar.total if bar.total else 0
            value = format_size(bar.total) + (f" · {share:.0%}" if bar.part else "")
            painter.setPen(muted if not bar.part else text)
            painter.drawText(label_w + width + 6, mid + metrics.ascent() // 2 - 1, value)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        row = self._row_at(event.position().toPoint())
        if row is None:
            QToolTip.hideText()
            return
        QToolTip.showText(event.globalPosition().toPoint(), self._bars[row].tooltip, self)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        row = self._row_at(event.position().toPoint())
        if row is not None:
            self.activated.emit(self._bars[row].label)

    def labels(self) -> list[str]:
        return [b.label for b in self._bars]
