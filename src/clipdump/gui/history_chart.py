"""A small line chart of sizes over time (the Stats page's history), painted with QPainter.

Hand-drawn rather than QtCharts so it follows the light/dark palette like the Library page's
bars. Following the chart guidance used for the bars: one axis (every series is bytes),
2 px lines, markers with a surface ring, a legend plus the latest value labelled at each
line's end, recessive grid, and a hover crosshair with a tooltip. The page shows the same
numbers in a table, so nothing is readable only from color.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import QToolTip, QWidget

from clipdump.core.units import format_size


@dataclass(frozen=True, slots=True)
class Line:
    name: str
    values: tuple[int, ...]  # bytes, one per time
    color: Callable[[QWidget], QColor]  # resolved at paint time, so it follows the theme


def nice_ceiling(value: float) -> float:
    """The smallest 1, 2, 2.5 or 5 x 10^n at or above `value` (for the axis top)."""
    if value <= 0:
        return 1.0
    power = 1.0
    while power * 10 <= value:
        power *= 10
    while power > value:
        power /= 10
    for step in (1, 2, 2.5, 5, 10):
        if step * power >= value:
            return step * power
    return 10 * power


def nice_size_ceiling(size: float) -> float:
    """`nice_ceiling` in the binary unit `format_size` prints (so the axis reads 1.0 GB, not
    953.7 MB)."""
    unit = 1.0
    while size >= unit * 1024 and unit < 1024**4:
        unit *= 1024
    return nice_ceiling(size / unit) * unit


class HistoryChart(QWidget):
    LEFT_PAD = 8
    TOP = 34  # below the legend
    BOTTOM_AXIS = 26
    GRID_LINES = 4

    def __init__(self) -> None:
        super().__init__()
        self._times: tuple[datetime, ...] = ()
        self._lines: tuple[Line, ...] = ()
        self._hover: int | None = None
        self.empty_text = "No history yet."
        self.setMouseTracking(True)
        self.setMinimumHeight(220)

    def set_data(self, times: Sequence[datetime], lines: Sequence[Line]) -> None:
        """`times` oldest first; each line has one value per time."""
        assert all(len(line.values) == len(times) for line in lines)
        self._times, self._lines = tuple(times), tuple(lines)
        self._hover = None
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(520, 260)

    # --- Geometry ---

    def _top_value(self) -> float:
        biggest = max((max(line.values, default=0) for line in self._lines), default=0)
        return nice_size_ceiling(biggest * 1.05)

    def _plot(self, metrics: QFontMetrics) -> QRect:
        top = self._top_value()
        axis_w = max(
            metrics.horizontalAdvance(format_size(int(top * i / self.GRID_LINES)))
            for i in range(self.GRID_LINES + 1)
        )
        end_w = max(
            (
                metrics.horizontalAdvance(format_size(line.values[-1]))
                for line in self._lines
                if line.values
            ),
            default=0,
        )
        left = self.LEFT_PAD + axis_w + 8
        right = self.width() - end_w - 14
        return QRect(
            left,
            self.TOP,
            max(right - left, 40),
            max(self.height() - self.TOP - self.BOTTOM_AXIS, 40),
        )

    def _x(self, plot: QRect, index: int) -> float:
        if len(self._times) < 2:
            return plot.center().x()
        first, last = self._times[0].timestamp(), self._times[-1].timestamp()
        span = last - first
        share = (
            (self._times[index].timestamp() - first) / span
            if span
            else index / (len(self._times) - 1)
        )
        return plot.left() + share * plot.width()

    def _y(self, plot: QRect, value: int) -> float:
        return plot.bottom() - value / self._top_value() * plot.height()

    def _index_at(self, x: float) -> int | None:
        if not self._times:
            return None
        plot = self._plot(QFontMetrics(self.font()))
        if not plot.adjusted(-12, 0, 12, 0).contains(int(x), plot.center().y()):
            return None
        return min(range(len(self._times)), key=lambda i: abs(self._x(plot, i) - x))

    # --- Painting ---

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pal = self.palette()
        text = pal.color(QPalette.ColorRole.WindowText)
        muted = pal.color(QPalette.ColorRole.PlaceholderText)
        surface = pal.color(QPalette.ColorRole.Window)
        grid = QColor(muted)
        grid.setAlpha(70)
        metrics = QFontMetrics(self.font())

        x = self.LEFT_PAD
        for line in self._lines:
            painter.setPen(QPen(line.color(self), 2))
            mid = 8 + metrics.ascent() // 2
            painter.drawLine(x, mid, x + 14, mid)
            painter.setPen(text)
            painter.drawText(x + 20, 8 + metrics.ascent() - 1, line.name)
            x += 20 + metrics.horizontalAdvance(line.name) + 18

        if not self._times:
            painter.setPen(muted)
            painter.drawText(self.LEFT_PAD, self.TOP + metrics.ascent(), self.empty_text)
            return

        plot = self._plot(metrics)
        top = self._top_value()
        for i in range(self.GRID_LINES + 1):
            value = int(top * i / self.GRID_LINES)
            y = round(self._y(plot, value))
            painter.setPen(QPen(grid, 1))
            painter.drawLine(plot.left(), y, plot.right(), y)
            painter.setPen(muted)
            label = format_size(value)
            painter.drawText(
                plot.left() - 8 - metrics.horizontalAdvance(label),
                y + metrics.ascent() // 2 - 1,
                label,
            )

        # Dates: first and last (and the middle one if there is room).
        painter.setPen(muted)
        shown = sorted({0, len(self._times) - 1})
        if len(self._times) > 4:
            shown.insert(1, len(self._times) // 2)
        baseline = plot.bottom() + 6 + metrics.ascent()
        span = max(self._times) - min(self._times)
        pattern = "%Y-%m-%d" if span.days >= 2 else "%m-%d %H:%M"
        for i in shown:
            label = self._times[i].astimezone().strftime(pattern)
            w = metrics.horizontalAdvance(label)
            cx = self._x(plot, i)
            left = min(max(cx - w / 2, plot.left() - 4), self.width() - w - 2)
            painter.drawText(int(left), baseline, label)

        if self._hover is not None:
            hx = self._x(plot, self._hover)
            painter.setPen(QPen(muted, 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(hx, plot.top()), QPointF(hx, plot.bottom()))

        marker = len(self._times) <= 40
        for line in self._lines:
            color = line.color(self)
            points = [
                QPointF(self._x(plot, i), self._y(plot, v)) for i, v in enumerate(line.values)
            ]
            if len(points) > 1:
                path = QPainterPath(points[0])
                for p in points[1:]:
                    path.lineTo(p)
                pen = QPen(color, 2)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(path)
            for i, p in enumerate(points):
                if marker or i == len(points) - 1 or i == self._hover:
                    painter.setPen(QPen(surface, 2))
                    painter.setBrush(color)
                    painter.drawEllipse(p, 4.5, 4.5)
            # Latest value at the line's end, in the text color.
            end = points[-1]
            painter.setPen(text)
            painter.drawText(
                QRectF(
                    end.x() + 8,
                    end.y() - metrics.height() / 2,
                    self.width() - end.x(),
                    metrics.height(),
                ),
                Qt.AlignmentFlag.AlignVCenter,
                format_size(line.values[-1]),
            )

    # --- Hover ---

    def tooltip_text(self, index: int) -> str:
        when = self._times[index].astimezone().strftime("%Y-%m-%d %H:%M")
        rows = [f"{line.name}: {format_size(line.values[index])}" for line in self._lines]
        return "\n".join([when, *rows])

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        index = self._index_at(event.position().x())
        if index != self._hover:
            self._hover = index
            self.update()
        if index is None:
            QToolTip.hideText()
            return
        QToolTip.showText(event.globalPosition().toPoint(), self.tooltip_text(index), self)

    def leaveEvent(self, event: object) -> None:
        self._hover = None
        self.update()
