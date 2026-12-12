"""The clip preview: QtMultimedia player, a scrubbable timeline that shows the in/out range and
can be zoomed, skipping and frame stepping, and in/out marks (buttons, or the I and O keys).

The marks are plain seconds; the Edit clips page hands them straight to the core (`trim`,
`export`), which checks them. Nothing here decides anything about the file.

Keys while the player has focus: Space play/pause, P play the marked part, Home jump to the
start, I mark in, O mark out, Left/Right (or , and .) one frame back/forward, Shift+Left/Right
one second, Ctrl+Left/Right five seconds.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, QSizeF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QWheelEvent,
)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoFrame
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsScene,
    QGraphicsView,
    QPushButton,
    QSizePolicy,
    QSlider,
    QWidget,
)

from clipdump.core.units import format_time
from clipdump.gui import theme
from clipdump.gui.controls import box, button, column, row, text
from clipdump.gui.theme import XS

TICK_MS = 33  # the time and timeline are updated at most about 30 times a second
SEEK_MS = 100  # while dragging, the player is asked to seek at most 10 times a second
SEEK_PATIENCE = 4  # slots to wait for a seek's picture before giving up on it
MIN_ZOOM_MS = 2000  # the closest the timeline zooms in
LONG_CLIP_SECONDS = 20 * 60


def zoom_window(center: float, span: float, total: int) -> tuple[int, int]:
    """The part of 0..`total` that is `span` long (at least `MIN_ZOOM_MS`), around `center`
    where the ends allow it."""
    span = min(max(span, MIN_ZOOM_MS), total)
    start = min(max(center - span / 2, 0), total - span)
    return round(start), round(start + span)


class VideoView(QGraphicsView):
    """The picture. A QGraphicsVideoItem rather than a QVideoWidget: measured on screen,
    QVideoWidget showed only about 100 of a 120 fps clip's frames a second and held others too
    long, which looked like stutter (docs/v0.5.1-decisions.md)."""

    def __init__(self) -> None:
        super().__init__()
        self.item = QGraphicsVideoItem()
        scene = QGraphicsScene(self)
        scene.addItem(self.item)
        self.setScene(scene)
        self.setProperty("look", "screen")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # keys go to the player

    def sizeHint(self) -> QSize:
        return QSize(640, 360)  # not the scene's size, which follows the widget's

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        size = QSizeF(self.viewport().size())
        self.item.setSize(size)
        self.scene().setSceneRect(QRectF(QPointF(), size))

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()  # the page scrolls, not the picture


class Timeline(QSlider):
    """A slider in milliseconds that also shows the part to keep. A click or a drag anywhere on
    it moves the position there."""

    EDGE = 8  # room for the handle at both ends
    view_changed = Signal()

    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.mark_in: float | None = None
        self.mark_out: float | None = None
        self.view: tuple[int, int] | None = None  # the zoomed part in ms; None: all of it
        self.setRange(0, 0)
        self.setFixedHeight(28)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # keys go to the player

    # --- Zoom ---

    @property
    def shown(self) -> tuple[int, int]:
        return self.view or (0, self.maximum())

    def set_view(self, view: tuple[int, int] | None) -> None:
        if view is not None and view[1] - view[0] >= self.maximum():
            view = None
        if view != self.view:
            self.view = view
            self.update()
            self.view_changed.emit()

    def zoom_in(self) -> None:
        """Half as much, around the playhead if it is in view, else around the middle."""
        start, end = self.shown
        at = self.sliderPosition()
        center = at if start <= at <= end else (start + end) / 2
        self.set_view(zoom_window(center, (end - start) / 2, self.maximum()))

    def zoom_to(self, start_ms: int, end_ms: int) -> None:
        """A part with a little room on both sides."""
        span = (end_ms - start_ms) * 1.2
        self.set_view(zoom_window((start_ms + end_ms) / 2, span, self.maximum()))

    def follow(self, ms: int) -> None:
        """Keep a playhead that left the zoomed part in view, a tenth from the left."""
        if self.view is None or self.isSliderDown():
            return
        start, end = self.view
        if not start <= ms <= end:
            span = end - start
            self.set_view(zoom_window(ms + span * 0.4, span, self.maximum()))

    # --- Positions ---

    def x_of(self, ms: float) -> float:
        start, end = self.shown
        share = min(max((ms - start) / (end - start), 0.0), 1.0) if end > start else 0.0
        return self.EDGE + share * (self.width() - 2 * self.EDGE)

    def _ms_at(self, x: float) -> int:
        start, end = self.shown
        share = (x - self.EDGE) / max(self.width() - 2 * self.EDGE, 1)
        return round(start + min(max(share, 0.0), 1.0) * (end - start))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.setValue(self._ms_at(event.position().x()))
            self.setSliderDown(True)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self.isSliderDown():
            self.setSliderPosition(self._ms_at(event.position().x()))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self.isSliderDown():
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
        if self.mark_in is not None or self.mark_out is not None:
            ends = (
                (self.mark_in or 0) * 1000,
                self.maximum() if self.mark_out is None else self.mark_out * 1000,
            )
            painter.setBrush(theme.color("done"))
            if ends[0] <= last and ends[1] >= first:  # some of the part is in view
                start, end = self.x_of(ends[0]), self.x_of(ends[1])
                painter.drawRect(QRectF(start, middle - 4, max(end - start, 2), 8))
            for ms in ends:
                if first <= ms <= last:
                    painter.drawRoundedRect(QRectF(self.x_of(ms) - 2, middle - 12, 4, 24), 2, 2)
        if first <= self.sliderPosition() <= last:
            painter.setPen(QPen(theme.color("page"), 2))  # a ring, so it stands out on the part
            painter.setBrush(theme.color("text"))
            painter.drawEllipse(QPointF(self.x_of(self.sliderPosition()), middle), 8, 8)


class ClipPlayer(QWidget):
    marks_changed = Signal()
    loaded = Signal(float)  # duration in seconds, once known

    def __init__(self) -> None:
        super().__init__()
        self.path: Path | None = None
        self.fps = Fraction(60)
        self.mark_in: float | None = None
        self.mark_out: float | None = None

        self.video = VideoView()
        self.video.setMinimumHeight(200)
        self.video.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.audio = QAudioOutput()
        self.player = QMediaPlayer()
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video.item)
        self.video.item.videoSink().videoFrameChanged.connect(self._picture_arrived)
        self.player.durationChanged.connect(self._duration_changed)
        self.player.positionChanged.connect(self._position_changed)
        self.player.playbackStateChanged.connect(self._state_changed)
        self.player.errorOccurred.connect(self._error)

        self.timeline = Timeline()
        self.timeline.sliderPressed.connect(lambda: self._scrub(self.timeline.value()))
        self.timeline.sliderMoved.connect(self._scrub)
        self.timeline.sliderReleased.connect(self._scrub_done)
        self._scrub_to: int | None = None  # where to seek next, while dragging
        self._slots_waited: int | None = None  # None: no seek is waiting for its picture
        self._seek_timer = self._pause_timer(SEEK_MS, self._send_seek)
        self._position_waiting = False  # a position arrived too soon after the last one shown
        self._tick_timer = self._pause_timer(TICK_MS, self._tick_over)
        self._stop_at: int | None = None  # playing the marked part: pause here
        self.time_label = text("")
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.play_button = button("Play", self.toggle_play, tip="Play or pause (Space)")
        self.play_button.setMinimumWidth(80)
        self.selection_button = button(
            "Play selection",
            self.play_selection,
            tip="Play from the start mark to the end mark, then stop (P)",
        )
        to_start = button("Jump to start", self.jump_to_start, tip="Back to 0:00 (Home)")
        back = self._small(
            "\u2039 Frame", lambda: self.step_frames(-1), "One frame back (Left or ,)"
        )
        forward = self._small(
            "Frame \u203a", lambda: self.step_frames(1), "One frame forward (Right or .)"
        )
        skips = [
            self._small(label, lambda s=seconds: self.skip(s), tip)
            for label, seconds, tip in (
                ("\u22125 s", -5, "Back 5 seconds (Ctrl+Left)"),
                ("\u22121 s", -1, "Back 1 second (Shift+Left)"),
                ("+1 s", 1, "Forward 1 second (Shift+Right)"),
                ("+5 s", 5, "Forward 5 seconds (Ctrl+Right)"),
            )
        ]
        mark_in = button("Start here (I)", self.set_in)
        mark_out = button("End here (O)", self.set_out)
        clear = button("Clear", self.clear_marks, kind="link")
        self.zoom_in_button = self._small(
            "Zoom in", self.timeline.zoom_in, "Zoom the timeline in around the playhead"
        )
        self.zoom_selection_button = self._small(
            "Zoom to selection", self.zoom_to_selection, "Zoom the timeline to the marked part"
        )
        self.zoom_out_button = self._small(
            "Show all", lambda: self.timeline.set_view(None), "Zoom the timeline out to the whole"
        )
        self.range_label = text("", "small")
        self.long_note = text(
            "Long clip: the preview may stutter. Typing the start and end times is the most "
            "precise way to mark.",
            "small",
            wrap=True,
        )
        self.long_note.hide()
        self.status = text("", "small", "warn", wrap=True)
        self.status.hide()
        self.timeline.view_changed.connect(self._show_zoom)
        self._buttons = (
            self.play_button, self.selection_button, to_start, back, forward, *skips,
            mark_in, mark_out, clear,
            self.zoom_in_button, self.zoom_selection_button, self.zoom_out_button,
        )  # fmt: skip
        for widget in self._buttons:
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            widget.setEnabled(False)  # until a clip is open
        self.frame = box("screen", (self.video, 1), margin=0)
        layout = column(
            (self.frame, 1),
            self.timeline,
            row((self.range_label, 1), self.time_label),
            row(self.play_button, self.selection_button, to_start, None),
            row(*skips[:2], back, forward, *skips[2:], None, gap=XS),
            row(mark_in, mark_out, clear, None),
            row(self.zoom_in_button, self.zoom_selection_button, self.zoom_out_button, None),
            self.long_note,
            self.status,
        )
        layout.addStretch(0)  # below the buttons, once the screen has its full height
        self.setLayout(layout)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._fit_time_label(0)
        self._show_position(0)

    def _small(self, label: str, on_click: Callable[[], object], tip: str) -> QPushButton:
        return button(label, on_click, kind="compact", tip=tip)

    def _pause_timer(self, milliseconds: int, then: object) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        timer.setInterval(milliseconds)
        timer.timeout.connect(then)
        return timer

    # --- Loading and playback ---

    def load(self, path: Path, fps: Fraction | None) -> None:
        self.path = path
        if fps is not None and fps > 0:
            self.fps = fps
        self.clear_marks()
        self.status.hide()
        self._stop_at = None
        self.timeline.set_view(None)
        for widget in self._buttons:
            widget.setEnabled(True)
        self._show_enabled()
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.pause()  # shows the first frame
        self.setFocus()

    def unload(self) -> None:
        self.player.stop()
        self.player.setSource(QUrl())
        self.path = None
        self._stop_at = None
        self.timeline.set_view(None)
        self.long_note.hide()
        for widget in self._buttons:
            widget.setEnabled(False)

    @property
    def duration(self) -> float:
        return self.player.duration() / 1000

    @property
    def position(self) -> float:
        return self.player.position() / 1000

    def seek(self, seconds: float) -> None:
        self._stop_at = None
        self.player.setPosition(max(round(seconds * 1000), 0))

    def toggle_play(self) -> None:
        self._stop_at = None
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def play_selection(self) -> None:
        """Play from the start mark (or the start) to the end mark (or the end), and stop."""
        if self.mark_in is None and self.mark_out is None:
            return
        self.seek(self.mark_in or 0.0)
        if self.mark_out is not None:
            self._stop_at = round(self.mark_out * 1000)
        self.player.play()

    def _stop_if_past(self, ms: float) -> None:
        if self._stop_at is not None and ms >= self._stop_at:
            end, self._stop_at = self._stop_at, None
            self.player.pause()
            self.player.setPosition(end)  # shows the end mark, not what ran past it

    def jump_to_start(self) -> None:
        self.seek(0)

    def skip(self, seconds: float) -> None:
        target = self.position + seconds
        self.seek(min(target, self.duration) if self.duration > 0 else target)

    def zoom_to_selection(self) -> None:
        if self.mark_in is None and self.mark_out is None:
            return
        end = self.duration if self.mark_out is None else self.mark_out
        self.timeline.zoom_to(round((self.mark_in or 0) * 1000), round(end * 1000))

    def _show_zoom(self) -> None:
        start, end = self.timeline.shown
        zoomed = self.timeline.view is not None
        self.range_label.setText(
            f"Showing {format_time(start / 1000)} to {format_time(end / 1000)}" if zoomed else ""
        )
        self._show_enabled()

    def _show_enabled(self) -> None:
        """The buttons that only work some of the time."""
        if self.path is None:
            return
        marked = self.mark_in is not None or self.mark_out is not None
        start, end = self.timeline.shown
        self.selection_button.setEnabled(marked)
        self.zoom_selection_button.setEnabled(marked and self.timeline.maximum() > 0)
        self.zoom_in_button.setEnabled(end - start > MIN_ZOOM_MS)
        self.zoom_out_button.setEnabled(self.timeline.view is not None)

    def step_frames(self, frames: int) -> None:
        """Move by whole frames. QMediaPlayer cannot step decoded frames, so this seeks by
        the frame duration (exact to the millisecond the player works in)."""
        self.player.pause()
        self.seek(self.position + frames / float(self.fps))

    # --- Marks ---

    def set_in(self) -> None:
        self.set_marks(self.position, self.mark_out)

    def set_out(self) -> None:
        self.set_marks(self.mark_in, self.position)

    def clear_marks(self) -> None:
        self.set_marks(None, None)

    def set_marks(self, mark_in: float | None, mark_out: float | None) -> None:
        """Set both marks. An in mark after the out mark drops the out mark (and the other
        way round), so the range shown is always a real one."""
        if mark_in is not None and mark_out is not None and mark_out <= mark_in:
            if mark_in != self.mark_in:
                mark_out = None
            else:
                mark_in = None
        self.mark_in, self.mark_out = mark_in, mark_out
        self.timeline.mark_in, self.timeline.mark_out = mark_in, mark_out
        self.timeline.update()
        self._stop_at = None
        self._show_enabled()
        self.marks_changed.emit()

    # --- Qt events ---

    def resizeEvent(self, event: QResizeEvent) -> None:
        # No higher than a 16:9 picture needs, so the buttons stay close to it.
        self.frame.setMaximumHeight(max(round(self.width() * 0.6), 200))
        super().resizeEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        big = event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        bigger = event.modifiers() & Qt.KeyboardModifier.ControlModifier
        if key == Qt.Key.Key_I:
            self.set_in()
        elif key == Qt.Key.Key_O:
            self.set_out()
        elif key == Qt.Key.Key_Space:
            self.toggle_play()
        elif key == Qt.Key.Key_P:
            self.play_selection()
        elif key == Qt.Key.Key_Home:
            self.jump_to_start()
        elif key in (Qt.Key.Key_Left, Qt.Key.Key_Comma):
            if big or bigger:
                self.skip(-5 if bigger else -1)
            else:
                self.step_frames(-1)
        elif key in (Qt.Key.Key_Right, Qt.Key.Key_Period):
            if big or bigger:
                self.skip(5 if bigger else 1)
            else:
                self.step_frames(1)
        else:
            super().keyPressEvent(event)

    # --- Scrubbing and the position ---

    def _scrub(self, ms: int) -> None:
        """Dragging: seek now, or with the next slot. A seek for every mouse move never lets
        the player finish one, so no picture appears until the mouse stops."""
        self._stop_at = None
        self._scrub_to = ms
        if not self._seek_timer.isActive():
            self._send_seek()

    def _send_seek(self) -> None:
        if self._scrub_to is None:
            return
        # A new seek drops the one in progress, so wait for its picture (but not for ever).
        if self._slots_waited is not None and self._slots_waited < SEEK_PATIENCE:
            self._slots_waited += 1
        else:
            self._slots_waited = 0
            target, self._scrub_to = self._scrub_to, None
            self.player.setPosition(target)
        self._seek_timer.start()

    def _scrub_done(self) -> None:
        """Released: go exactly where the handle was let go."""
        self._seek_timer.stop()
        self._scrub_to = self._slots_waited = None
        self.player.setPosition(self.timeline.value())

    def _picture_arrived(self, frame: QVideoFrame) -> None:
        self._slots_waited = None
        if frame.startTime() >= 0:
            self._stop_if_past(frame.startTime() / 1000)  # to the frame, not the next tick

    def _duration_changed(self, ms: int) -> None:
        self.timeline.setRange(0, ms)
        self._fit_time_label(ms)
        self.long_note.setVisible(ms > LONG_CLIP_SECONDS * 1000)
        self._show_enabled()
        self._show_position(self.player.position())
        if ms > 0:
            self.loaded.emit(ms / 1000)

    def _position_changed(self, ms: int) -> None:
        self._stop_if_past(ms)
        if self._tick_timer.isActive():
            self._position_waiting = True  # shown when the timer ends, so the last one is kept
            return
        self._show_position(ms)
        self._tick_timer.start()

    def _tick_over(self) -> None:
        if self._position_waiting:
            self._position_waiting = False
            self._show_position(self.player.position())
            self._tick_timer.start()

    def _show_position(self, ms: int) -> None:
        if not self.timeline.isSliderDown():
            self.timeline.setValue(ms)
            self.timeline.follow(ms)
        total = self.player.duration() / 1000
        self.time_label.setText(f"{format_time(ms / 1000)} of {format_time(total)}")

    def _fit_time_label(self, duration_ms: int) -> None:
        """Give the label the size of the longest text it can show for this clip. With a fixed
        size, a new time only repaints the label; otherwise every tick relayouts the page."""
        metrics = self.time_label.fontMetrics()
        widest = max("0123456789", key=metrics.horizontalAdvance)
        total = format_time(duration_ms / 1000)
        longest = re.sub(r"\d", widest, f"{total} of {total}")
        self.time_label.setFixedSize(
            metrics.horizontalAdvance(longest) + 2, self.time_label.sizeHint().height()
        )

    def _state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.play_button.setText("Pause" if playing else "Play")

    def _error(self, _error: QMediaPlayer.Error, message: str) -> None:
        self.status.setText(
            f"The preview cannot play this clip ({message}). Saving still works: "
            "type the start and end on the right."
        )
        self.status.show()
