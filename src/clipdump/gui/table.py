"""The one table every page uses (docs/ux/design-system.md, "Tables").

- A whole row is selected, never a cell. With `mode="check"` the checkbox *is* the selection: a
  click anywhere on the row ticks it, Shift+click ticks a range, Space the current row, Ctrl+A
  all. With `mode="one"` a click picks a single row (to move or remove it).
- Number, date and status columns are as wide as their longest content and never cut. The one
  `stretch` column takes the rest. In a narrow window, columns disappear in a fixed order
  (`drop`) instead of being squeezed.
- Double-click or Enter opens a row.

Presentation only: pages hand in rows of cells and get back the keys of the rows.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QFontMetrics,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHeaderView,
    QLayout,
    QSizePolicy,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QWidget,
)

from clipdump.gui import theme
from clipdump.gui.controls import card

PAD = 10
HEADER = 36
ROW = 40
ROW_IN_DIALOG = 32
CHECK_WIDTH = 44
NAME_MIN = 230  # the stretch column keeps at least this before other columns are dropped
BAR_TRACK = 110  # room for the bar itself, beside its value

_LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
_RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter

Index = QModelIndex | QPersistentModelIndex


@dataclass(frozen=True, slots=True)
class Column:
    title: str
    kind: Literal["text", "number", "bar"] = "text"
    stretch: bool = False
    drop: int = 0  # 0: always shown; 1 disappears first when the window is narrow, then 2...


@dataclass(frozen=True, slots=True)
class Cell:
    text: str
    key: object = None  # what the column sorts by; None: the text
    tone: str = "text"
    tip: str = ""
    # For "bar" columns: the bar's length and its colored part, both 0 to 1.
    length: float = 0.0
    part: float = 0.0


@dataclass(frozen=True, slots=True)
class Row:
    key: Hashable
    cells: tuple[Cell, ...]
    pinned: bool = False  # stays on top whatever the order (a totals row), in bold
    checkable: bool = True


@dataclass(slots=True)
class _State:
    rows: list[Row] = field(default_factory=list)
    checked: set[Hashable] = field(default_factory=set)


class _Model(QAbstractTableModel):
    def __init__(self, columns: Sequence[Column], checks: bool) -> None:
        super().__init__()
        self.columns = columns
        self.offset = 1 if checks else 0  # the checkbox column comes first
        self.state = _State()

    def rowCount(self, parent: Index | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.state.rows)

    def columnCount(self, parent: Index | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.columns) + self.offset

    def cell(self, row: int, column: int) -> Cell | None:
        """None for the checkbox column."""
        return None if column < self.offset else self.state.rows[row].cells[column - self.offset]

    def data(self, index: Index, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid():
            return None
        cell = self.cell(index.row(), index.column())
        if cell is None:
            if role == Qt.ItemDataRole.CheckStateRole:
                on = self.state.rows[index.row()].key in self.state.checked
                return Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
            return None
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return cell.text
        if role == Qt.ItemDataRole.ToolTipRole:
            return cell.tip or None
        return None

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        if role != Qt.ItemDataRole.DisplayRole or orientation != Qt.Orientation.Horizontal:
            return None
        return "" if section < self.offset else self.columns[section - self.offset].title


def _paint_check(painter: QPainter, center: QRect, on: bool, partly: bool = False) -> None:
    square = QRectF(center.center().x() - 8, center.center().y() - 8, 17, 17)
    filled = on or partly
    painter.setPen(QPen(theme.color("accent" if filled else "control"), 1))
    painter.setBrush(theme.color("accent" if filled else "surface"))
    painter.drawRoundedRect(square, 4, 4)
    if not filled:
        return
    painter.setPen(QPen(theme.color("on_accent"), 2))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    corner = square.topLeft()
    if partly:
        painter.drawLine(corner + QPointF(4, 8.5), corner + QPointF(13, 8.5))
        return
    tick = QPainterPath(corner + QPointF(3.8, 9))
    tick.lineTo(corner + QPointF(7, 12.2))
    tick.lineTo(corner + QPointF(13.4, 5.4))
    painter.drawPath(tick)


class _Cells(QStyledItemDelegate):
    def __init__(self, table: Table) -> None:
        super().__init__(table)
        self.table = table

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: Index) -> None:
        table = self.table
        rect: QRect = QRect(option.rect)  # type: ignore[attr-defined]
        row = table.rows[index.row()]
        selected = table.is_selected(index.row())
        hovered = table.hovered == index.row() and table.interactive
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        background = "soft" if selected else "hover" if hovered else "surface"
        painter.fillRect(rect, theme.color(background))
        if index.row() < len(table.rows) - 1:
            line = QRect(rect.left(), rect.bottom(), rect.width(), 1)
            painter.fillRect(line, theme.color("grid"))
        if selected and index.column() == 0:
            painter.fillRect(
                QRect(rect.left(), rect.top(), 3, rect.height()), theme.color("accent")
            )

        cell = table.model_.cell(index.row(), index.column())
        if cell is None:
            if row.checkable:
                _paint_check(painter, rect, row.key in table.model_.state.checked)
        else:
            self._paint_cell(painter, rect, row, cell, index.column(), hovered)
        self._paint_focus(painter, rect, index)
        painter.restore()

    def _paint_cell(
        self, painter: QPainter, rect: QRect, row: Row, cell: Cell, column: int, hovered: bool
    ) -> None:
        table = self.table
        spec = table.columns[column - table.model_.offset]
        font = theme.font("strong" if row.pinned else "body")
        painter.setFont(font)
        metrics = QFontMetrics(font)
        inner = rect.adjusted(PAD, 0, -PAD, 0)
        painter.setPen(theme.color(cell.tone))
        if spec.kind == "bar":
            self._paint_bar(painter, inner, cell, table.bar_text_width)
            painter.setPen(theme.color(cell.tone))
            painter.drawText(inner, _RIGHT, cell.text)
            return
        if spec.stretch and hovered and table.opens:
            painter.setPen(theme.color("accent"))
            painter.drawText(inner, _RIGHT, "\u203a")
            painter.setPen(theme.color(cell.tone))
            inner.adjust(0, 0, -16, 0)
        # Only the stretch column can be too narrow; every other one is measured.
        shown = metrics.elidedText(cell.text, Qt.TextElideMode.ElideMiddle, inner.width())
        painter.drawText(inner, _RIGHT if spec.kind == "number" else _LEFT, shown)

    @staticmethod
    def _paint_bar(painter: QPainter, inner: QRect, cell: Cell, text_width: int) -> None:
        track = inner.width() - text_width - 8
        width = max(int(track * cell.length), 3)
        top = inner.center().y() - 5
        done = int(width * cell.part)
        painter.setPen(Qt.PenStyle.NoPen)

        def piece(x: int, length: int, token: str) -> None:
            if length > 0:
                painter.setBrush(theme.color(token))
                painter.drawRoundedRect(QRectF(x, top, length, 10), 3, 3)

        if 0 < cell.part < 1:
            done = min(max(done, 3), width - 3) if width > 6 else done
            piece(inner.left(), max(done - 1, 2), "done")  # 2 px of surface between the parts
            piece(inner.left() + done + 1, width - done - 1, "rest")
        else:
            piece(inner.left(), width, "done" if cell.part else "rest")

    def _paint_focus(self, painter: QPainter, rect: QRect, index: Index) -> None:
        """A ring around the current row while the table has the keyboard."""
        table = self.table
        if not table.keyboard or not table.hasFocus() or table.currentIndex().row() != index.row():
            return
        painter.setPen(QPen(theme.color("accent"), 2))
        painter.drawLine(rect.left(), rect.top() + 1, rect.right(), rect.top() + 1)
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())


class _Header(QHeaderView):
    def __init__(self, table: Table) -> None:
        super().__init__(Qt.Orientation.Horizontal, table)
        self.table = table
        self.setFixedHeight(HEADER)
        self.setSectionsClickable(True)
        self.setHighlightSections(False)
        self.setMinimumSectionSize(20)
        self.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)

    def paintSection(self, painter: QPainter, rect: QRect, section: int) -> None:
        table = self.table
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(rect, theme.color("surface"))
        line = QRect(rect.left(), rect.bottom(), rect.width(), 1)
        painter.fillRect(line, theme.color("border"))
        offset = table.model_.offset
        if section < offset:
            if any(r.checkable for r in table.rows):
                ticked = table.ticked()
                _paint_check(painter, rect, ticked == "all", partly=ticked == "some")
        else:
            column = table.columns[section - offset]
            title = column.title
            if table.sorted_by == section - offset:
                title += " \u25be" if table.descending else " \u25b4"
            painter.setFont(theme.font("heading"))
            painter.setPen(theme.color("text2"))
            align = _RIGHT if column.kind == "number" else _LEFT
            painter.drawText(rect.adjusted(PAD, 0, -PAD, 0), align, title)
        painter.restore()


class Table(QTableView):
    checked_changed = Signal()
    current_changed = Signal()
    opened = Signal(object)  # the key of the row
    moved = Signal(int, int)  # a row was dragged: from, to

    def __init__(
        self,
        columns: Sequence[Column],
        *,
        mode: Literal["none", "check", "one"] = "none",
        opens: bool = False,
        sort: tuple[int, bool] | None = None,  # (column, descending)
        sortable: bool = True,
        row_height: int = ROW,
        full: bool = False,  # as high as its rows, however many: the page scrolls instead
        reorder: bool = False,
        empty: str = "",
    ) -> None:
        super().__init__()
        self.columns = tuple(columns)
        self.mode = mode
        self.opens = opens
        self.row_height = row_height
        self.full = full
        self.reorder = reorder
        self.empty = empty
        self.sortable = sortable
        self.sorted_by, self.descending = sort if sort is not None else (-1, False)
        self.hovered = -1
        self.keyboard = False  # the last input was a key: show the focus ring
        self.bar_text_width = 0
        self._anchor = -1  # where a Shift+click range starts
        self._dragging = -1
        self._needed: list[int] = []
        self.all_rows: list[Row] = []
        self._filter: Callable[[Row], bool] = lambda _row: True

        self.model_ = _Model(self.columns, mode == "check")
        self.setModel(self.model_)
        self.setItemDelegate(_Cells(self))
        self.setHorizontalHeader(_Header(self))
        self.horizontalHeader().sectionClicked.connect(self._heading_clicked)
        self.verticalHeader().hide()
        self.verticalHeader().setMinimumSectionSize(20)
        self.verticalHeader().setDefaultSectionSize(row_height)
        self.setShowGrid(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        if full:
            self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._measure()

    # --- Rows ---

    @property
    def rows(self) -> list[Row]:
        return self.model_.state.rows

    @property
    def interactive(self) -> bool:
        return self.mode != "none" or self.opens

    def set_rows(self, rows: Iterable[Row]) -> None:
        """Replace the rows. Ticks, the current row and the scroll position are kept for rows
        that are still there."""
        current = self.current_key()
        scroll = self.verticalScrollBar().value()
        state = self.model_.state
        self.model_.beginResetModel()
        self.all_rows = self._in_order(list(rows))
        state.rows = [row for row in self.all_rows if row.pinned or self._filter(row)]
        before = len(state.checked)
        state.checked &= {row.key for row in self.all_rows if row.checkable}
        self.model_.endResetModel()
        self.hovered = self._anchor = -1
        self._measure()
        if current is not None:
            self.set_current(current)
        self.verticalScrollBar().setValue(scroll)
        if len(state.checked) != before:
            self.checked_changed.emit()

    def set_filter(self, shows: Callable[[Row], bool]) -> None:
        """Show only some of the rows. Hidden rows keep their ticks."""
        self._filter = shows
        self.set_rows(self.all_rows)

    def _in_order(self, rows: list[Row]) -> list[Row]:
        if self.sorted_by >= 0:
            index = self.sorted_by

            def key(row: Row) -> tuple[int, object]:
                value = row.cells[index].key
                if value is None:
                    return (1, row.cells[index].text.casefold())
                return (0, value)

            rows.sort(key=key, reverse=self.descending)  # type: ignore[arg-type]
        return [r for r in rows if r.pinned] + [r for r in rows if not r.pinned]

    def sort_by(self, column: int, *, descending: bool) -> None:
        self.sorted_by, self.descending = column, descending
        self.set_rows(self.all_rows)

    def _heading_clicked(self, section: int) -> None:
        column = section - self.model_.offset
        if column < 0:
            possible = {row.key for row in self.rows if row.checkable}
            checked = self.model_.state.checked
            self.set_checked(checked - possible if possible <= checked else checked | possible)
        elif self.sortable:
            same = column == self.sorted_by
            numbers = self.columns[column].kind != "text"  # biggest first on the first click
            self.sort_by(column, descending=not self.descending if same else numbers)

    def row_of(self, key: Hashable) -> int:
        return next((i for i, row in enumerate(self.rows) if row.key == key), -1)

    def shown(self, key: Hashable) -> list[str]:
        """The texts of one row (for tests)."""
        row = self.rows[self.row_of(key)]
        return [cell.text for cell in row.cells]

    # --- Selection ---

    def is_selected(self, row: int) -> bool:
        if self.mode == "check":
            return self.rows[row].key in self.model_.state.checked
        return self.mode == "one" and self.currentIndex().row() == row

    def checked(self) -> list[Hashable]:
        """The keys of the ticked rows, also of hidden ones, from top to bottom."""
        return [row.key for row in self.all_rows if row.key in self.model_.state.checked]

    def ticked(self) -> Literal["all", "some", "none"]:
        """Of the rows shown, for the box in the header."""
        possible = [r.key for r in self.rows if r.checkable]
        on = sum(key in self.model_.state.checked for key in possible)
        return "none" if not on else "all" if on == len(possible) else "some"

    def set_checked(self, keys: Iterable[Hashable]) -> None:
        allowed = {row.key for row in self.all_rows if row.checkable}
        wanted = set(keys) & allowed
        if wanted != self.model_.state.checked:
            self.model_.state.checked = wanted
            self._repaint()
            self.checked_changed.emit()

    def _set_range(self, rows: Iterable[int], on: bool) -> None:
        keys = {self.rows[r].key for r in rows}
        checked = self.model_.state.checked
        self.set_checked(checked | keys if on else checked - keys)

    def current_key(self) -> Hashable | None:
        row = self.currentIndex().row()
        return self.rows[row].key if 0 <= row < len(self.rows) else None

    def set_current(self, key: Hashable) -> None:
        row = self.row_of(key)
        if row >= 0:
            self.setCurrentIndex(self.model_.index(row, 0))
            self._repaint()

    def _repaint(self) -> None:
        self.viewport().update()
        self.horizontalHeader().viewport().update()

    # --- Mouse and keyboard ---

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.keyboard = False
        row = self.rowAt(event.position().toPoint().y())
        if event.button() != Qt.MouseButton.LeftButton or row < 0:
            return
        self.setFocus()
        before = self.currentIndex().row()
        self.setCurrentIndex(self.model_.index(row, 0))
        if self.mode == "check" and self.rows[row].checkable:
            shift = event.modifiers() & Qt.KeyboardModifier.ShiftModifier
            if shift and self._anchor >= 0:
                low, high = sorted((self._anchor, row))
                self._set_range(range(low, high + 1), True)
            else:
                self._set_range([row], self.rows[row].key not in self.model_.state.checked)
                self._anchor = row
        self._dragging = row if self.reorder else -1
        if before != row:
            self.current_changed.emit()
        self._repaint()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        row = self.rowAt(event.position().toPoint().y())
        if event.button() != Qt.MouseButton.LeftButton or row < 0:
            return
        if not self.opens:
            self.mousePressEvent(event)
            return
        if self.mode == "check" and self.rows[row].checkable and row == self._anchor:
            # The first click of the two ticked the row; opening it should not.
            self._set_range([row], self.rows[row].key not in self.model_.state.checked)
        self.opened.emit(self.rows[row].key)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        row = self.rowAt(event.position().toPoint().y())
        if row != self.hovered:
            self.hovered = row
            self._repaint()
        if self._dragging >= 0 and row >= 0 and row != self._dragging:
            source, self._dragging = self._dragging, row
            self.moved.emit(source, row)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._dragging = -1

    def leaveEvent(self, event: QEvent) -> None:
        self.hovered = -1
        self._repaint()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        self.keyboard = True
        row = self.currentIndex().row()
        key = event.key()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier and key == Qt.Key.Key_A:
            if self.mode == "check":
                self.set_checked(self.model_.state.checked | {r.key for r in self.rows})
            return
        if key == Qt.Key.Key_Space and self.mode == "check" and row >= 0:
            if self.rows[row].checkable:
                self._set_range([row], self.rows[row].key not in self.model_.state.checked)
                self._anchor = row
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.opens and row >= 0:
            self.opened.emit(self.rows[row].key)
        elif key == Qt.Key.Key_Tab or key == Qt.Key.Key_Backtab:
            event.ignore()
        else:
            super().keyPressEvent(event)
            if self.currentIndex().row() != row:
                self.current_changed.emit()
        self._repaint()

    def focusNextPrevChild(self, forward: bool) -> bool:
        """Tab leaves the table instead of walking through its cells."""
        return QWidget.focusNextPrevChild(self, forward)

    # --- Size ---

    def _measure(self) -> None:
        """The width every column needs, from its content; then the height."""
        heading = QFontMetrics(theme.font("heading"))
        body = QFontMetrics(theme.font())
        strong = QFontMetrics(theme.font("strong"))
        self.bar_text_width = 0
        needed: list[int] = []
        for index, column in enumerate(self.columns):
            mark = " \u25be" if self.sortable else ""
            width = heading.horizontalAdvance(column.title + mark)
            widest = 0
            for row in self.all_rows:  # also hidden ones, so a filter moves no column
                metrics = strong if row.pinned else body
                widest = max(widest, metrics.horizontalAdvance(row.cells[index].text))
            if column.kind == "bar":
                self.bar_text_width = widest
                widest += BAR_TRACK + 8
            needed.append(max(width, widest) + 2 * PAD + 2)
        self._needed = needed
        height = HEADER + self.row_height * (len(self.rows) or (2 if self.empty else 0))
        self.setMaximumHeight(height)
        few = min(len(self.rows), 4)
        self.setMinimumHeight(height if self.full else min(height, HEADER + self.row_height * few))
        self.updateGeometry()
        self._fit_columns()

    def sizeHint(self) -> QSize:
        return QSize(sum(self._needed), self.maximumHeight())

    def minimumSizeHint(self) -> QSize:
        return QSize(200, self.minimumHeight())

    def needed_width(self, column: int) -> int:
        """What column `column` needs so that nothing in it is cut (for tests)."""
        return self._needed[column]

    def _fit_columns(self) -> None:
        offset = self.model_.offset
        available = self.viewport().width() - CHECK_WIDTH * offset
        stretch = next((i for i, c in enumerate(self.columns) if c.stretch), None)
        keep = set(range(len(self.columns)))

        def total() -> int:
            return sum(
                min(self._needed[i], NAME_MIN) if i == stretch else self._needed[i] for i in keep
            )

        droppable = sorted((c.drop, i) for i, c in enumerate(self.columns) if c.drop)
        for _order, index in droppable:
            if total() <= available:
                break
            keep.discard(index)
        fixed = sum(self._needed[i] for i in keep if i != stretch)
        if offset:
            self.setColumnWidth(0, CHECK_WIDTH)
        for i in range(len(self.columns)):
            self.setColumnHidden(i + offset, i not in keep)
            if i in keep:
                width = max(available - fixed, 60) if i == stretch else self._needed[i]
                self.setColumnWidth(i + offset, width)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_columns()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if not self.rows and self.empty:
            painter = QPainter(self.viewport())
            painter.setFont(theme.font())
            painter.setPen(theme.color("text2"))
            area = self.viewport().rect().adjusted(PAD, 0, -PAD, 0)
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, self.empty)


def table_card(table: Table) -> QFrame:
    """The white, rounded card a table sits in."""
    frame = card(table, gap=0, margin=(1, 4, 1, 4))
    frame.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
    layout = frame.layout()
    if layout is not None:  # never higher than the table's rows
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
    return frame
