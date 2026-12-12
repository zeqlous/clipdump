"""The clip preview: QtMultimedia player, a scrubbable timeline that shows the in/out range,
frame stepping, and in/out marks (buttons, or the I and O keys).

The marks are plain seconds; the Edit clips page hands them straight to the core (`trim`,
`export`), which checks them. Nothing here decides anything about the file.

Keys while the player has focus: Space play/pause, I mark in, O mark out, Left/Right (or
, and .) one frame back/forward, Shift+Left/Right one second.
"""

from __future__ import annotations

import re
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
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsScene,
    QGraphicsView,
    QSizePolicy,
    QSlider,
    QWidget,
)

from clipdump.core.units import format_time
from clipdump.gui import theme
from clipdump.gui.controls import box, button, column, row, text

TICK_MS = 33  # the time and timeline are updated at most about 30 times a second
SEEK_MS = 100  # while dragging, the player is asked to seek at most 10 times a second
SEEK_PATIENCE = 4  # slots to wait for a seek's picture before giving up on it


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

    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.mark_in: float | None = None
        self.mark_out: float | None = None
        self.setRange(0, 0)
        self.setFixedHeight(28)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # keys go to the player

    def x_of(self, ms: float) -> float:
        share = min(max(ms / self.maximum(), 0.0), 1.0) if self.maximum() else 0.0
        return self.EDGE + share * (self.width() - 2 * self.EDGE)

    def _ms_at(self, x: float) -> int:
        share = (x - self.EDGE) / max(self.width() - 2 * self.EDGE, 1)
        return round(min(max(share, 0.0), 1.0) * self.maximum())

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
        if self.mark_in is not None or self.mark_out is not None:
            start = self.x_of((self.mark_in or 0) * 1000)
            end = right if self.mark_out is None else self.x_of(self.mark_out * 1000)
            painter.setBrush(theme.color("done"))
            painter.drawRect(QRectF(start, middle - 4, max(end - start, 2), 8))
            for x in (start, end):
                painter.drawRoundedRect(QRectF(x - 2, middle - 12, 4, 24), 2, 2)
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
        self.time_label = text("")
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.play_button = button("Play", self.toggle_play, tip="Space")
        self.play_button.setMinimumWidth(80)
        back = button("\u2039 Frame", lambda: self.step_frames(-1), tip="One frame back (Left)")
        forward = button(
            "Frame \u203a", lambda: self.step_frames(1), tip="One frame forward (Right)"
        )
        mark_in = button("Start here (I)", self.set_in)
        mark_out = button("End here (O)", self.set_out)
        clear = button("Clear", self.clear_marks, kind="link")
        self.status = text("", "small", "warn", wrap=True)
        self.status.hide()
        self._buttons = (self.play_button, back, forward, mark_in, mark_out, clear)
        for widget in self._buttons:
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            widget.setEnabled(False)  # until a clip is open
        self.frame = box("screen", (self.video, 1), margin=0)
        layout = column(
            (self.frame, 1),
            self.timeline,
            row(self.play_button, back, forward, None, self.time_label),
            row(mark_in, mark_out, clear, None),
            self.status,
        )
        layout.addStretch(0)  # below the buttons, once the screen has its full height
        self.setLayout(layout)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._fit_time_label(0)
        self._show_position(0)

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
        for widget in self._buttons:
            widget.setEnabled(True)
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.pause()  # shows the first frame
        self.setFocus()

    def unload(self) -> None:
        self.player.stop()
        self.player.setSource(QUrl())
        self.path = None
        for widget in self._buttons:
            widget.setEnabled(False)

    @property
    def duration(self) -> float:
        return self.player.duration() / 1000

    @property
    def position(self) -> float:
        return self.player.position() / 1000

    def seek(self, seconds: float) -> None:
        self.player.setPosition(max(round(seconds * 1000), 0))

    def toggle_play(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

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
        self.marks_changed.emit()

    # --- Qt events ---

    def resizeEvent(self, event: QResizeEvent) -> None:
        # No higher than a 16:9 picture needs, so the buttons stay close to it.
        self.frame.setMaximumHeight(max(round(self.width() * 0.6), 200))
        super().resizeEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        big = event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        if key == Qt.Key.Key_I:
            self.set_in()
        elif key == Qt.Key.Key_O:
            self.set_out()
        elif key == Qt.Key.Key_Space:
            self.toggle_play()
        elif key in (Qt.Key.Key_Left, Qt.Key.Key_Comma):
            self.seek(self.position - 1) if big else self.step_frames(-1)
        elif key in (Qt.Key.Key_Right, Qt.Key.Key_Period):
            self.seek(self.position + 1) if big else self.step_frames(1)
        else:
            super().keyPressEvent(event)

    # --- Scrubbing and the position ---

    def _scrub(self, ms: int) -> None:
        """Dragging: seek now, or with the next slot. A seek for every mouse move never lets
        the player finish one, so no picture appears until the mouse stops."""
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

    def _picture_arrived(self) -> None:
        self._slots_waited = None

    def _duration_changed(self, ms: int) -> None:
        self.timeline.setRange(0, ms)
        self._fit_time_label(ms)
        self._show_position(self.player.position())
        if ms > 0:
            self.loaded.emit(ms / 1000)

    def _position_changed(self, ms: int) -> None:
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
