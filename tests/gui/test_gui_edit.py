"""Clip editing: open, marks, plans shown before starting, cut/share/join, cancel."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtWidgets import QApplication, QComboBox
from pytestqt.qtbot import QtBot

from clipdump.core.export import Codec
from clipdump.core.hwdetect import HardwareReport
from clipdump.core.job import JobError
from clipdump.core.presets import Encoder
from clipdump.gui import dialogs, theme
from clipdump.gui.pages import edit
from clipdump.gui.pages.edit import EditPage, suggest_output
from clipdump.gui.session import Session
from clipdump.gui.timeline import MIN_ZOOM_MS, zoom_window

from .conftest import Shown
from .support import cut_texts

CPU_ONLY = HardwareReport(listed=frozenset({Encoder.CPU}), working=frozenset({Encoder.CPU}))


@pytest.fixture(autouse=True)
def cpu_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edit, "detect_encoders", lambda: CPU_ONLY)
    monkeypatch.setattr(edit, "detect_export_encoders", lambda _codec: CPU_ONLY)


@pytest.fixture
def page(qtbot: QtBot, session: Session) -> EditPage:
    session.remember("clip_quality", "archive")
    session.remember("clip_encoder", "cpu")
    widget = EditPage(session)
    qtbot.addWidget(widget)
    widget.refresh()
    return widget


def settle(qtbot: QtBot, page: EditPage) -> None:
    """Wait for lookups (probe, keyframe, encoder test) and the plan timer."""

    def quiet() -> bool:
        timer_idle = not page._plan_timer.isActive()
        return timer_idle and not any(t.isRunning() for t in page._lookups)

    qtbot.waitUntil(quiet, timeout=30_000)
    qtbot.wait(50)  # let the queued result slots run
    qtbot.waitUntil(quiet, timeout=30_000)


def open_clip(qtbot: QtBot, page: EditPage, clip: Path) -> None:
    page.open_clip(clip)
    settle(qtbot, page)
    assert page.info is not None


def save_to(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setattr(dialogs, "ask_save_path", lambda _parent, _caption, _suggestion: path)


def run_job(qtbot: QtBot, page: EditPage) -> None:
    qtbot.waitUntil(lambda: not page.busy, timeout=120_000)


def test_opening_a_clip_shows_its_details(
    qtbot: QtBot, page: EditPage, clip_keyframes: Path, shown: Shown
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    assert page.clip_info.text().startswith("640 \u00d7 360, 30 fps, 0:06 long, H.264")
    assert "2 sound tracks" in page.clip_info.text()
    assert not page.save_button.isEnabled()  # the whole clip as it is: nothing to make
    page.make.choose("share")
    settle(qtbot, page)
    assert "640 \u00d7 360" in page.plan_head.text()  # the whole clip, before any mark
    assert page.save_button.isEnabled()
    assert shown.messages == []


def test_the_lossless_range_is_shown_before_trimming(
    qtbot: QtBot, page: EditPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page.player.set_marks(1.5, 4.0)
    settle(qtbot, page)
    assert (page.in_edit.text(), page.length_edit.text()) == ("0:01.500", "0:02.500")
    assert page.plan_head.text() == "From 0:01.000 to 0:04.000"
    assert "moves back 0.500 s" in page.plan_note.text()
    assert page.cut_encode.widget.isHidden()  # nothing is encoded, so nothing to choose
    page.precise.setChecked(True)
    settle(qtbot, page)
    assert page.plan_head.text() == "From 0:01.500 to 0:04.000, exactly"
    assert "encoded again" in page.plan_note.text()
    assert not page.cut_encode.widget.isHidden()
    assert (page.cut_encode.preset, page.cut_encode.encoder_name) == ("archive", "cpu")


def test_typed_times_become_marks_and_bad_ones_are_explained(
    qtbot: QtBot, page: EditPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page.in_edit.setText("2")
    page.out_edit.setText("0:05")
    page._times_typed()
    assert page.marks() == (2.0, 5.0)
    page.out_edit.setText("1:75")
    page._times_typed()
    assert "invalid time" in page.range_problem.text() and not page.range_problem.isHidden()
    assert page.marks() == (2.0, 5.0)
    page.player.set_marks(2.0, 9.0)  # past the end
    settle(qtbot, page)
    assert "past the end" in page.range_problem.text() and not page.range_problem.isHidden()
    assert not page.save_button.isEnabled()


def test_leaving_the_times_alone_marks_nothing(
    qtbot: QtBot, page: EditPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page._times_typed()  # the focus went through the fields
    assert page.marks() == (None, None)
    page.in_edit.setText("3")
    page._times_typed()
    assert page.marks() == (3.0, None)  # up to the clip's own end
    settle(qtbot, page)
    assert page.save_button.isEnabled()


def test_export_plan_explains_a_cap_that_cannot_fit(
    qtbot: QtBot, page: EditPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page.make.choose("share")
    page.limit.combo.setCurrentIndex(page.limit.combo.findData(None))  # another size
    page.limit.custom.setText("20KB")
    settle(qtbot, page)
    assert "does not fit" in page.plan_note.text() and "--" not in page.plan_note.text()
    assert not page.save_button.isEnabled()
    page.limit.custom.setText("ten")
    settle(qtbot, page)
    assert "size" in page.plan_note.text().lower()


@pytest.mark.slow
def test_trim_writes_a_new_file_and_reports_the_range_used(
    qtbot: QtBot,
    page: EditPage,
    clip_keyframes: Path,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page.player.set_marks(1.5, 4.0)
    final = tmp_path / "cut.mp4"
    save_to(monkeypatch, final)
    page.start_trim()
    run_job(qtbot, page)
    assert shown.messages == []
    assert final.is_file()
    assert page.result_name.text() == "Saved cut.mp4" and page.saved == final
    assert "from 0:01.000 to 0:04.000" in page.result.text()


def test_an_existing_output_is_refused_and_left_alone(
    qtbot: QtBot,
    page: EditPage,
    clip_keyframes: Path,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page.player.set_marks(1.0, 2.0)
    taken = tmp_path / "taken.mp4"
    taken.write_bytes(b"precious")
    save_to(monkeypatch, taken)
    page.start_trim()
    run_job(qtbot, page)
    assert page.saved is None and page.open_result.isHidden()
    assert taken.read_bytes() == b"precious"
    (kind, _title, message) = shown.messages[0]
    assert kind == "error" and "already exists" in message


@pytest.mark.slow
def test_export_and_cancel_an_export(
    qtbot: QtBot,
    page: EditPage,
    clip_single_audio: Path,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_clip(qtbot, page, clip_single_audio)
    page.make.choose("share")
    page.limit.combo.setCurrentIndex(page.limit.combo.findData(None))
    page.limit.custom.setText("1MB")
    final = tmp_path / "small.mp4"
    save_to(monkeypatch, final)
    page.start_export()
    run_job(qtbot, page)
    assert shown.messages == []
    assert final.is_file() and final.stat().st_size <= 1_000_000
    assert "of the 1 MB limit" in page.result.text()

    started: list[subprocess.Popen[str]] = []
    real = subprocess.Popen

    class Recording(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    second = tmp_path / "small2.mp4"
    save_to(monkeypatch, second)
    page.start_export()
    assert page.task is not None
    page.task.progress.connect(
        lambda update: page._cancel() if update[0] == "progress" else None  # type: ignore[index]
    )
    run_job(qtbot, page)
    assert page.result_name.text() == "Cancelled" and page.saved is None
    assert not second.exists()
    assert not list(tmp_path.glob("*.partial"))
    assert started and all(p.poll() is not None for p in started)


@pytest.mark.slow
def test_compile_lists_reorders_plans_and_joins(
    qtbot: QtBot,
    page: EditPage,
    clip_single_audio: Path,
    clip_keyframes: Path,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        dialogs,
        "ask_open_clips",
        lambda _parent, _start, many: [clip_single_audio, clip_single_audio],
    )
    page.add_clips()
    settle(qtbot, page)
    assert "without any quality loss" in page.join_head.text()
    page.add_clip(clip_keyframes)
    settle(qtbot, page)
    assert "Clip 3 has a different" in page.join_head.text()
    assert "Remove clip 3" in page.join_tip.text()
    page.clips.set_current(page.clips.rows[2].key)
    page._move_clip(-1)
    assert page.compile_list()[1] == clip_keyframes
    page.clips.moved.emit(1, 2)  # dragged down again
    assert page.compile_list()[2] == clip_keyframes
    assert page.clips.current_key() == page.clips.rows[2].key  # the selection moves along
    page._remove_clip()
    settle(qtbot, page)
    assert page.compile_list() == [clip_single_audio, clip_single_audio]

    final = tmp_path / "joined.mp4"
    save_to(monkeypatch, final)
    page.start_compile()
    run_job(qtbot, page)
    assert shown.messages == []
    assert final.is_file()
    assert "joined without any quality loss" in page.result.text()


def test_player_keys_set_marks(qtbot: QtBot, page: EditPage) -> None:
    player = page.player
    qtbot.keyClick(player, Qt.Key.Key_I)
    assert player.mark_in == 0.0
    player.set_marks(2.0, 1.0)  # an out before the in drops the out
    assert (player.mark_in, player.mark_out) == (2.0, None)
    player.set_marks(2.0, 3.0)
    player.set_marks(2.0, 1.5)  # moving the out before the in drops the in
    assert (player.mark_in, player.mark_out) == (None, 1.5)
    player.clear_marks()
    assert (player.mark_in, player.mark_out) == (None, None)


def test_suggested_names_never_point_at_an_existing_file(tmp_path: Path) -> None:
    source = tmp_path / "clip.mp4"
    assert suggest_output(source, "trim") == tmp_path / "clip-trim.mp4"
    (tmp_path / "clip-trim.mp4").write_bytes(b"x")
    assert suggest_output(source, "trim") == tmp_path / "clip-trim (2).mp4"


def test_codec_choice_lists_cpu_first(qtbot: QtBot, page: EditPage) -> None:
    page.format.setCurrentIndex(page.format.findData(Codec.HEVC.value))
    settle(qtbot, page)
    values = [page.export_encoder.itemData(i) for i in range(page.export_encoder.count())]
    assert values == ["cpu", "auto"]


def test_an_unreadable_clip_is_not_joined(
    qtbot: QtBot, page: EditPage, clip_single_audio: Path, tmp_path: Path, shown: Shown
) -> None:
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    page.add_clip(clip_single_audio)
    page.add_clip(broken)
    settle(qtbot, page)
    assert page.compile_list() == [clip_single_audio]
    assert len(shown.errors) == 1


def test_an_unreadable_clip_that_was_left_again_says_nothing(
    qtbot: QtBot, page: EditPage, clip_single_audio: Path, tmp_path: Path, shown: Shown
) -> None:
    """Its answer may come after the next clip is open, and must not close that one."""
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    page.open_clip(broken)
    page.open_clip(clip_single_audio)
    settle(qtbot, page)
    assert shown.errors == []
    assert page.info is not None and page.info.path == clip_single_audio
    assert page.clip_label.text() == clip_single_audio.name


def pick(box: QComboBox, value: str) -> None:
    """Choose an entry as a user does (code setting it does not send `activated`)."""
    box.setCurrentIndex(box.findData(value))
    box.activated.emit(box.currentIndex())


def test_editing_has_a_quality_and_encoder_of_its_own(
    qtbot: QtBot, session: Session, clip_keyframes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.remember("preset", "quality")  # the Compress page's
    session.remember("encoder", "hevc_qsv")
    session.remember("clip_encoder", Encoder.AMF.value)
    page = EditPage(session)
    qtbot.addWidget(page)
    assert page.cut_encode.preset == "balanced"
    # Chosen before, and not tested yet: kept, never swapped without a word.
    assert page.cut_encode.encoder_name == Encoder.AMF.value
    page.refresh()
    settle(qtbot, page)
    assert page.cut_encode.encoder_name == "auto"  # tested: it does not work here
    pick(page.join_encode.quality, "archive")
    pick(page.join_encode.encoder, "cpu")
    assert (page.cut_encode.preset, page.cut_encode.encoder_name) == ("archive", "cpu")
    assert (session.preset_name, session.choice("encoder", "")) == ("quality", "hevc_qsv")

    asked: list[edit.TrimRequest] = []
    jobs: list[str] = []

    def run_trim(request: edit.TrimRequest, _token: object, _report: object) -> None:
        asked.append(request)
        jobs.append(session.clip_job)
        raise JobError("not in this test")

    monkeypatch.setattr(edit, "run_trim", run_trim)
    save_to(monkeypatch, clip_keyframes.with_name("never.mp4"))
    open_clip(qtbot, page, clip_keyframes)
    page.player.set_marks(1.0, 2.0)
    page.precise.setChecked(True)
    page.start_trim()
    run_job(qtbot, page)
    assert (asked[0].preset, asked[0].encoder) == ("archive", "cpu")
    # The other area and the question before closing know about it while it runs, also if it fails.
    assert jobs == ["starting"] and session.clip_job == ""


def test_joining_uses_the_chosen_quality_and_encoder(
    qtbot: QtBot, page: EditPage, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[edit.CompileRequest] = []

    def run_compile(request: edit.CompileRequest, _token: object, _report: object) -> None:
        asked.append(request)
        raise JobError("not in this test")

    monkeypatch.setattr(edit, "run_compile", run_compile)
    paused: list[bool] = []
    monkeypatch.setattr(page.player.player, "pause", lambda: paused.append(True))
    page.show_view(edit.JOIN)
    assert paused  # the clip to cut is not on screen any more
    page.add_clip(clip_single_audio)
    page.add_clip(clip_single_audio)
    settle(qtbot, page)
    save_to(monkeypatch, clip_single_audio.with_name("never.mp4"))
    page.start_compile()
    run_job(qtbot, page)
    assert [(r.preset, r.encoder) for r in asked] == [("archive", "cpu")]


def test_joining_asks_for_a_quality_only_if_something_is_encoded(
    qtbot: QtBot, page: EditPage, clip_single_audio: Path, clip_keyframes: Path
) -> None:
    page.show_view(edit.JOIN)
    page.add_clip(clip_single_audio)
    page.add_clip(clip_single_audio)
    settle(qtbot, page)
    assert page.join_encode.widget.isHidden()  # they match: copied as they are
    page.join_size.combo.setCurrentIndex(1)
    assert not page.join_encode.widget.isHidden()
    page.join_size.combo.setCurrentIndex(0)
    page.add_clip(clip_keyframes)
    settle(qtbot, page)
    assert not page.join_encode.widget.isHidden()


def test_dragging_on_the_timeline_moves_the_position(
    qtbot: QtBot, page: EditPage, clip_keyframes: Path
) -> None:
    timeline = page.player.timeline
    timeline.setRange(0, 6000)
    timeline.resize(628, timeline.height())
    moved: list[int] = []
    timeline.sliderMoved.connect(moved.append)
    left = Qt.MouseButton.LeftButton
    qtbot.mousePress(timeline, left, pos=QPoint(314, 14))
    assert timeline.value() == 3000
    qtbot.mouseMove(timeline, QPoint(614, 14))
    qtbot.mouseRelease(timeline, left, pos=QPoint(614, 14))
    assert moved[-1] == 6000 and not timeline.isSliderDown()


class LayoutRequests(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        self.count += event.type() == QEvent.Type.LayoutRequest
        return False


def test_a_new_time_does_not_lay_the_page_out_again(
    qtbot: QtBot, qapp: QApplication, page: EditPage
) -> None:
    player = page.player
    page.resize(880, 720)
    page.show()
    player._duration_changed(3_600_000)  # an hour: the longest text the label gets
    settle(qtbot, page)
    spy = LayoutRequests()
    qapp.installEventFilter(spy)
    for _ in range(100):  # on a slow PC the page is still being laid out for the first time
        spy.count = 0
        qtbot.wait(20)
        if spy.count == 0:
            break
    size = player.time_label.size()
    for ms in (1, 9_999, 61_000, 3_599_999):
        player._show_position(ms)
        QApplication.processEvents()
    qapp.removeEventFilter(spy)
    assert spy.count == 0
    assert player.time_label.size() == size
    lines = player.time_label.text().split("\n")
    needed = max(player.time_label.fontMetrics().horizontalAdvance(line) for line in lines)
    assert needed <= size.width()


def test_position_updates_are_throttled_and_the_last_one_is_shown(
    qtbot: QtBot, page: EditPage, monkeypatch: pytest.MonkeyPatch
) -> None:
    player = page.player
    at = [0]
    monkeypatch.setattr(player.player, "position", lambda: at[0])
    shown_at: list[int] = []
    monkeypatch.setattr(player, "_show_position", shown_at.append)
    for ms in range(0, 100, 5):  # 20 positions at once
        at[0] = ms
        player._position_changed(ms)
    assert shown_at == [0]
    qtbot.waitUntil(lambda: shown_at == [0, 95], timeout=2000)


def test_dragging_seeks_about_ten_times_a_second_and_exactly_on_release(
    qtbot: QtBot, page: EditPage, monkeypatch: pytest.MonkeyPatch
) -> None:
    player, timeline = page.player, page.player.timeline
    seeks: list[int] = []
    monkeypatch.setattr(player.player, "setPosition", seeks.append)
    timeline.setRange(0, 6000)
    timeline.resize(628, timeline.height())
    left = Qt.MouseButton.LeftButton
    qtbot.mousePress(timeline, left, pos=QPoint(14, 14))
    for x in range(20, 320, 10):  # 30 moves at once
        qtbot.mouseMove(timeline, QPoint(x, 14))
    assert seeks == [0]  # one now, the rest wait for their turn
    qtbot.waitUntil(lambda: len(seeks) == 2, timeout=2000)
    assert seeks[1] == timeline.value()  # only the newest place
    qtbot.mouseMove(timeline, QPoint(450, 14))
    qtbot.mouseRelease(timeline, left, pos=QPoint(614, 14))
    assert seeks[-1] == 6000 and not player._seek_timer.isActive()


def test_sharing_says_how_good_it_will_look(
    qtbot: QtBot, page: EditPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page.make.choose("share")
    page.player.set_marks(1.0, 3.0)
    settle(qtbot, page)
    assert not page.quality_box.isHidden()
    assert page.quality_head.text().startswith("0:02 selected. Quality: good")
    assert "Looks good up to about" in page.quality_note.text()
    page.make.choose("same")  # no size limit, so nothing to say about it
    settle(qtbot, page)
    assert page.quality_box.isHidden()


def test_play_selection_stops_at_the_end_mark(
    qtbot: QtBot, page: EditPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    player = page.player
    qtbot.waitUntil(lambda: player.duration > 0, timeout=10_000)
    selection = player.actions_by_name["selection"]
    assert not selection.isEnabled()  # nothing marked
    player.set_marks(1.0, 1.6)
    selection.trigger()
    playing = player.player.PlaybackState.PlayingState
    qtbot.waitUntil(lambda: player.player.playbackState() != playing, timeout=20_000)
    assert abs(player.position - 1.6) < 0.01
    assert player._stop_at is None


def test_skipping_and_jumping_to_the_start(
    qtbot: QtBot, page: EditPage, monkeypatch: pytest.MonkeyPatch
) -> None:
    player = page.player
    at = [10_000]
    monkeypatch.setattr(player.player, "position", lambda: at[0])
    monkeypatch.setattr(player.player, "duration", lambda: 12_000)
    monkeypatch.setattr(player.player, "setPosition", lambda ms: at.__setitem__(0, ms))
    player._stop_at = 11_000
    qtbot.keyClick(player, Qt.Key.Key_Right, Qt.KeyboardModifier.ControlModifier)
    assert at[0] == 12_000 and player._stop_at is None  # not past the end
    qtbot.keyClick(player, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    assert at[0] == 11_000
    player.skip(-5)
    assert at[0] == 6_000
    qtbot.keyClick(player, Qt.Key.Key_Home)
    assert at[0] == 0


def test_zoom_windows_stay_inside_the_clip() -> None:
    assert zoom_window(30_000, 10_000, 60_000) == (25_000, 35_000)
    assert zoom_window(1_000, 10_000, 60_000) == (0, 10_000)
    assert zoom_window(59_000, 10_000, 60_000) == (50_000, 60_000)
    assert zoom_window(30_000, 10, 60_000) == (29_000, 31_000)  # not closer than the minimum
    assert zoom_window(500, 10, 1_000) == (0, 1_000)  # a clip shorter than that


def test_the_timeline_zooms_and_follows_the_playhead(qtbot: QtBot, page: EditPage) -> None:
    timeline = page.player.timeline
    timeline.resize(628, timeline.height())
    timeline.setRange(0, 60_000)
    timeline.setValue(30_000)
    timeline.zoom_in()
    assert timeline.view == (15_000, 45_000)
    assert timeline.x_of(30_000) == pytest.approx(314)
    assert timeline._ms_at(14) == 15_000 and timeline._ms_at(614) == 45_000
    timeline.zoom_to(10_000, 20_000)
    assert timeline.view == (9_000, 21_000)
    timeline.follow(40_000)  # played on, out of view
    assert timeline.view is not None and timeline.view[0] < 40_000 < timeline.view[1]
    for _ in range(10):
        timeline.zoom_in()
    assert timeline.view is not None
    assert timeline.view[1] - timeline.view[0] == MIN_ZOOM_MS
    timeline.set_view(None)
    assert timeline.shown == (0, 60_000)


def test_long_clips_get_a_note_and_are_not_refused(
    qtbot: QtBot, page: EditPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    player = page.player
    page.resize(880, 720)
    page.show()
    assert player.long_note.isHidden()
    player._duration_changed(21 * 60 * 1000)
    assert not player.long_note.isHidden()
    player.set_marks(60.0, 90.0)
    player.zoom_to_selection()
    assert player.timeline.view == (57_000, 93_000)
    assert player.strip.isVisible() and player.actions_by_name["show_all"].isEnabled()
    QApplication.processEvents()
    qtbot.wait(20)
    assert cut_texts(page) == []


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_nothing_is_cut(
    qtbot: QtBot, qapp: QApplication, page: EditPage, clip_keyframes: Path,
    clip_single_audio: Path, dark: bool,
) -> None:  # fmt: skip
    theme.apply(qapp, dark=dark)
    page.resize(880, 720)  # what the smallest window leaves for a page
    page.show()
    open_clip(qtbot, page, clip_keyframes)
    page.player.set_marks(1.5, 4.0)
    page.player.zoom_to_selection()  # the strip and "Show all" instead of the hint
    assert cut_texts(page) == []
    page.player.timeline.set_view(None)
    for view in ("same", "share"):
        page.make.choose(view)
        page.precise.setChecked(True)  # with the quality and the encoder
        page.saved = clip_keyframes
        page._show_result("Saved cut.mp4", "12.3 MB, from 0:01.000 to 0:04.000.")
        settle(qtbot, page)
        assert cut_texts(page) == []
    page._toggle_more()
    qtbot.wait(50)
    assert cut_texts(page) == []
    page.show_view(edit.JOIN)
    for clip in (clip_keyframes, clip_single_audio, clip_keyframes):
        page.add_clip(clip)
    page.join_size.combo.setCurrentIndex(1)
    settle(qtbot, page)
    assert cut_texts(page) == []
