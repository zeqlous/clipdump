"""The preview's timeline and the overview strip shown while it is zoomed, with the arithmetic of
zooming and moving as plain functions.

Positions are milliseconds. A "view" is the (start, end) part of the clip the timeline shows.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QMouseEvent, QPainter, QPaintEvent, QPen, QWheelEvent
from PySide6.QtWidgets import QSlider, QWidget

from clipdump.gui import theme

MIN_ZOOM_MS = 2000  # the closest the timeline zooms in
WHEEL_ZOOM = 0.8  # one notch of the wheel towards the screen shows this much of the view
WHEEL_PAN = 0.2  # ... and with Shift moves by this much of it
MIN_WINDOW = 24  # the strip's window is never narrower (px), so it can be grabbed
STRIP_EDGE = 6  # this close (px) to a side of the window, a drag resizes it
MARK_GRAB = 6  # this close (px) to a mark, a press on the timeline takes the mark

View = tuple[int, int]


def zoom_window(center: float, span: float, total: int) -> View:
    """The part of 0..`total` that is `span` long (at least `MIN_ZOOM_MS`), around `center`
    where the ends allow it."""
    span = min(max(span, MIN_ZOOM_MS), total)
    start = min(max(center - span / 2, 0), total - span)
    return round(start), round(start + span)


def _part(start: float, span: float, total: int) -> View:
    """`span` from `start`, moved inside the clip."""
    return zoom_window(start + span / 2, span, total)


def wheel_zoom(view: View, pointer_ms: float, notches: float, total: int) -> View:
    """Zoom in (positive `notches`) or out, keeping the time under the pointer where it is. A
    pointer outside the view (on the strip, beside the window) puts the view around it."""
    start, end = view
    span = end - start
    new_span = min(max(span * WHEEL_ZOOM**notches, MIN_ZOOM_MS), total)
    if not span or not start <= pointer_ms <= end:
        return zoom_window(pointer_ms, new_span, total)
    share = (pointer_ms - start) / span
    return _part(pointer_ms - share * new_span, new_span, total)


def wheel_pan(view: View, notches: float, total: int) -> View:
    """Shift+wheel: towards the screen goes back in time, as scrolling up does."""
    start, end = view
    span = end - start
    return _part(start - notches * WHEEL_PAN * span, span, total)


def strip_window(view: View, total: int, width: float) -> tuple[float, float]:
    """Where the window for `view` is drawn on a strip `width` wide that shows the whole clip."""
    if total <= 0:
        return 0.0, width
    left, right = (ms / total * width for ms in view)
    if right - left < MIN_WINDOW:
        wide = min(MIN_WINDOW, width)
        left = min(max((left + right - wide) / 2, 0.0), width - wide)
        right = left + wide
    return left, right


def strip_part(x: float, window: tuple[float, float]) -> str | None:
    """What a press at `x` takes: "left" or "right" edge, "move", or None (beside it)."""
    left, right = window
    # The narrowest window keeps a middle to move it by.
    inside = min(STRIP_EDGE, (right - left) / 4)
    if left - STRIP_EDGE <= x <= left + inside:
        return "left"
    if right - inside <= x <= right + STRIP_EDGE:
        return "right"
    return "move" if left < x < right else None


def strip_drag(view: View, part: str, delta_px: float, total: int, width: float) -> View:
    """`view` after its window (or one edge of it) was dragged `delta_px` from where it was."""
    start, end = view
    delta = delta_px / max(width, 1) * total
    if part == "move":
        return _part(start + delta, end - start, total)
    if part == "left":
        start = round(min(max(start + delta, 0), end - min(MIN_ZOOM_MS, total)))
    else:
        end = round(max(min(end + delta, total), start + min(MIN_ZOOM_MS, total)))
    return start, end


class Timeline(QSlider):
    """A slider in milliseconds that also shows the part to keep. A click or a drag moves the
    position there; a drag on a mark moves the mark; the wheel zooms."""

    EDGE = 8  # room for the handle at both ends
    view_changed = Signal()
    mark_dragged = Signal(str, int)  # "in" or "out", ms
    mark_released = Signal(str)

    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.mark_in: float | None = None  # seconds
        self.mark_out: float | None = None
        self.view: View | None = None  # the zoomed part; None: all of it
        self.held = False  # something else (a mark, the strip) is being dragged
        self.looked_away = False  # the user moved the view off the playhead: don't pull it back
        self._mark: str | None = None
        self.setRange(0, 0)
        self.setFixedHeight(28)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # keys go to the player

    # --- Zoom ---

    @property
    def shown(self) -> View:
        return self.view or (0, self.maximum())

    def set_view(self, view: View | None) -> None:
        if view is not None and view[1] - view[0] >= self.maximum():
            view = None
        if view != self.view:
            self.view = view
            self.update()
            self.view_changed.emit()

    def look_at(self, view: View) -> None:
        """A view the user chose by wheel or strip, which may leave the playhead out."""
        self.set_view(view)
        start, end = self.shown
        self.looked_away = not start <= self.sliderPosition() <= end

    def zoom_by(self, factor: float) -> None:
        """Around the playhead if it is in view, else around the middle."""
        start, end = self.shown
        at = self.sliderPosition()
        center = at if start <= at <= end else (start + end) / 2
        self.looked_away = False
        self.set_view(zoom_window(center, (end - start) * factor, self.maximum()))

    def zoom_in(self) -> None:
        self.zoom_by(0.5)

    def zoom_out(self) -> None:
        self.zoom_by(2)

    def zoom_to(self, start_ms: int, end_ms: int) -> None:
        """A part with a little room on both sides."""
        span = (end_ms - start_ms) * 1.2
        self.looked_away = False
        self.set_view(zoom_window((start_ms + end_ms) / 2, span, self.maximum()))

    def follow(self, ms: int) -> None:
        """Keep a playhead that left the zoomed part in view, a tenth from the left."""
        if self.view is None or self.isSliderDown() or self.held:
            return
        start, end = self.view
        if start <= ms <= end:
            self.looked_away = False
        elif not self.looked_away:
            span = end - start
            self.set_view(zoom_window(ms + span * 0.4, span, self.maximum()))

    def wheel(self, event: QWheelEvent, pointer_ms: float) -> None:
        """The wheel over the timeline or the strip."""
        delta = event.angleDelta().y() or event.angleDelta().x()
        if not self.maximum() or not delta:
            event.ignore()
            return
        event.accept()  # the page does not scroll as well
        notches = delta / 120
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.look_at(wheel_pan(self.shown, notches, self.maximum()))
        else:
            self.look_at(wheel_zoom(self.shown, pointer_ms, notches, self.maximum()))

    def wheelEvent(self, event: QWheelEvent) -> None:
        self.wheel(event, self._ms_at(event.position().x()))

    # --- Positions ---

    def x_of(self, ms: float) -> float:
        start, end = self.shown
        share = min(max((ms - start) / (end - start), 0.0), 1.0) if end > start else 0.0
        return self.EDGE + share * (self.width() - 2 * self.EDGE)

    def _ms_at(self, x: float) -> int:
        start, end = self.shown
        share = (x - self.EDGE) / max(self.width() - 2 * self.EDGE, 1)
        return round(start + min(max(share, 0.0), 1.0) * (end - start))

    def mark_ends(self) -> dict[str, float]:
        """Where the two handles are, in ms; none while nothing is marked."""
        if (self.mark_in is None and self.mark_out is None) or not self.maximum():
            return {}
        return {
            "in": (self.mark_in or 0) * 1000,
            "out": self.maximum() if self.mark_out is None else self.mark_out * 1000,
        }

    def mark_at(self, x: float, y: float) -> str | None:
        """The mark a press there takes. Right after "Start here" the playhead sits on the mark:
        then the middle moves the playhead, and the ends of the handle move the mark."""
        first, last = self.shown
        near = [
            (abs(x - self.x_of(ms)), name)
            for name, ms in self.mark_ends().items()
            if first <= ms <= last and abs(x - self.x_of(ms)) <= MARK_GRAB
        ]
        if not near:
            return None
        on_playhead = abs(x - self.x_of(self.sliderPosition())) <= 8
        if on_playhead and abs(y - self.height() / 2) <= MARK_GRAB:
            return None
        return min(near)[1]

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self.looked_away = False
        self._mark = self.mark_at(event.position().x(), event.position().y())
        if self._mark is not None:
            self.held = True
            return
        self.setValue(self._ms_at(event.position().x()))
        self.setSliderDown(True)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._mark is not None:
            self.mark_dragged.emit(self._mark, self._ms_at(event.position().x()))
        elif self.isSliderDown():
            self.setSliderPosition(self._ms_at(event.position().x()))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._mark is not None:
            mark, self._mark = self._mark, None
            self.held = False
            self.mark_released.emit(mark)
        elif self.isSliderDown():
            self.setSliderPosition(self._ms_at(event.position().x()))
            self.setSliderDown(False)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        middle = self.height() / 2
        left, right = self.EDGE, self.width() - self.EDGE
        painter.setBrush(theme.color("sunken"))
        painter.drawRoundedRect(QRectF(left, middle - 4, right - left, 8), 4, 4)
        if not self.maximum():
            return
        first, last = self.shown
        ends = self.mark_ends()
        if ends:
            painter.setBrush(theme.color("done"))
            if ends["in"] <= last and ends["out"] >= first:  # some of the part is in view
                start, end = self.x_of(ends["in"]), self.x_of(ends["out"])
                painter.drawRect(QRectF(start, middle - 4, max(end - start, 2), 8))
            for ms in ends.values():
                if first <= ms <= last:
                    painter.drawRoundedRect(QRectF(self.x_of(ms) - 2, middle - 12, 4, 24), 2, 2)
        if first <= self.sliderPosition() <= last:
            painter.setPen(QPen(theme.color("page"), 2))  # a ring, so it stands out on the part
            painter.setBrush(theme.color("text"))
            painter.drawEllipse(QPointF(self.x_of(self.sliderPosition()), middle), 8, 8)


class OverviewStrip(QWidget):
    """The whole clip while the timeline is zoomed: the marked part, the playhead and a window
    for the part the timeline shows. Drag the window to move, its edges to zoom."""

    def __init__(self, timeline: Timeline) -> None:
        super().__init__()
        self.timeline = timeline
        self.setFixedHeight(20)
        self.setMouseTracking(True)  # the pointer shows what a press would take
        self.setToolTip("Drag the window to move, drag its edges to zoom")
        self.setAccessibleName("Whole clip: which part the timeline shows")
        self._grab: tuple[str, float, View] | None = None  # part, x and view at the press
        timeline.view_changed.connect(self.update)
        timeline.valueChanged.connect(lambda _ms: self.update())

    def _width(self) -> float:
        return max(self.width() - 2 * Timeline.EDGE, 1)

    def window_x(self) -> tuple[float, float]:
        """The window's sides in widget coordinates."""
        left, right = strip_window(self.timeline.shown, self.timeline.maximum(), self._width())
        return left + Timeline.EDGE, right + Timeline.EDGE

    def _ms_at(self, x: float) -> float:
        share = (x - Timeline.EDGE) / self._width()
        return min(max(share, 0.0), 1.0) * self.timeline.maximum()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self.timeline.maximum():
            return
        x = event.position().x()
        part = strip_part(x, self.window_x())
        if part is None:  # beside the window: it jumps there, and can be dragged on
            start, end = self.timeline.shown
            total = self.timeline.maximum()
            self.timeline.look_at(zoom_window(self._ms_at(x), end - start, total))
            part = "move"
        self._grab = (part, x, self.timeline.shown)
        self.timeline.held = True

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        x = event.position().x()
        if self._grab is None:
            part = strip_part(x, self.window_x())
            shape = {
                "left": Qt.CursorShape.SizeHorCursor,
                "right": Qt.CursorShape.SizeHorCursor,
                "move": Qt.CursorShape.OpenHandCursor,
            }.get(part or "", Qt.CursorShape.ArrowCursor)
            self.setCursor(shape)
            return
        part, at, view = self._grab
        total = self.timeline.maximum()
        self.timeline.look_at(strip_drag(view, part, x - at, total, self._width()))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._grab is not None:
            self._grab = None
            self.timeline.held = False

    def wheelEvent(self, event: QWheelEvent) -> None:
        self.timeline.wheel(event, self._ms_at(event.position().x()))

    def paintEvent(self, event: QPaintEvent) -> None:
        total = self.timeline.maximum()
        if not total:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        width, middle = self._width(), self.height() / 2

        def x_of(ms: float) -> float:
            return Timeline.EDGE + min(max(ms / total, 0.0), 1.0) * width

        painter.setBrush(theme.color("sunken"))
        painter.drawRoundedRect(QRectF(Timeline.EDGE, middle - 3, width, 6), 3, 3)
        ends = self.timeline.mark_ends()
        if ends:
            painter.setBrush(theme.color("done"))
            left = x_of(ends["in"])
            painter.drawRect(QRectF(left, middle - 3, max(x_of(ends["out"]) - left, 2), 6))
        painter.setBrush(theme.color("text"))
        painter.drawRect(QRectF(x_of(self.timeline.sliderPosition()) - 1, middle - 7, 2, 14))
        left, right = self.window_x()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(theme.color("control"), 2))
        painter.drawRoundedRect(QRectF(left, 2, right - left, self.height() - 4), 4, 4)
