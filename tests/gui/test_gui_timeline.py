"""gui/timeline.py and the player's controls: the zoom and strip arithmetic, the wheel, dragging
the strip and the marks, the menu and the keys."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.gui.player import ACTIONS, ClipPlayer
from clipdump.gui.timeline import (
    MIN_WINDOW,
    MIN_ZOOM_MS,
    strip_drag,
    strip_part,
    strip_window,
    wheel_pan,
    wheel_zoom,
)

HOUR = 3_600_000
LEFT = Qt.MouseButton.LeftButton
SHIFT = Qt.KeyboardModifier.ShiftModifier
CTRL = Qt.KeyboardModifier.ControlModifier
NONE = Qt.KeyboardModifier.NoModifier


def test_the_wheel_zooms_around_the_pointer() -> None:
    view = wheel_zoom((0, 100_000), 25_000, 1, 100_000)
    assert view == (5_000, 85_000)  # 25 s stays a quarter of the way along
    assert wheel_zoom(view, 25_000, -1, 100_000) == (0, 100_000)  # and back
    assert wheel_zoom((0, 100_000), 100_000, 1, 100_000) == (20_000, 100_000)
    assert wheel_zoom((10_000, 20_000), 50_000, 1, 100_000) == (46_000, 54_000)  # beside the view
    closest = wheel_zoom((0, 100_000), 50_000, 100, 100_000)
    assert closest[1] - closest[0] == MIN_ZOOM_MS
    assert wheel_zoom((0, 100_000), 50_000, -100, 100_000) == (0, 100_000)
    assert wheel_zoom((0, 1_000), 500, 3, 1_000) == (0, 1_000)  # shorter than the minimum


def test_shift_and_the_wheel_move_sideways_inside_the_clip() -> None:
    assert wheel_pan((40_000, 60_000), 1, 100_000) == (36_000, 56_000)
    assert wheel_pan((40_000, 60_000), -1, 100_000) == (44_000, 64_000)
    assert wheel_pan((0, 20_000), 5, 100_000) == (0, 20_000)
    assert wheel_pan((80_000, 100_000), -5, 100_000) == (80_000, 100_000)


def test_the_strip_window_can_always_be_grabbed() -> None:
    assert strip_window((15_000, 45_000), 60_000, 600) == (150, 450)
    left, right = strip_window((1_800_000, 1_802_000), HOUR, 600)  # 2 s of an hour
    assert right - left == MIN_WINDOW and left < 300.2 < right
    assert strip_window((0, 2_000), HOUR, 600) == (0, MIN_WINDOW)
    assert strip_window((HOUR - 2_000, HOUR), HOUR, 600) == (600 - MIN_WINDOW, 600)
    window = (300.0, 300.0 + MIN_WINDOW)
    assert [strip_part(x, window) for x in (290, 300, 312, 324, 332)] == [
        None, "left", "move", "right", None,
    ]  # fmt: skip


def test_dragging_the_strip_window_and_its_edges() -> None:
    view = (20_000, 40_000)
    assert strip_drag(view, "move", 60, 60_000, 600) == (26_000, 46_000)
    assert strip_drag(view, "move", 6000, 60_000, 600) == (40_000, 60_000)
    assert strip_drag(view, "left", -100, 60_000, 600) == (10_000, 40_000)
    assert strip_drag(view, "left", 600, 60_000, 600) == (40_000 - MIN_ZOOM_MS, 40_000)
    assert strip_drag(view, "right", 100, 60_000, 600) == (20_000, 50_000)
    assert strip_drag(view, "right", -600, 60_000, 600) == (20_000, 20_000 + MIN_ZOOM_MS)


@pytest.fixture
def player(qtbot: QtBot, monkeypatch: pytest.MonkeyPatch) -> ClipPlayer:
    """A one-minute "clip" without a file: the player's position is a number the test holds."""
    widget = ClipPlayer()
    qtbot.addWidget(widget)
    at = [0]
    monkeypatch.setattr(widget.player, "position", lambda: at[0])
    monkeypatch.setattr(widget.player, "duration", lambda: 60_000)
    monkeypatch.setattr(widget.player, "setPosition", lambda ms: at.__setitem__(0, ms))
    widget.path = Path("clip.mp4")
    widget.fps = Fraction(100)
    for button in widget._buttons:
        button.setEnabled(True)
    widget._duration_changed(60_000)  # not shown: the sizes set here stay
    widget.timeline.resize(616, 28)
    widget.strip.resize(616, 20)
    return widget


def wheel(widget: object, x: float, notches: int, modifiers: Qt.KeyboardModifier = NONE) -> bool:
    at = QPointF(x, 10)
    event = QWheelEvent(
        at, at, QPoint(), QPoint(0, 120 * notches), Qt.MouseButton.NoButton, modifiers,
        Qt.ScrollPhase.NoScrollPhase, False,
    )  # fmt: skip
    QApplication.sendEvent(widget, event)  # type: ignore[arg-type]
    return event.isAccepted()


def test_wheel_on_timeline_and_strip_shows_the_strip_and_ends_the_hint(
    player: ClipPlayer,
) -> None:
    zoomed: list[bool] = []
    player.zoomed.connect(lambda: zoomed.append(True))
    assert player.strip.isHidden() and not player.hint.isHidden()
    height = player.sizeHint().height()

    assert wheel(player.timeline, 308, 1)  # the middle
    assert player.timeline.view == (6_000, 54_000)
    assert not player.strip.isHidden() and not player.show_all_button.isHidden()
    assert (player.view_start.text(), player.view_end.text()) == ("0:06.000", "0:54.000")
    assert zoomed == [True] and player.hint.isHidden()
    assert player.sizeHint().height() <= height  # the strip's room was there before

    wheel(player.timeline, 308, -1, SHIFT)
    assert player.timeline.view == (12_000, 60_000)
    assert player.timeline.looked_away  # the playhead (at 0) is left behind
    player._show_position(100)
    assert player.timeline.view == (12_000, 60_000)  # and does not pull the view back
    player.skip(5)  # an explicit move is followed again
    player._show_position(5_000)
    assert player.timeline.view is not None and player.timeline.view[0] <= 5_000

    wheel(player.strip, 8, 1)  # over the start of the whole clip
    assert player.timeline.view is not None and player.timeline.view[0] == 0
    player.show_all_button.click()
    assert player.timeline.view is None and player.strip.isHidden() and zoomed == [True]


def test_the_wheel_over_the_picture_is_left_to_the_page(player: ClipPlayer) -> None:
    assert not wheel(player.video.viewport(), 100, 1)
    assert player.timeline.view is None


def test_dragging_on_the_strip(qtbot: QtBot, player: ClipPlayer) -> None:
    timeline, strip = player.timeline, player.strip
    timeline.set_view((15_000, 30_000))  # x 158..308 of the strip
    qtbot.mousePress(strip, LEFT, pos=QPoint(233, 10))
    qtbot.mouseMove(strip, QPoint(293, 10))
    qtbot.mouseRelease(strip, LEFT, pos=QPoint(293, 10))
    assert timeline.view == (21_000, 36_000) and not timeline.held
    qtbot.mousePress(strip, LEFT, pos=QPoint(368, 10))  # its right edge
    qtbot.mouseMove(strip, QPoint(428, 10))
    qtbot.mouseRelease(strip, LEFT, pos=QPoint(428, 10))
    assert timeline.view == (21_000, 42_000)
    qtbot.mousePress(strip, LEFT, pos=QPoint(558, 10))  # beside it: jump there
    qtbot.mouseRelease(strip, LEFT, pos=QPoint(558, 10))
    assert timeline.view == (39_000, 60_000)


def test_dragging_a_mark(qtbot: QtBot, player: ClipPlayer) -> None:
    timeline = player.timeline
    player.set_marks(15.0, 30.0)  # x 158 and 308
    qtbot.mousePress(timeline, LEFT, pos=QPoint(158, 14))
    qtbot.mouseMove(timeline, QPoint(208, 14))
    qtbot.mouseRelease(timeline, LEFT, pos=QPoint(208, 14))
    assert (player.mark_in, player.mark_out) == (20.0, 30.0)
    assert player.position == 20.0 and not timeline.held
    qtbot.mousePress(timeline, LEFT, pos=QPoint(308, 14))
    qtbot.mouseMove(timeline, QPoint(8, 14))  # past the start mark: stops a frame after it
    qtbot.mouseRelease(timeline, LEFT, pos=QPoint(8, 14))
    assert player.mark_in == 20.0 and player.mark_out == pytest.approx(20.01)


def test_the_playhead_on_a_mark_can_still_be_dragged(player: ClipPlayer) -> None:
    timeline = player.timeline
    player.set_marks(15.0, 30.0)
    timeline.setValue(15_000)
    x = timeline.x_of(15_000)
    assert timeline.mark_at(x, 14) is None  # the middle: the playhead
    assert timeline.mark_at(x, 3) == "in"  # the end of the handle: the mark
    assert timeline.mark_at(x + 40, 3) is None


def test_the_menu_lists_every_action_with_its_key(player: ClipPlayer) -> None:
    listed = [a.text() for a in player.menu.actions() if not a.isSeparator()]
    assert listed == [f"{e[1]}\t{e[2]}" for e in ACTIONS if e is not None]
    player.more_button.click()
    assert player.menu.isVisible()
    player.menu.hide()


def test_keys(qtbot: QtBot, player: ClipPlayer) -> None:
    def key(k: Qt.Key, modifiers: Qt.KeyboardModifier = NONE) -> None:
        qtbot.keyClick(player, k, modifiers)

    key(Qt.Key.Key_End)
    assert player.position == 60.0
    key(Qt.Key.Key_Left, CTRL)
    assert player.position == 55.0
    key(Qt.Key.Key_Comma)
    assert player.position == pytest.approx(54.99)
    key(Qt.Key.Key_I)
    key(Qt.Key.Key_X)
    assert player.mark_in is None
    key(Qt.Key.Key_Plus)
    assert player.timeline.view is not None
    key(Qt.Key.Key_Minus)
    assert player.timeline.view is None
    key(Qt.Key.Key_Z)  # nothing marked: nothing happens
    assert player.timeline.view is None
    player.set_marks(10.0, 20.0)
    key(Qt.Key.Key_Z)
    assert player.timeline.view == (9_000, 21_000)
    key(Qt.Key.Key_Z, SHIFT)
    assert player.timeline.view is None


def test_clicking_the_picture_plays(
    qtbot: QtBot, player: ClipPlayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    played: list[bool] = []
    monkeypatch.setattr(player.player, "play", lambda: played.append(True))
    qtbot.mouseClick(player.video.viewport(), LEFT)
    assert played == [True]
