"""Clip tools page: open, marks, plans shown before starting, trim/export/compile, cancel."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from pytestqt.qtbot import QtBot

from clipdump.core.export import Codec
from clipdump.core.hwdetect import HardwareReport
from clipdump.core.presets import Encoder
from clipdump.gui import dialogs
from clipdump.gui.pages import clip_tools
from clipdump.gui.pages.clip_tools import ClipToolsPage, suggest_output
from clipdump.gui.session import Session

from .conftest import Shown

CPU_ONLY = HardwareReport(listed=frozenset({Encoder.CPU}), working=frozenset({Encoder.CPU}))


@pytest.fixture(autouse=True)
def cpu_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clip_tools, "detect_encoders", lambda: CPU_ONLY)
    monkeypatch.setattr(clip_tools, "detect_export_encoders", lambda _codec: CPU_ONLY)


@pytest.fixture
def page(qtbot: QtBot, session: Session) -> ClipToolsPage:
    session.remember("preset", "archive")
    session.remember("encoder", "cpu")
    widget = ClipToolsPage(session)
    qtbot.addWidget(widget)
    widget.refresh()
    return widget


def settle(qtbot: QtBot, page: ClipToolsPage) -> None:
    """Wait for lookups (probe, keyframe, encoder test) and the plan timer."""

    def quiet() -> bool:
        timer_idle = not page._plan_timer.isActive()
        return timer_idle and not any(t.isRunning() for t in page._lookups)

    qtbot.waitUntil(quiet, timeout=30_000)
    qtbot.wait(50)  # let the queued result slots run
    qtbot.waitUntil(quiet, timeout=30_000)


def open_clip(qtbot: QtBot, page: ClipToolsPage, clip: Path) -> None:
    page.open_clip(clip)
    settle(qtbot, page)
    assert page.info is not None


def save_to(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setattr(dialogs, "ask_save_path", lambda _parent, _caption, _suggestion: path)


def run_job(qtbot: QtBot, page: ClipToolsPage) -> None:
    qtbot.waitUntil(lambda: not page.busy, timeout=120_000)


def test_opening_a_clip_shows_its_details(
    qtbot: QtBot, page: ClipToolsPage, clip_keyframes: Path, shown: Shown
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    assert "h264 640x360 at 30 fps" in page.clip_label.text()
    assert "2 audio track(s)" in page.clip_label.text()
    assert "Plan:" in page.export_plan.text()  # the whole clip, before any mark
    assert shown.messages == []


def test_the_lossless_range_is_shown_before_trimming(
    qtbot: QtBot, page: ClipToolsPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page.player.set_marks(1.5, 4.0)
    settle(qtbot, page)
    assert page.in_edit.text() == "0:01.500"
    assert "0:01.000 - 0:04.000" in page.trim_plan.text()
    assert "moves back 0.500 s" in page.trim_plan.text()
    page.precise.setChecked(True)
    settle(qtbot, page)
    assert "exactly 0:01.500 - 0:04.000" in page.trim_plan.text()


def test_typed_times_become_marks_and_bad_ones_are_explained(
    qtbot: QtBot, page: ClipToolsPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page.in_edit.setText("2")
    page.out_edit.setText("0:05")
    page._times_typed()
    assert page.marks() == (2.0, 5.0)
    page.out_edit.setText("1:75")
    page._times_typed()
    assert "invalid time" in page.range_label.text()
    page.player.set_marks(2.0, 9.0)  # past the end
    settle(qtbot, page)
    assert "past the end" in page.range_label.text()


def test_export_plan_explains_a_cap_that_cannot_fit(
    qtbot: QtBot, page: ClipToolsPage, clip_keyframes: Path
) -> None:
    open_clip(qtbot, page, clip_keyframes)
    page.size_combo.setCurrentIndex(page.size_combo.findData(None))  # Custom
    page.size_custom.setText("20KB")
    settle(qtbot, page)
    assert "does not fit" in page.export_plan.text()
    page.size_custom.setText("ten")
    settle(qtbot, page)
    assert "size" in page.export_plan.text().lower()


def test_trim_writes_a_new_file_and_reports_the_range_used(
    qtbot: QtBot,
    page: ClipToolsPage,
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
    assert "Range used: 0:01.000 - 0:04.000" in page.result.text()


def test_an_existing_output_is_refused_and_left_alone(
    qtbot: QtBot,
    page: ClipToolsPage,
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
    assert taken.read_bytes() == b"precious"
    (kind, _title, message) = shown.messages[0]
    assert kind == "error" and "already exists" in message


def test_export_and_cancel_an_export(
    qtbot: QtBot,
    page: ClipToolsPage,
    clip_single_audio: Path,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_clip(qtbot, page, clip_single_audio)
    page.size_combo.setCurrentIndex(page.size_combo.findData(None))
    page.size_custom.setText("1MB")
    final = tmp_path / "small.mp4"
    save_to(monkeypatch, final)
    page.start_export()
    run_job(qtbot, page)
    assert shown.messages == []
    assert final.is_file() and final.stat().st_size <= 1_000_000
    assert "of the 1,000,000-byte cap" in page.result.text()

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
    assert "Cancelled" in page.result.text()
    assert not second.exists()
    assert not list(tmp_path.glob("*.partial"))
    assert started and all(p.poll() is not None for p in started)


def test_compile_lists_reorders_plans_and_joins(
    qtbot: QtBot,
    page: ClipToolsPage,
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
    assert "joined losslessly" in page.compile_plan.text()
    page.add_clip(clip_keyframes)
    settle(qtbot, page)
    assert "re-encoded" in page.compile_plan.text()
    page.clips.setCurrentRow(2)
    page._move_clip(-1)
    assert page.compile_list()[1] == clip_keyframes
    page.clips.setCurrentRow(1)
    page.clips.item(1).setSelected(True)  # type: ignore[union-attr]
    page._remove_clip()
    settle(qtbot, page)
    assert page.compile_list() == [clip_single_audio, clip_single_audio]

    final = tmp_path / "joined.mp4"
    save_to(monkeypatch, final)
    page.start_compile()
    run_job(qtbot, page)
    assert shown.messages == []
    assert final.is_file()
    assert "joined losslessly" in page.result.text()


def test_player_keys_set_marks(qtbot: QtBot, page: ClipToolsPage) -> None:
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


def test_codec_choice_lists_cpu_first(qtbot: QtBot, page: ClipToolsPage) -> None:
    page.codec.setCurrentIndex(page.codec.findData(Codec.HEVC.value))
    settle(qtbot, page)
    values = [page.export_encoder.itemData(i) for i in range(page.export_encoder.count())]
    assert values == ["cpu", "auto"]
