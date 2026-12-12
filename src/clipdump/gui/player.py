"""The clip preview: QtMultimedia player, a scrubbable timeline that shows the in/out range,
frame stepping, and in/out marks (buttons, or the I and O keys).

The marks are plain seconds; the Clip tools page hands them straight to the core (`trim`,
`export`), which checks them. Nothing here decides anything about the file.

Keys while the player has focus: Space play/pause, I mark in, O mark out, Left/Right (or
, and .) one frame back/forward, Shift+Left/Right one second.
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QRect, Qt, QUrl, Signal
from PySide6.QtGui import QKeyEvent, QPainter, QPaintEvent
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
    QWidget,
)

from clipdump.core.units import format_time
from clipdump.gui.widgets import accent


class Timeline(QSlider):
    """A horizontal slider in milliseconds that also paints the in..out range."""

    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.mark_in: float | None = None
        self.mark_out: float | None = None
        self.setRange(0, 0)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # keys go to the player

    def _x_of(self, ms: int) -> int:
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        groove = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderGroove, self
        )
        handle = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, self
        )
        span = groove.width() - handle.width()
        position = QStyle.sliderPositionFromValue(self.minimum(), self.maximum(), ms, span)
        return groove.x() + handle.width() // 2 + position

    def paintEvent(self, event: QPaintEvent) -> None:
        if self.maximum() > 0 and (self.mark_in is not None or self.mark_out is not None):
            painter = QPainter(self)
            color = accent(self)
            color.setAlpha(170)
            start = self._x_of(int((self.mark_in or 0) * 1000))
            end_ms = self.maximum() if self.mark_out is None else int(self.mark_out * 1000)
            end = self._x_of(end_ms)
            painter.fillRect(QRect(start, 2, max(end - start, 2), self.height() - 4), color)
            painter.end()
        super().paintEvent(event)


class ClipPlayer(QWidget):
    marks_changed = Signal()
    loaded = Signal(float)  # duration in seconds, once known

    def __init__(self) -> None:
        super().__init__()
        self.path: Path | None = None
        self.fps = Fraction(60)
        self.mark_in: float | None = None
        self.mark_out: float | None = None

        self.video = QVideoWidget()
        self.video.setMinimumHeight(240)
        self.video.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.video.setStyleSheet("background-color: black;")
        self.video.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.audio = QAudioOutput()
        self.player = QMediaPlayer()
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.player.durationChanged.connect(self._duration_changed)
        self.player.positionChanged.connect(self._position_changed)
        self.player.playbackStateChanged.connect(self._state_changed)
        self.player.errorOccurred.connect(self._error)

        self.timeline = Timeline()
        self.timeline.sliderMoved.connect(self.player.setPosition)
        self.timeline.sliderPressed.connect(lambda: self.player.setPosition(self.timeline.value()))
        self.time_label = QLabel("0:00.000 / 0:00.000")
        self.play_button = QPushButton("Play")
        self.play_button.clicked.connect(self.toggle_play)
        back = QPushButton("< Frame")
        back.setToolTip("One frame back (Left or ,)")
        back.clicked.connect(lambda: self.step_frames(-1))
        forward = QPushButton("Frame >")
        forward.setToolTip("One frame forward (Right or .)")
        forward.clicked.connect(lambda: self.step_frames(1))
        mark_in = QPushButton("Mark in (I)")
        mark_in.clicked.connect(self.set_in)
        mark_out = QPushButton("Mark out (O)")
        mark_out.clicked.connect(self.set_out)
        clear = QPushButton("Clear marks")
        clear.clicked.connect(self.clear_marks)
        self.status = QLabel()
        self.status.setWordWrap(True)
        for button in (self.play_button, back, forward, mark_in, mark_out, clear):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        controls = QHBoxLayout()
        for button in (self.play_button, back, forward, mark_in, mark_out, clear):
            controls.addWidget(button)
        controls.addStretch()
        controls.addWidget(self.time_label)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.video, 1)
        layout.addWidget(self.timeline)
        layout.addLayout(controls)
        layout.addWidget(self.status)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    # --- Loading and playback ---

    def load(self, path: Path, fps: Fraction | None) -> None:
        self.path = path
        if fps is not None and fps > 0:
            self.fps = fps
        self.clear_marks()
        self.status.setText("")
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.pause()  # shows the first frame
        self.setFocus()

    def unload(self) -> None:
        self.player.stop()
        self.player.setSource(QUrl())
        self.path = None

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

    def _duration_changed(self, ms: int) -> None:
        self.timeline.setRange(0, ms)
        self._position_changed(self.player.position())
        if ms > 0:
            self.loaded.emit(ms / 1000)

    def _position_changed(self, ms: int) -> None:
        if not self.timeline.isSliderDown():
            self.timeline.setValue(ms)
        total = self.player.duration() / 1000
        self.time_label.setText(f"{format_time(ms / 1000)} / {format_time(total)}")

    def _state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.play_button.setText("Pause" if playing else "Play")

    def _error(self, _error: QMediaPlayer.Error, message: str) -> None:
        self.status.setText(
            f"The preview cannot play this clip ({message}). Trim and export still work: "
            "type the times in the In and Out fields."
        )
