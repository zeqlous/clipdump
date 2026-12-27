"""The preview's timeline and the overview strip shown while it is zoomed, with the arithmetic of
zooming and moving as plain functions.

The timeline answers the pointer everywhere: the cursor and a time label say what a press would do
before it is made, and the two ends of the part to keep are handles that are always there (nothing
marked: at the clip's own ends), so there is something to pull without knowing a key or a button.

Positions are milliseconds. A "view" is the (start, end) part of the clip the timeline shows.
"""

from __future__ import annotations

from math import ceil

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QMouseEvent, QPainter, QPaintEvent, QPen, QPolygonF, QWheelEvent
from PySide6.QtWidgets import QSlider, QWidget

from clipdump.core.units import format_time
from clipdump.gui import theme

MIN_ZOOM_MS = 2000  # the closest the timeline zooms in
WHEEL_ZOOM = 0.8  # one notch of the wheel towards the screen shows this much of the view
WHEEL_PAN = 0.2  # ... and with Shift moves by this much of it
MIN_WINDOW = 24  # the strip's window is never narrower (px), so it can be grabbed
STRIP_EDGE = 6  # this close (px) to a side of the window, a drag resizes it
LABEL_ROOM = 64  # px between two times on the ruler, at least
RULER_STEPS = tuple(  # ms between two times on the ruler
    round(seconds * 1000)
    for seconds in (0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)
)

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


def ruler_times(view: View, width: float) -> list[int]:
    """The round times to write above a timeline `width` px wide."""
    start, end = view
    if end <= start or width <= 0:
        return []
    fits = (step for step in RULER_STEPS if step / (end - start) * width >= LABEL_ROOM)
    step = next(fits, RULER_STEPS[-1])
    return list(range(ceil(start / step) * step, end + 1, step))


def ruler_label(ms: int) -> str:
    """`0:12` or `0:12.5`: without the zeros nobody needs on a ruler."""
    whole, _dot, rest = format_time(ms / 1000).partition(".")
    rest = rest.rstrip("0")
    return f"{whole}.{rest}" if rest else whole


class Timeline(QSlider):
    """A slider in milliseconds with a ruler, the part to keep between two handles, and a
    playhead. A click or a drag moves the playhead there; a drag on a handle moves that end; the
    wheel zooms.

    The handles lie outside the part, so the playhead can stand on a mark without covering it. The
    playhead's grip is up in the ruler, where no handle is: there it can always be taken."""

    EDGE = 14  # room for a handle at both ends
    HANDLE = 10  # its width
    TOP, TRACK = 22, 32  # the ruler's height, the track's height
    view_changed = Signal()
    mark_dragged = Signal(str, int)  # "in" or "out", ms
    mark_released = Signal(str)
    pointed_at = Signal(str)  # what the pointer is on: a part (see `part_at`), or ""

    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.mark_in: float | None = None  # seconds
        self.mark_out: float | None = None
        self.view: View | None = None  # the zoomed part; None: all of it
        self.held = False  # something else (a mark, the strip) is being dragged
        self.looked_away = False  # the user moved the view off the playhead: don't pull it back
        self.preview: str | None = None  # "in" or "out": show what that button would do
        self._mark: str | None = None  # the handle being dragged
        self._mark_moved = False
        self._offset = 0.0  # px from the grabbed thing to the pointer, so it does not jump
        self._pointer: QPointF | None = None
        self._part = ""
        self.setRange(0, 0)
        self.setFixedHeight(self.TOP + self.TRACK + 2)
        self.setMouseTracking(True)
        self.setAccessibleName("Timeline")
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

    @property
    def marked(self) -> bool:
        return self.mark_in is not None or self.mark_out is not None

    def mark_ends(self) -> dict[str, float]:
        """Where the part to keep starts and ends, in ms. An end that is not marked is the
        clip's own."""
        if not self.maximum():
            return {}
        return {
            "in": (self.mark_in or 0) * 1000,
            "out": self.maximum() if self.mark_out is None else self.mark_out * 1000,
        }

    def _handles(self) -> dict[str, float]:
        """The left side (px) of each handle in view."""
        first, last = self.shown
        places = {"in": -self.HANDLE, "out": 0}
        return {
            name: self.x_of(ms) + places[name]
            for name, ms in self.mark_ends().items()
            if first <= ms <= last
        }

    def part_at(self, x: float, y: float) -> str:
        """What a press there takes: "in" or "out" (a handle), "head" (the playhead), "track" (the
        playhead goes there), or "" while no clip is open."""
        if not self.maximum():
            return ""
        if y >= self.TOP:
            near = [
                (abs(x - (left + self.HANDLE / 2)), name)
                for name, left in self._handles().items()
                if left - 4 <= x <= left + self.HANDLE + 4
            ]
            if near:
                return min(near)[1]
        first, last = self.shown
        at = self.sliderPosition()
        if first <= at <= last and abs(x - self.x_of(at)) <= 7:
            return "head"
        return "track"

    # --- The pointer ---

    def _point(self, at: QPointF | None) -> None:
        """The pointer is at `at` (None: it left). Says what a press would take."""
        self._pointer = at
        if self._mark is None and not self.isSliderDown():
            self._set_part(self.part_at(at.x(), at.y()) if at is not None else "")
        self.update()

    def _set_part(self, part: str) -> None:
        holding = self._mark is not None or self.isSliderDown()
        shapes = {
            "in": Qt.CursorShape.SizeHorCursor,
            "out": Qt.CursorShape.SizeHorCursor,
            "head": Qt.CursorShape.ClosedHandCursor if holding else Qt.CursorShape.OpenHandCursor,
            "track": Qt.CursorShape.PointingHandCursor,
        }
        if part in shapes:
            self.setCursor(shapes[part])
        else:
            self.unsetCursor()
        if part != self._part:
            self._part = part
            self.pointed_at.emit(part)

    def set_preview(self, mark: str | None) -> None:
        """Show where a mark would go, while the pointer is on its button."""
        self.preview = mark
        self.update()

    def leaveEvent(self, event: QEvent) -> None:
        super().leaveEvent(event)
        self._point(None)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self.maximum():
            return
        x, y = event.position().x(), event.position().y()
        self.looked_away = False
        self._pointer = event.position()
        part = self.part_at(x, y)
        if part in ("in", "out"):
            self._mark, self._mark_moved = part, False
            self._offset = x - self.x_of(self.mark_ends()[part])
            self.held = True
        else:
            self._offset = x - self.x_of(self.sliderPosition()) if part == "head" else 0.0
            if part == "track":
                self.setValue(self._ms_at(x))
            self.setSliderDown(True)
            part = "head"  # wherever it was taken, it is the playhead that moves now
        self._set_part(part)
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        x = event.position().x() - self._offset
        if self._mark is not None:
            self._mark_moved = True
            self.mark_dragged.emit(self._mark, self._ms_at(x))
        elif self.isSliderDown():
            self.setSliderPosition(self._ms_at(x))
        self._point(event.position())

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._mark is not None:
            mark, self._mark = self._mark, None
            self.held = False
            if self._mark_moved:
                self.mark_released.emit(mark)
        elif self.isSliderDown():
            self.setSliderPosition(self._ms_at(event.position().x() - self._offset))
            self.setSliderDown(False)
        self._offset = 0.0
        self._point(event.position() if self.rect().contains(event.position().toPoint()) else None)

    # --- Painting ---

    def bubble(self) -> tuple[float, str] | None:
        """The label over the ruler: (its place in px, its words). It follows what is dragged or
        pointed at, or shows what "Start here" and "End here" would do."""
        if not self.maximum():
            return None
        names = {"in": "Start ", "out": "End "}
        name = ""
        if self.preview is not None:
            name, ms = names[self.preview], float(self.sliderPosition())
        elif self._part in names:
            name, ms = names[self._part], self.mark_ends()[self._part]
        elif self._part == "head":
            ms = float(self.sliderPosition())
        elif self._pointer is not None and self._part == "track":
            ms = float(self._ms_at(self._pointer.x()))
        else:
            return None
        return self.x_of(ms), name + format_time(ms / 1000)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        track = QRectF(self.EDGE, self.TOP, self.width() - 2 * self.EDGE, self.TRACK)
        painter.setBrush(theme.color("sunken"))
        painter.drawRoundedRect(track, 4, 4)
        if not self.maximum():
            return
        self._paint_ruler(painter)
        self._paint_part(painter, track)
        first, last = self.shown
        at = self.sliderPosition()
        if self._part == "track" and self._pointer is not None:  # where a click would go
            painter.setBrush(theme.color("text2"))
            x = self.x_of(self._ms_at(self._pointer.x()))
            painter.drawRect(QRectF(x - 0.5, self.TOP, 1, self.TRACK))
        if first <= at <= last:
            if self.preview is not None:
                self._paint_handle(painter, self.preview, self.x_of(at), ghost=True)
            self._paint_playhead(painter, self.x_of(at))
        self._paint_bubble(painter)

    def _paint_ruler(self, painter: QPainter) -> None:
        painter.save()
        painter.setFont(theme.font("small"))
        metrics = painter.fontMetrics()
        painter.setPen(theme.color("text2"))
        for ms in ruler_times(self.shown, self.width() - 2 * self.EDGE):
            x, words = self.x_of(ms), ruler_label(ms)
            wide = metrics.horizontalAdvance(words)
            left = min(max(x - wide / 2, 0), self.width() - wide)
            painter.drawText(QPointF(left, metrics.ascent()), words)
            painter.drawLine(QPointF(x, self.TOP - 5), QPointF(x, self.TOP - 1))
        painter.restore()

    def _paint_part(self, painter: QPainter, track: QRectF) -> None:
        """The part to keep: tinted and framed, with a handle at each end."""
        first, last = self.shown
        ends = self.mark_ends()
        if ends["in"] <= last and ends["out"] >= first:  # some of it is in view
            left, right = self.x_of(ends["in"]), self.x_of(ends["out"])
            part = QRectF(left, track.top(), max(right - left, 1), track.height())
            painter.setBrush(theme.color("soft"))
            painter.drawRect(part)
            painter.setBrush(theme.color("accent"))
            painter.drawRect(QRectF(part.left(), part.top(), part.width(), 2))
            painter.drawRect(QRectF(part.left(), part.bottom() - 2, part.width(), 2))
        for name in self._handles():
            self._paint_handle(painter, name, self.x_of(ends[name]))

    def _paint_handle(self, painter: QPainter, name: str, x: float, *, ghost: bool = False) -> None:
        """A bracket with a grip. Under the pointer it is taller and darker; `ghost`: outlined."""
        hot = self._part == name and not ghost
        painter.save()
        box = QRectF(x - self.HANDLE if name == "in" else x, self.TOP, self.HANDLE, self.TRACK)
        if hot:
            box.adjust(0, -2, 0, 2)
        if ghost:
            painter.setPen(QPen(theme.color("accent"), 1.5))
            painter.setBrush(theme.color("surface"))
        else:
            painter.setBrush(theme.color("accent_hover" if hot else "accent"))
        painter.drawRoundedRect(box, 3, 3)
        painter.setPen(QPen(theme.color("accent" if ghost else "on_accent"), 1.5))
        middle = box.center()
        for dx in (-1.5, 1.5):
            painter.drawLine(middle + QPointF(dx, -5), middle + QPointF(dx, 5))
        painter.restore()

    def _paint_playhead(self, painter: QPainter, x: float) -> None:
        """A line through the track, hanging from a grip in the ruler."""
        painter.save()
        bottom = self.TOP + self.TRACK
        painter.setBrush(theme.color("surface"))  # a light edge, so it stands out on the part
        painter.drawRect(QRectF(x - 2, self.TOP, 4, self.TRACK))
        painter.setBrush(theme.color("accent_hover" if self._part == "head" else "text"))
        painter.drawRect(QRectF(x - 1, self.TOP - 2, 2, bottom - self.TOP + 2))
        grip = [(-6, -10), (6, -10), (6, -4), (0, 2), (-6, -4)]
        painter.drawPolygon(QPolygonF([QPointF(x + dx, self.TOP + dy) for dx, dy in grip]))
        painter.restore()

    def _paint_bubble(self, painter: QPainter) -> None:
        said = self.bubble()
        if said is None:
            return
        x, words = said
        painter.setFont(theme.font("small"))
        metrics = painter.fontMetrics()
        wide = metrics.horizontalAdvance(words) + 12
        left = min(max(x - wide / 2, 0), self.width() - wide)
        label = QRectF(left, 0, wide, self.TOP - 3)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(theme.color("text"))
        painter.drawRoundedRect(label, 4, 4)
        painter.setPen(theme.color("page"))
        painter.drawText(label, Qt.AlignmentFlag.AlignCenter, words)


class OverviewStrip(QWidget):
    """The whole clip while the timeline is zoomed: the marked part, the playhead and a window
    for the part the timeline shows. Drag the window to move, its edges to zoom."""

    EDGE = 8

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
        return max(self.width() - 2 * self.EDGE, 1)

    def window_x(self) -> tuple[float, float]:
        """The window's sides in widget coordinates."""
        left, right = strip_window(self.timeline.shown, self.timeline.maximum(), self._width())
        return left + self.EDGE, right + self.EDGE

    def _ms_at(self, x: float) -> float:
        share = (x - self.EDGE) / self._width()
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
        if part == "move":
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self.timeline.held = True

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        x = event.position().x()
        if self._grab is None:
            self._show_cursor(x)
            return
        part, at, view = self._grab
        total = self.timeline.maximum()
        self.timeline.look_at(strip_drag(view, part, x - at, total, self._width()))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._grab is not None:
            self._grab = None
            self.timeline.held = False
            self._show_cursor(event.position().x())

    def _show_cursor(self, x: float) -> None:
        shapes = {
            "left": Qt.CursorShape.SizeHorCursor,
            "right": Qt.CursorShape.SizeHorCursor,
            "move": Qt.CursorShape.OpenHandCursor,
        }
        part = strip_part(x, self.window_x())
        self.setCursor(shapes.get(part or "", Qt.CursorShape.PointingHandCursor))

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
            return self.EDGE + min(max(ms / total, 0.0), 1.0) * width

        painter.setBrush(theme.color("sunken"))
        painter.drawRoundedRect(QRectF(self.EDGE, middle - 3, width, 6), 3, 3)
        ends = self.timeline.mark_ends()
        if self.timeline.marked:
            painter.setBrush(theme.color("done"))
            left = x_of(ends["in"])
            painter.drawRect(QRectF(left, middle - 3, max(x_of(ends["out"]) - left, 2), 6))
        painter.setBrush(theme.color("text"))
        painter.drawRect(QRectF(x_of(self.timeline.sliderPosition()) - 1, middle - 7, 2, 14))
        left, right = self.window_x()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(theme.color("control"), 2))
        painter.drawRoundedRect(QRectF(left, 2, right - left, self.height() - 4), 4, 4)
