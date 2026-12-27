"""gui/timeline.py and the player's controls: the zoom and strip arithmetic, the wheel, dragging
the strip and the marks, the menu and the keys."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core.units import format_time
from clipdump.gui import theme
from clipdump.gui.player import ACTIONS, HINT, HINTS, NO_CLIP, ClipPlayer
from clipdump.gui.timeline import (
    LABEL_ROOM,
    MIN_WINDOW,
    MIN_ZOOM_MS,
    RULER_STEPS,
    ruler_label,
    ruler_times,
    strip_drag,
    strip_part,
    strip_window,
    wheel_pan,
    wheel_zoom,
)

from .support import cut_texts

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
    widget.timeline.resize(628, widget.timeline.height())  # 100 ms a pixel, from x 14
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


def test_wheel_on_timeline_and_strip_shows_the_strip(
    player: ClipPlayer,
) -> None:
    assert not player.strip.isVisibleTo(player) and player.hint.isVisibleTo(player)
    height = player.sizeHint().height()

    assert wheel(player.timeline, 314, 1)  # the middle
    assert player.timeline.view == (6_000, 54_000)
    assert player.strip.isVisibleTo(player) and player.show_all_button.isVisibleTo(player)
    assert not player.hint.isVisibleTo(player)  # they share one place,
    assert player.sizeHint().height() == height  # so nothing jumps

    wheel(player.timeline, 314, -1, SHIFT)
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
    assert player.timeline.view is None and not player.strip.isVisibleTo(player)


def test_the_wheel_over_the_picture_is_left_to_the_page(player: ClipPlayer) -> None:
    assert not wheel(player.video.viewport(), 100, 1)
    assert player.timeline.view is None


def test_dragging_on_the_strip(qtbot: QtBot, player: ClipPlayer) -> None:
    timeline, strip = player.timeline, player.strip
    timeline.set_view((15_000, 30_000))  # x 158..308 of the strip
    strip.resize(616, 20)  # it was given another size when it came into view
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
    player.set_marks(15.0, 30.0)  # x 164 and 314
    qtbot.mousePress(timeline, LEFT, pos=QPoint(164, 40))
    qtbot.mouseMove(timeline, QPoint(214, 40))
    qtbot.mouseRelease(timeline, LEFT, pos=QPoint(214, 40))
    assert (player.mark_in, player.mark_out) == (20.0, 30.0)
    assert player.position == 20.0 and not timeline.held
    qtbot.mousePress(timeline, LEFT, pos=QPoint(314, 40))
    qtbot.mouseMove(timeline, QPoint(14, 40))  # past the start mark: stops a frame after it
    qtbot.mouseRelease(timeline, LEFT, pos=QPoint(14, 40))
    assert player.mark_in == 20.0 and player.mark_out == pytest.approx(20.01)


def test_the_playhead_on_a_mark_can_still_be_dragged(player: ClipPlayer) -> None:
    timeline = player.timeline
    player.set_marks(15.0, 30.0)
    timeline.setValue(15_000)
    x = timeline.x_of(15_000)
    assert timeline.part_at(x, 12) == "head"  # its grip, up in the ruler
    assert timeline.part_at(x, 40) == "in"  # in the track: the handle
    assert timeline.part_at(x + 40, 40) == "track"


HAND, OPEN, CLOSED, SIDEWAYS = (
    Qt.CursorShape.PointingHandCursor,
    Qt.CursorShape.OpenHandCursor,
    Qt.CursorShape.ClosedHandCursor,
    Qt.CursorShape.SizeHorCursor,
)


def test_the_cursor_and_the_words_say_what_a_press_does(qtbot: QtBot, player: ClipPlayer) -> None:
    timeline = player.timeline
    player.show()  # Qt only tells visible widgets where the pointer is
    qtbot.wait(20)
    player.set_marks(15.0, 30.0)
    timeline.setValue(20_000)
    start, end, head, free = (round(timeline.x_of(s * 1000)) for s in (15, 30, 20, 50))
    seen = {}
    for name, x in {"track": free, "in": start - 4, "out": end + 4, "head": head}.items():
        qtbot.mouseMove(timeline, QPoint(x, 40))
        bubble = timeline.bubble()
        assert bubble is not None
        seen[name] = (timeline.cursor().shape(), bubble[1], player.hint.text())
    assert seen == {
        "track": (HAND, format_time(timeline._ms_at(free) / 1000), HINTS["track"]),
        "in": (SIDEWAYS, "Start 0:15.000", HINTS["in"]),
        "out": (SIDEWAYS, "End 0:30.000", HINTS["out"]),
        "head": (OPEN, "0:20.000", HINTS["head"]),
    }
    qtbot.mousePress(timeline, LEFT, pos=QPoint(head, 40))
    assert timeline.cursor().shape() == CLOSED
    qtbot.mouseMove(timeline, QPoint(start - 4, 40))  # over a handle, still holding the playhead
    assert timeline.cursor().shape() == CLOSED and timeline.sliderPosition() < 15_000
    assert player.mark_in == 15.0
    qtbot.mouseRelease(timeline, LEFT, pos=QPoint(start - 4, 40))
    assert timeline.cursor().shape() == SIDEWAYS
    QApplication.sendEvent(timeline, QEvent(QEvent.Type.Leave))
    assert timeline.bubble() is None and player.hint.text() == HINT


def test_without_a_clip_the_timeline_promises_nothing(qtbot: QtBot) -> None:
    empty = ClipPlayer()
    qtbot.addWidget(empty)
    empty.show()
    empty.timeline.resize(628, empty.timeline.height())
    qtbot.mouseMove(empty.timeline, QPoint(300, 40))
    assert empty.timeline.cursor().shape() == Qt.CursorShape.ArrowCursor
    assert empty.timeline.bubble() is None and empty.hint.text() == NO_CLIP
    qtbot.mousePress(empty.timeline, LEFT, pos=QPoint(300, 40))
    assert not empty.timeline.isSliderDown()


def test_the_ends_can_be_dragged_before_anything_is_marked(
    qtbot: QtBot, player: ClipPlayer
) -> None:
    timeline = player.timeline

    def drag(start: int, end: int) -> None:
        qtbot.mousePress(timeline, LEFT, pos=QPoint(start, 40))
        qtbot.mouseMove(timeline, QPoint(end, 40))
        qtbot.mouseRelease(timeline, LEFT, pos=QPoint(end, 40))

    assert timeline.part_at(8, 40) == "in" and timeline.part_at(620, 40) == "out"
    drag(8, 108)  # taken 6 px beside the mark: it moves by what the pointer moves, no jump
    assert (player.mark_in, player.mark_out) == (10.0, None)
    drag(620, 520)
    assert (player.mark_in, player.mark_out) == (10.0, 50.0)
    drag(108, 0)  # back to the clip's own ends: nothing is marked any more
    drag(520, 628)
    assert (player.mark_in, player.mark_out) == (None, None)


def test_a_click_on_a_handle_moves_nothing(qtbot: QtBot, player: ClipPlayer) -> None:
    player.seek(20)
    qtbot.mouseClick(player.timeline, LEFT, pos=QPoint(620, 40))
    assert player.position == 20.0 and player.mark_out is None


def test_the_mark_buttons_show_on_the_timeline_what_they_do(player: ClipPlayer) -> None:
    timeline = player.timeline
    timeline.setValue(20_000)
    for button, mark, name in (
        (player.mark_in_button, "in", "Start"),
        (player.mark_out_button, "out", "End"),
    ):
        QApplication.sendEvent(button, QEvent(QEvent.Type.Enter))
        assert timeline.preview == mark and timeline.bubble() == (214, f"{name} 0:20.000")
        assert player.hint.text() == HINTS[f"mark_{mark}"]
        QApplication.sendEvent(button, QEvent(QEvent.Type.Leave))
        assert timeline.preview is None and timeline.bubble() is None


def test_the_buttons_are_right_under_the_timeline(qtbot: QtBot, player: ClipPlayer) -> None:
    """One panel, and no gap: that is what shows that they belong together."""
    player.resize(640, 640)
    player.show()
    qtbot.wait(20)
    assert player.panel.isAncestorOf(player.timeline)
    gap = player.mark_in_button.geometry().top() - player.timeline.geometry().bottom()
    assert 0 < gap <= 12
    for button in player._buttons:
        assert player.panel.isAncestorOf(button)


def test_the_first_row_mirrors_the_timeline(qtbot: QtBot, player: ClipPlayer) -> None:
    """Start at the left, playing exactly in the middle with back and forward beside it, end at
    the right: at the narrowest and at a usual width."""
    player._duration_changed(HOUR)
    player.show()
    for width in (player.minimumSizeHint().width(), 680):
        player.resize(width, 640)
        qtbot.wait(20)
        middle = {b: b.geometry().center().x() for b in player._buttons}
        line = player.timeline.geometry()
        assert abs(middle[player.play_button] - line.center().x()) <= 2, width
        order = [
            player.mark_in_button, player.back_button, player.play_button, player.on_button,
            player.mark_out_button,
        ]  # fmt: skip
        assert [middle[b] for b in order] == sorted(middle[b] for b in order)
        assert len({b.geometry().center().y() for b in order}) == 1
        assert order[0].geometry().left() - line.left() <= 2
        assert line.right() - order[-1].geometry().right() <= 2
        before = line.center().x() - middle[player.back_button]
        assert abs(before - (middle[player.on_button] - line.center().x())) <= 2


def test_every_button_says_what_it_does_and_does_it(
    player: ClipPlayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    played: list[bool] = []
    monkeypatch.setattr(player.player, "play", lambda: played.append(True))
    shown_keys = {e[0]: e[2] for e in ACTIONS if e is not None}
    for name, button in player._named.items():
        QApplication.sendEvent(button, QEvent(QEvent.Type.Enter))
        said = player.hint.text()
        assert said == HINTS[name] == button.toolTip()
        assert f"Key: {shown_keys[name].split(' or ')[0]}" in said  # the key "All keys" lists
        assert button.text() or button.accessibleName()
        QApplication.sendEvent(button, QEvent(QEvent.Type.Leave))
        assert player.hint.text() == HINT
    player.seek(30)
    player.back_button.click()
    assert player.position == 25.0
    player.on_button.click()
    player.frame_on_button.click()
    assert player.position == pytest.approx(30.01)
    player.frame_back_button.click()
    assert player.position == pytest.approx(30.0)
    player.play_button.click()
    assert played == [True]
    held = [b for b in player._named.values() if b.autoRepeat()]
    assert held == [
        player.back_button, player.on_button, player.frame_back_button, player.frame_on_button,
    ]  # fmt: skip


def test_play_part_clear_and_zoom_only_work_when_they_can(player: ClipPlayer) -> None:
    def can() -> list[bool]:
        shown = (player.play_part_button, player.clear_button, player.zoom_out_button)
        return [button.isEnabled() for button in shown]

    assert can() == [False, False, False] and player.zoom_in_button.isEnabled()
    player.set_marks(10.0, 20.0)
    player.zoom_in_button.click()
    assert can() == [True, True, True] and player.timeline.view is not None
    player.zoom_out_button.click()
    player.clear_button.click()
    assert can() == [False, False, False] and player.mark_in is None


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_every_explanation_fits_the_narrowest_player(
    qtbot: QtBot, qapp: QApplication, player: ClipPlayer, dark: bool
) -> None:
    theme.apply(qapp, dark=dark)
    player._duration_changed(HOUR)  # the widest times
    player.resize(player.minimumSizeHint().width(), 640)
    player.show()
    for part in ("", *HINTS):
        player._explain(part)
        QApplication.processEvents()
        assert cut_texts(player) == [], part
    # What the smallest window leaves for the player: 1080, less the sidebar, the page's margins,
    # and the settings beside it.
    assert player.width() <= 1080 - 232 - 2 * 32 - 344 - 16


def test_the_ruler_has_round_times_with_room_between_them() -> None:
    assert ruler_times((0, 60_000), 600) == list(range(0, 60_001, 10_000))
    assert ruler_times((57_300, 93_000), 600) == list(range(60_000, 90_001, 5_000))
    assert ruler_times((0, 0), 600) == [] and ruler_times((0, 1_000), 0) == []
    for total in (2_000, 47_000, HOUR, 12 * HOUR):
        for width in (300, 1200):
            times = ruler_times((0, total), width)
            assert len(times) <= width / LABEL_ROOM + 1 or times[1] - times[0] == RULER_STEPS[-1]
    assert [ruler_label(ms) for ms in (0, 12_500, 70_000, HOUR)] == [
        "0:00", "0:12.5", "1:10", "1:00:00",
    ]  # fmt: skip


def test_the_menu_lists_every_action_with_its_key(player: ClipPlayer) -> None:
    listed = [a.text() for a in player.menu.actions() if not a.isSeparator()]
    assert listed == [f"{e[1]}\t{e[2]}" for e in ACTIONS if e is not None]
    player.keys_button.click()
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
