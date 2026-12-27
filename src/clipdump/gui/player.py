"""The clip preview: QtMultimedia player, a timeline that shows the in/out range and can be
zoomed (`gui/timeline.py`), and the controls. The timeline and everything that acts on it are one
panel. Under the timeline is a row that mirrors it: "Start here" at the left, playing in the middle,
"End here" at the right. Then the fine steps around the time, and a line that explains what the
pointer is on, with the zoom beside it. "All keys" lists every action, with its key.

The marks are plain seconds; the Clip editing page hands them straight to the core (`trim`,
`export`), which checks them. Nothing here decides anything about the file.

Keys while the player has focus: the table in `ACTIONS`, which is also what "All keys" lists.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, QSizeF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QKeyEvent, QMouseEvent, QResizeEvent, QWheelEvent
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoFrame
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsScene,
    QGraphicsView,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QWidget,
)

from clipdump.core.units import format_time
from clipdump.gui import theme
from clipdump.gui.controls import box, button, centered, column, holder, row, text
from clipdump.gui.theme import XS, M, S
from clipdump.gui.timeline import MIN_ZOOM_MS, OverviewStrip, Timeline

TICK_MS = 33  # the time and timeline are updated at most about 30 times a second
SEEK_MS = 100  # while dragging, the player is asked to seek at most 10 times a second
SEEK_PATIENCE = 4  # slots to wait for a seek's picture before giving up on it
LONG_CLIP_SECONDS = 20 * 60
NO_CLIP = "Open a clip to see its timeline here."
HINT = "Drag the two ends inward to keep only a part."
HINTS = {  # what the line under the controls says about the thing the pointer is on
    # Parts of the timeline (`Timeline.part_at`):
    "track": "Click to go there. Scroll to zoom in and out.",
    "head": "Drag to move through the clip.",
    "in": "Drag to choose where the part to keep starts.",
    "out": "Drag to choose where the part to keep ends.",
    # Buttons (the names of `ACTIONS`):
    "mark_in": "The part to keep starts at the playhead. Key: I",
    "mark_out": "The part to keep ends at the playhead. Key: O",
    "play": "Play or pause. Key: Space, or click the picture",
    "skip_back": "Back 5 seconds, hold to go on. Key: Ctrl+Left",
    "skip_on": "Forward 5 seconds, hold to go on. Key: Ctrl+Right",
    "frame_back": "Back one frame, hold to go on. Key: Left",
    "frame_on": "Forward one frame, hold to go on. Key: Right",
    "selection": "Play only the part to keep. Key: P",
    "clear": "Keep the whole clip again. Key: X",
    "zoom_out": "Show more of the clip. Key: -",
    "zoom_in": "Show less of the clip, larger. Key: +",
}
NO_KEY = Qt.KeyboardModifier.NoModifier

# "All keys", in order: (name, label, key shown). None is a separator.
ACTIONS: tuple[tuple[str, str, str] | None, ...] = (
    ("play", "Play or pause", "Space"),
    ("selection", "Play marked part", "P"),
    None,
    ("frame_back", "One frame back", "Left or ,"),
    ("frame_on", "One frame forward", "Right or ."),
    ("second_back", "Back 1 second", "Shift+Left"),
    ("second_on", "Forward 1 second", "Shift+Right"),
    ("skip_back", "Back 5 seconds", "Ctrl+Left"),
    ("skip_on", "Forward 5 seconds", "Ctrl+Right"),
    ("start", "Jump to start", "Home"),
    ("end", "Jump to end", "End"),
    None,
    ("mark_in", "Start here", "I"),
    ("mark_out", "End here", "O"),
    ("clear", "Clear both marks", "X"),
    None,
    ("zoom_in", "Zoom in", "+"),
    ("zoom_out", "Zoom out", "-"),
    ("zoom_marked", "Zoom to marked part", "Z"),
    ("show_all", "Show all", "Shift+Z"),
)


def _whole_seconds(seconds: float) -> str:
    """The clip's length without milliseconds: the row has no room to spare."""
    return format_time(seconds).split(".")[0]


class VideoView(QGraphicsView):
    """The picture. A QGraphicsVideoItem rather than a QVideoWidget: measured on screen,
    QVideoWidget showed only about 100 of a 120 fps clip's frames a second and held others too
    long, which looked like stutter (docs/v0.5.1-decisions.md). Measured again for v0.6 against
    an OpenGL viewport and Qt Quick (docs/history/v0.6-progress.md): this one stayed."""

    clicked = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.item = QGraphicsVideoItem()
        scene = QGraphicsScene(self)
        scene.addItem(self.item)
        self.setScene(scene)
        self.setProperty("look", "screen")
        self.setAcceptDrops(False)  # a clip dropped on the picture is for the window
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

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()  # the page scrolls, not the picture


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
        self.player.mediaStatusChanged.connect(self._go_to_start)
        self.player.positionChanged.connect(self._position_changed)
        self.player.playbackStateChanged.connect(self._state_changed)
        self.player.errorOccurred.connect(self._error)

        self._start_at = 0.0  # where a clip that is being loaded has to begin

        self.timeline = Timeline()
        self.timeline.sliderPressed.connect(lambda: self._scrub(self.timeline.value()))
        self.timeline.sliderMoved.connect(self._scrub)
        self.timeline.sliderReleased.connect(self._scrub_done)
        self.timeline.mark_dragged.connect(self._drag_mark)
        self.timeline.mark_released.connect(self._mark_dropped)
        self.video.clicked.connect(self._picture_clicked)
        self._scrub_to: int | None = None  # where to seek next, while dragging
        self._slots_waited: int | None = None  # None: no seek is waiting for its picture
        self._seek_timer = self._pause_timer(SEEK_MS, self._send_seek)
        self._position_waiting = False  # a position arrived too soon after the last one shown
        self._tick_timer = self._pause_timer(TICK_MS, self._tick_over)
        self._stop_at: int | None = None  # playing the marked part: pause here
        self.time_label = text("", "small")
        self.strip = OverviewStrip(self.timeline)
        self.show_all_button = button(
            "Show all", self._show_all, kind="link", tip="Show the whole clip (Shift+Z)"
        )
        self.play_button = self._icon_button("play", "Play", self.toggle_play, kind="play")
        self.play_button.setIconSize(QSize(20, 20))
        self.back_button = self._icon_button(
            "back", "Back 5 seconds", lambda: self.skip(-5), label="5 s"
        )
        self.on_button = self._icon_button(
            "forward", "Forward 5 seconds", lambda: self.skip(5), label="5 s"
        )
        self.frame_back_button = self._icon_button(
            "frame_back", "Back one frame", lambda: self.step_frames(-1)
        )
        self.frame_on_button = self._icon_button(
            "frame_on", "Forward one frame", lambda: self.step_frames(1)
        )
        # Drawn like the handles of the timeline, and on the side where that handle is.
        self.mark_in_button = self._icon_button(
            "start", "Start here", self.set_in, label="Start here"
        )
        self.mark_out_button = self._icon_button("end", "End here", self.set_out, label="End here")
        for widget in (self.on_button, self.mark_out_button):
            widget.setLayoutDirection(Qt.LayoutDirection.RightToLeft)  # the icon after the words
        for widget in (
            self.back_button, self.on_button, self.frame_back_button, self.frame_on_button,
        ):  # fmt: skip
            widget.setAutoRepeat(True)  # held down, it goes on
        self.play_part_button = button("Play part", self.play_selection, kind="compact")
        self.clear_button = button("Clear", self.clear_marks, kind="link")
        self.zoom_out_button = self._icon_button("zoom_out", "Zoom out", self.timeline.zoom_out)
        self.zoom_in_button = self._icon_button("zoom_in", "Zoom in", self.timeline.zoom_in)
        self.menu = self._build_menu()
        self.keys_button = button(
            "All keys", self._open_menu, kind="link", tip="Every action, with its key"
        )
        # The buttons, by the name of their action: for the words about each and the pointer.
        self._named: dict[str, QPushButton] = {
            "mark_in": self.mark_in_button,
            "mark_out": self.mark_out_button,
            "play": self.play_button,
            "skip_back": self.back_button,
            "skip_on": self.on_button,
            "frame_back": self.frame_back_button,
            "frame_on": self.frame_on_button,
            "selection": self.play_part_button,
            "clear": self.clear_button,
            "zoom_out": self.zoom_out_button,
            "zoom_in": self.zoom_in_button,
        }
        for name, widget in self._named.items():
            widget.setToolTip(HINTS[name])
            widget.installEventFilter(self)
        self.hint = text(NO_CLIP, "small")
        # Its words change under the pointer: they must never change the page's width.
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.timeline.pointed_at.connect(self._explain)
        # One place for two things, so nothing jumps or leaves a gap: the explanation, or while
        # zoomed the whole clip.
        self.zoom_row = holder(row((self.strip, 1), self.show_all_button))
        self.foot = QStackedWidget()
        self.foot.addWidget(self.hint)
        self.foot.addWidget(self.zoom_row)
        self.foot.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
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
        self._buttons = (*self._named.values(), self.keys_button)
        for widget in (*self._buttons, self.show_all_button):
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for widget in self._buttons:
            widget.setEnabled(False)  # until a clip is open
        theme.signals.changed.connect(self._show_icons)
        self.frame = box("screen", (self.video, 1), margin=0)
        self.panel = box(
            "card",
            column(
                self.timeline,
                centered(
                    row(self.mark_in_button, None),
                    row(self.back_button, self.play_button, self.on_button),
                    row(None, self.mark_out_button),
                ),
                gap=XS,
            ),
            centered(
                row(self.play_part_button, self.clear_button, None, gap=XS),
                row(self.frame_back_button, self.time_label, self.frame_on_button, gap=XS),
                row(None, self.keys_button),
            ),
            row((self.foot, 1), self.zoom_out_button, self.zoom_in_button, gap=XS),
            margin=(M, S, M, S),
        )
        layout = column(
            (self.frame, 1),
            self.panel,
            self.long_note,
            self.status,
        )
        layout.addStretch(0)  # below the buttons, once the screen has its full height
        self.setLayout(layout)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._fit_time_label(0)
        self._show_position(0)

    def _icon_button(
        self,
        icon: str,
        name: str,
        on_click: Callable[[], object],
        *,
        label: str = "",
        kind: str = "compact",
    ) -> QPushButton:
        widget = button(label, on_click, kind=kind)
        widget.setIcon(theme.icon(icon))
        widget.setProperty("icon_name", icon)
        widget.setAccessibleName(name)
        return widget

    def _show_icons(self) -> None:
        """The icons of the theme now in use."""
        for widget in self._named.values():
            if widget.property("icon_name"):
                widget.setIcon(theme.icon(str(widget.property("icon_name"))))

    def _build_menu(self) -> QMenu:
        menu = QMenu(self)
        self.actions_by_name: dict[str, QAction] = {}
        do: dict[str, Callable[[], object]] = {
            "play": self.toggle_play,
            "selection": self.play_selection,
            "frame_back": lambda: self.step_frames(-1),
            "frame_on": lambda: self.step_frames(1),
            "second_back": lambda: self.skip(-1),
            "second_on": lambda: self.skip(1),
            "skip_back": lambda: self.skip(-5),
            "skip_on": lambda: self.skip(5),
            "start": self.jump_to_start,
            "end": self.jump_to_end,
            "mark_in": self.set_in,
            "mark_out": self.set_out,
            "clear": self.clear_marks,
            "zoom_in": self.timeline.zoom_in,
            "zoom_out": self.timeline.zoom_out,
            "zoom_marked": self.zoom_to_selection,
            "show_all": self._show_all,
        }
        for entry in ACTIONS:
            if entry is None:
                menu.addSeparator()
                continue
            name, label, key = entry
            # The key after a tab is only shown; `keyPressEvent` is what listens to it.
            action = menu.addAction(f"{label}\t{key}")
            action.triggered.connect(lambda _on=False, run=do[name]: run())
            self.actions_by_name[name] = action
        return menu

    def _open_menu(self) -> None:
        """Without waiting for it to close (`popup`, not `exec`)."""
        self.menu.popup(self.keys_button.mapToGlobal(self.keys_button.rect().bottomLeft()))

    def _pause_timer(self, milliseconds: int, then: object) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        timer.setInterval(milliseconds)
        timer.timeout.connect(then)
        return timer

    # --- Loading and playback ---

    def load(self, path: Path, fps: Fraction | None, start_at: float = 0.0) -> None:
        """`start_at`: the seconds to show first."""
        self.path = path
        self._start_at = start_at
        if fps is not None and fps > 0:
            self.fps = fps
        self.clear_marks()
        self.status.hide()
        self._stop_at = None
        self.timeline.looked_away = False
        self.timeline.set_view(None)
        for widget in self._buttons:
            widget.setEnabled(True)
        self._show_enabled()
        self._explain("")
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.pause()  # shows the first frame
        self.setFocus()

    def _go_to_start(self, status: QMediaPlayer.MediaStatus) -> None:
        """Qt loses a seek made before the clip is loaded, also right after it has said how long
        the clip is and that it can seek."""
        if status == QMediaPlayer.MediaStatus.LoadedMedia and self._start_at > 0:
            self.seek(self._start_at)
            self._start_at = 0.0

    def unload(self) -> None:
        self.player.stop()
        self.player.setSource(QUrl())
        self.path = None
        self._stop_at = None
        self.timeline.set_view(None)
        self.long_note.hide()
        self._explain("")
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
        self.timeline.looked_away = False
        self.player.setPosition(max(round(seconds * 1000), 0))

    def toggle_play(self) -> None:
        self._stop_at = None
        self.timeline.looked_away = False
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

    def _picture_clicked(self) -> None:
        if self.path is not None:
            self.toggle_play()

    def jump_to_start(self) -> None:
        self.seek(0)

    def jump_to_end(self) -> None:
        self.seek(self.duration)

    def skip(self, seconds: float) -> None:
        target = self.position + seconds
        self.seek(min(target, self.duration) if self.duration > 0 else target)

    def zoom_to_selection(self) -> None:
        if self.mark_in is None and self.mark_out is None:
            return
        end = self.duration if self.mark_out is None else self.mark_out
        self.timeline.zoom_to(round((self.mark_in or 0) * 1000), round(end * 1000))

    def _show_all(self) -> None:
        self.timeline.looked_away = False
        self.timeline.set_view(None)

    def _show_zoom(self) -> None:
        zoomed = self.timeline.view is not None
        self.foot.setCurrentWidget(self.zoom_row if zoomed else self.hint)
        self._show_enabled()

    def _explain(self, part: str) -> None:
        """Say what the thing under the pointer does (a key of `HINTS`; "": nothing)."""
        usual = HINT if self.path is not None else NO_CLIP
        self.hint.setText(HINTS.get(part, usual))

    def _show_enabled(self) -> None:
        """The actions that only work some of the time."""
        marked = self.mark_in is not None or self.mark_out is not None
        start, end = self.timeline.shown
        can = {
            "selection": marked,
            "clear": marked,
            "zoom_marked": marked and self.timeline.maximum() > 0,
            "zoom_in": end - start > MIN_ZOOM_MS,
            "zoom_out": self.timeline.view is not None,
            "show_all": self.timeline.view is not None,
        }
        for name, action in self.actions_by_name.items():
            action.setEnabled(self.path is not None and can.get(name, True))
        for name, widget in self._named.items():
            widget.setEnabled(self.actions_by_name[name].isEnabled())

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
        self.strip.update()
        self._stop_at = None
        self._show_enabled()
        self.marks_changed.emit()

    # --- Qt events ---

    def resizeEvent(self, event: QResizeEvent) -> None:
        # No higher than a 16:9 picture needs, so the buttons stay close to it.
        self.frame.setMaximumHeight(max(round(self.width() * 0.6), 200))
        super().resizeEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """The pointer on a button: say what it does. On "Start here" and "End here" the timeline
        also shows it."""
        kind = event.type()
        if kind in (QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.Hide):
            name = next((n for n, widget in self._named.items() if widget is watched), "")
            entered = kind == QEvent.Type.Enter and self.path is not None
            marks = {"mark_in": "in", "mark_out": "out"}
            self.timeline.set_preview(marks.get(name) if entered else None)
            self._explain(name if entered else "")
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        name = self._action_for(event.key(), event.modifiers())
        if name is None:
            super().keyPressEvent(event)
            return
        action = self.actions_by_name[name]
        if action.isEnabled():
            action.trigger()

    def _action_for(self, key: int, modifiers: Qt.KeyboardModifier) -> str | None:
        shift = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)
        ctrl = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Comma):
            return "skip_back" if ctrl else "second_back" if shift else "frame_back"
        if key in (Qt.Key.Key_Right, Qt.Key.Key_Period):
            return "skip_on" if ctrl else "second_on" if shift else "frame_on"
        if ctrl:
            return None  # the window's shortcuts (Ctrl+0 to Ctrl+8)
        if key == Qt.Key.Key_Z:
            return "show_all" if shift else "zoom_marked"
        return {
            Qt.Key.Key_Space: "play",
            Qt.Key.Key_P: "selection",
            Qt.Key.Key_Home: "start",
            Qt.Key.Key_End: "end",
            Qt.Key.Key_I: "mark_in",
            Qt.Key.Key_O: "mark_out",
            Qt.Key.Key_X: "clear",
            Qt.Key.Key_Plus: "zoom_in",
            Qt.Key.Key_Equal: "zoom_in",
            Qt.Key.Key_Minus: "zoom_out",
        }.get(Qt.Key(key))

    # --- Dragging a mark ---

    def _drag_mark(self, mark: str, ms: int) -> None:
        """A dragged mark stops a frame short of the other one; it never removes it. Dragged all
        the way to the clip's own end it is no mark any more: nothing is cut off there."""
        self.player.pause()
        frame = 1 / float(self.fps)
        seconds = ms / 1000
        if mark == "in":
            end = self.duration if self.mark_out is None else self.mark_out
            seconds = max(min(seconds, end - frame), 0.0)
            self.set_marks(seconds if seconds > 0 else None, self.mark_out)
        else:
            seconds = max(seconds, (self.mark_in or 0.0) + frame)
            self.set_marks(self.mark_in, seconds if seconds < self.duration else None)
        self._scrub(round(seconds * 1000))  # shows the picture at the mark

    def _mark_dropped(self, mark: str) -> None:
        self._seek_timer.stop()
        self._scrub_to = self._slots_waited = None
        self.seek(self.timeline.mark_ends()[mark] / 1000)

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
        self.time_label.setText(f"{format_time(ms / 1000)} of {_whole_seconds(total)}")

    def _fit_time_label(self, duration_ms: int) -> None:
        """Give the label the size of the longest text it can show for this clip. With a fixed
        size, a new time only repaints the label; otherwise every tick relayouts the page."""
        metrics = self.time_label.fontMetrics()
        widest = max("0123456789", key=metrics.horizontalAdvance)
        total = duration_ms / 1000
        longest = re.sub(r"\d", widest, f"{format_time(total)} of {_whole_seconds(total)}")
        self.time_label.setFixedSize(metrics.horizontalAdvance(longest) + 2, metrics.lineSpacing())

    def _state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        name = "Pause" if playing else "Play"
        self.play_button.setProperty("icon_name", name.lower())
        self.play_button.setIcon(theme.icon(name.lower()))
        self.play_button.setAccessibleName(name)

    def _error(self, _error: QMediaPlayer.Error, message: str) -> None:
        self.status.setText(
            f"The preview cannot play this clip ({message}). Saving still works: "
            "type the start and end on the right."
        )
        self.status.show()
