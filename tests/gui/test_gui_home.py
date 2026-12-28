"""Opening and closing the app: Home, the setting, the clip of last time, dropped files, one
window, and the question before closing while something runs."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QCloseEvent, QDragEnterEvent, QDropEvent
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QWidget
from pytestqt.qtbot import QtBot

from clipdump.core.hwdetect import HardwareReport
from clipdump.core.migrate import MoveReport
from clipdump.core.overview import FileState, LibraryOverview, summarize
from clipdump.core.presets import Encoder
from clipdump.core.sources import Kind, Layout, save_layout
from clipdump.gui import clip_actions, dialogs, folder_dialogs, theme
from clipdump.gui.app import read_arguments
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages import edit, folder_base, quarantine
from clipdump.gui.pages.edit import CUT, JOIN, usable_marks
from clipdump.gui.pages.settings import SettingsPage
from clipdump.gui.session import LastClip, Session
from clipdump.gui.sidebar import Area
from clipdump.gui.single import OneWindow
from clipdump.gui.steps import Step, next_line

from .conftest import Shown
from .support import cut_texts, press, settle, settle_steps, texts
from .test_gui_steps import STATES, inject

CPU_ONLY = HardwareReport(listed=frozenset({Encoder.CPU}), working=frozenset({Encoder.CPU}))


@pytest.fixture(autouse=True)
def cpu_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edit, "detect_encoders", lambda: CPU_ONLY)
    monkeypatch.setattr(edit, "detect_export_encoders", lambda _codec: CPU_ONLY)


@pytest.fixture
def window(qtbot: QtBot, session: Session) -> Iterator[MainWindow]:
    made = MainWindow(session)
    qtbot.addWidget(made)
    made.show()
    yield made
    session.running.clear()
    session.clip_job = ""
    made.close()


# --- Home ---------------------------------------------------------------------------------------


def test_the_app_opens_on_home_which_offers_both_areas(window: MainWindow) -> None:
    assert window.current_page is window.home and not window.sidebar.isVisible()
    shown = texts(window.home)
    assert "Clip editing" in shown and "Storage optimization" in shown
    assert not window.home.last_box.isVisible()  # no clip was edited yet
    press(window.home, "Join clips")
    assert window.current_page is window.edit and window.edit.view == JOIN
    assert window.sidebar.isVisible() and window.sidebar.area is Area.CLIPS
    window.sidebar.home.click()
    assert window.current_page is window.home and not window.sidebar.isVisible()
    press(window.home, "Open Storage optimization")
    assert window.current_page is window.start and window.sidebar.area is Area.STORAGE
    window.open_home()
    press(window.home, "Settings")
    assert window.current_page is window.settings and window.sidebar.isVisible()


def test_home_comes_back_to_the_page_an_area_was_left_on(window: MainWindow) -> None:
    window.show_page(type(window.savings))
    window.open_home()
    press(window.home, "Open Storage optimization")
    assert window.current_page is window.savings


@pytest.mark.parametrize(
    ("setting", "page"), [("storage", "start"), ("clips", "edit"), ("nonsense", "home")]
)
def test_the_setting_says_what_the_app_opens_on(
    qtbot: QtBot, session: Session, setting: str, page: str
) -> None:
    session.set_opens_with(setting)
    window = MainWindow(session)
    qtbot.addWidget(window)
    assert window.current_page is getattr(window, page)
    window.sidebar.home.click()  # leads to Home whatever the setting
    assert window.current_page is window.home
    window.close()


def test_the_setting_is_chosen_on_the_settings_page(window: MainWindow) -> None:
    window.show_page(SettingsPage)
    press(window.settings, "Clip editing")
    assert window.session.opens_with == "clips"
    press(window.settings, "Ask me")
    assert window.session.opens_with == "ask"


def test_opening_a_clip_from_home_that_is_cancelled_stays_there(
    window: MainWindow, shown: Shown
) -> None:
    press(window.home, "Open a clip...")
    assert shown.called("ask_open_clips") and window.current_page is window.home


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_home_fits_in_every_state(
    qtbot: QtBot, qapp: QApplication, window: MainWindow, tmp_path: Path, dark: bool
) -> None:
    theme.apply(qapp, dark=dark)
    session, home = window.session, window.home
    window.resize(window.minimumSize())
    long = "Tom Clancy's Rainbow Six Siege_replay_2026.11.30-23.59.59 " * 3 + ".mp4"
    session.set_last_clip(LastClip(tmp_path / long, 3599.999, 3600.5))
    home.refresh()
    assert home.last_box.isVisible()
    for name, journey in STATES.items():
        inject(session, journey)
        assert home.library_line.text() == next_line(journey)
        assert cut_texts(window) == [], name
    settle(qtbot, home)
    assert not home.continue_button.isEnabled()  # that clip is not there
    assert "not there now" in home.clip_marks.text() and cut_texts(window) == []
    session.set_running(Step.REVIEW, "Scanning 12,345 of 12,345")
    session.set_running(Step.COMPRESS, "12,345 of 12,345 done")
    session.set_clip_job("pass 2/2 (retry 1 at a lower bitrate), 100%")
    QApplication.processEvents()
    assert "12,345 of 12,345 done" in home.library_line.text()
    assert "retry 1" in home.clip_work.text() and cut_texts(window) == []


# --- The clip of last time ------------------------------------------------------------------------


def test_the_last_clip_comes_back_with_its_marks(
    qtbot: QtBot, session: Session, clip_keyframes: Path
) -> None:
    first = MainWindow(session)
    qtbot.addWidget(first)
    first.show()
    first.edit_clip(clip_keyframes)
    settle(qtbot, first.edit)
    first.edit.player.set_marks(0.5, 1.5)
    first.close()  # at once: closing must not lose what was just marked
    assert session.last_clip == LastClip(clip_keyframes, 0.5, 1.5)

    again = MainWindow(session)
    qtbot.addWidget(again)
    again.show()
    assert again.home.clip_name.text() == clip_keyframes.name
    settle(qtbot, again.home)
    press(again.home, "Continue")
    settle(qtbot, again.edit)
    assert again.current_page is again.edit and again.edit.view == CUT
    assert again.edit.marks() == (0.5, 1.5)
    qtbot.waitUntil(lambda: again.edit.player.position == pytest.approx(0.5, abs=0.1))
    # Still open: going on with it reads nothing again, and keeps newer marks.
    again.edit.player.set_marks(0.7, 1.5)
    again.open_home()
    press(again.home, "Continue")
    assert again.edit.marks() == (0.7, 1.5) and again.edit.info is not None
    # Another clip starts without marks.
    again.edit.info = None
    again.edit.open_clip(clip_keyframes)
    settle(qtbot, again.edit)
    assert again.edit.marks() == (None, None)
    again.close()


def test_a_late_answer_about_another_clip_changes_nothing(
    window: MainWindow, tmp_path: Path
) -> None:
    window.session.set_last_clip(LastClip(tmp_path / "new.mp4"))
    window.home._show_clips()
    window.home._looked((tmp_path / "old.mp4", False))  # the clip before it is gone
    assert window.home.continue_button.isEnabled()
    window.home._looked((tmp_path / "new.mp4", False))
    assert not window.home.continue_button.isEnabled()


def test_marks_that_do_not_fit_the_clip_any_more_are_dropped() -> None:
    assert usable_marks((1.0, 2.0), 3.0) == (1.0, 2.0)
    assert usable_marks((1.0, None), 3.0) == (1.0, None)
    assert usable_marks((None, 3.0004), 3.0) == (None, 3.0004)  # the player rounds
    assert usable_marks((1.0, 9.0), 3.0) == (None, None)
    assert usable_marks((4.0, None), 3.0) == (None, None)


def test_a_broken_setting_for_the_last_clip_is_no_last_clip(session: Session) -> None:
    for stored in ("", "x", "[1]", '["a.mp4", "x", 2]', "5"):
        session.settings.setValue("clip/last", stored)
        assert session.last_clip is None, stored


def test_only_the_clip_asked_for_last_is_opened(
    qtbot: QtBot, window: MainWindow, clip_keyframes: Path, clip_single_audio: Path
) -> None:
    window.edit_clip(clip_keyframes)
    window.edit_clip(clip_single_audio)
    settle(qtbot, window.edit)
    assert window.edit.info is not None and window.edit.info.path == clip_single_audio


# --- Dropped files --------------------------------------------------------------------------------


def drop(
    target: QWidget, *files: Path, actions: Qt.DropAction | None = None
) -> Qt.DropAction | None:
    """Drag files from Explorer onto `target` and let go. What Explorer is told was done with them;
    None: they were refused."""
    assert target.window().acceptDrops()  # without it, Qt never sends these events
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(f)) for f in files])
    offered = actions or Qt.DropAction.MoveAction | Qt.DropAction.CopyAction
    left, none = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    enter = QDragEnterEvent(QPointF(5, 5), offered, data, left, none)
    enter.setDropAction(Qt.DropAction.MoveAction)  # what Explorer proposes on the same drive
    QApplication.sendEvent(target, enter)
    if not enter.isAccepted():
        return None
    assert enter.dropAction() == Qt.DropAction.CopyAction
    event = QDropEvent(QPointF(5, 5), offered, data, left, none)
    event.setDropAction(Qt.DropAction.MoveAction)
    QApplication.sendEvent(target.window(), event)
    return event.dropAction()  # not the event: its files are gone when this returns


def test_a_dropped_clip_opens_and_is_never_moved(
    qtbot: QtBot, window: MainWindow, clip_keyframes: Path
) -> None:
    # Explorer may delete the original when told "moved".
    assert drop(window, clip_keyframes) == Qt.DropAction.CopyAction
    assert window.current_page is window.edit and window.edit.view == CUT
    settle(qtbot, window.edit)
    assert window.edit.info is not None and window.edit.info.path == clip_keyframes
    move_only = drop(window, clip_keyframes, actions=Qt.DropAction.MoveAction)
    assert move_only is None


def test_a_clip_can_be_dropped_on_every_part_of_the_page(
    qtbot: QtBot, window: MainWindow, clip_keyframes: Path
) -> None:
    window.open_editor(CUT)
    page = window.edit
    viewport = page.player.video.viewport()
    for target in (viewport, page.in_edit, page.player.timeline, window.sidebar):
        page._opening = None
        assert drop(target, clip_keyframes) is not None, target
        assert page._opening == clip_keyframes, target
    settle(qtbot, page)


def test_several_clips_are_joined_and_join_takes_single_ones(
    qtbot: QtBot, window: MainWindow, clip_keyframes: Path, clip_single_audio: Path
) -> None:
    drop(window, clip_keyframes, clip_single_audio)
    assert window.current_page is window.edit and window.edit.view == JOIN
    assert window.edit.compile_list() == [clip_keyframes, clip_single_audio]
    assert drop(window.edit.clips.viewport(), clip_keyframes) is not None
    assert window.edit.compile_list() == [clip_keyframes, clip_single_audio, clip_keyframes]
    settle(qtbot, window.edit)


def test_other_files_and_folders_are_refused(window: MainWindow, tmp_path: Path) -> None:
    notes = tmp_path / "notes.txt"
    notes.write_text("x")
    assert drop(window, notes) is None and drop(window, tmp_path) is None
    assert window.current_page is window.home


def test_nothing_changes_under_an_open_question(
    qtbot: QtBot, window: MainWindow, clip_keyframes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    question: list[QWidget | None] = [window]
    monkeypatch.setattr(QApplication, "activeModalWidget", lambda: question[0])
    assert drop(window, clip_keyframes) is None
    window.open_clips([clip_keyframes])  # a second start: kept until the question is answered
    assert window.current_page is window.home
    question[0] = None
    qtbot.waitUntil(lambda: window.current_page is window.edit)
    settle(qtbot, window.edit)


def test_clips_given_at_the_start(tmp_path: Path) -> None:
    """What Windows does with files dropped on the shortcut: their paths follow its arguments."""
    clip, gone = tmp_path / "a clip.mp4", tmp_path / "gone.MKV"
    clip.write_bytes(b"x")
    given = ["app", "--profile", "test", str(clip), "-style", "fusion", str(gone), str(tmp_path)]
    profile, clips, rest = read_arguments(given)
    assert (profile, clips) == ("test", [clip, gone])
    assert rest == ["app", "-style", "fusion", str(tmp_path)]


# --- One window -----------------------------------------------------------------------------------

SECOND_START = """
import sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication
from clipdump.gui.single import OneWindow
app = QCoreApplication([])
print(OneWindow(Path(sys.argv[1])).is_first([Path(a) for a in sys.argv[2:]], patience=30))
"""


def test_a_second_start_hands_its_clips_to_the_first(qtbot: QtBot, tmp_path: Path) -> None:
    lock = tmp_path / "window-main.lock"
    first = OneWindow(lock)
    assert first.is_first()
    asked: list[object] = []
    first.asked.connect(asked.append)
    clip = tmp_path / "Pok\u00e9mon \u30af\u30ea\u30c3\u30d7.mp4"
    second = subprocess.Popen(
        [sys.executable, "-c", SECOND_START, str(lock), str(clip)], stdout=subprocess.PIPE
    )
    try:
        qtbot.waitUntil(lambda: bool(asked), timeout=30_000)
        out, _ = second.communicate(timeout=30)
    finally:
        second.kill()
    assert out.strip() == b"False" and asked == [(clip,)]
    # Another profile opens beside it, and its later starts do not end up in this window. The lock
    # is what counts: `is_first` also says yes when it gave up waiting.
    other = OneWindow(tmp_path / "window-test.lock")
    assert other.is_first(patience=0) and other._lock.isLocked()
    assert other._name != first._name
    other.release()
    # Once it is closed, the next start is the first again.
    first.release()
    again = OneWindow(lock)
    assert again.is_first(patience=0) and again._lock.isLocked()
    # Other Windows users cannot hand it anything.
    assert again._server is not None
    assert again._server.socketOptions() == QLocalServer.SocketOption.UserAccessOption
    again.release()


def test_a_first_window_that_never_answers_does_not_lock_the_user_out(tmp_path: Path) -> None:
    first = OneWindow(tmp_path / "x.lock")
    assert first.is_first()
    assert OneWindow(tmp_path / "x.lock").is_first(patience=0.2)  # nobody runs its event loop
    first.release()


def test_what_another_program_sends_is_ignored(qtbot: QtBot, tmp_path: Path) -> None:
    first = OneWindow(tmp_path / "x.lock")
    assert first.is_first()
    asked: list[object] = []
    first.asked.connect(asked.append)
    socket = QLocalSocket()
    socket.connectToServer(first._name)
    assert socket.waitForConnected(1000)
    for line in (b"\xff\xfe\n", b"5\n", b"{\n"):
        socket.write(line)
        socket.flush()
        qtbot.wait(50)
    assert asked == []
    socket.close()
    first.release()


def test_starting_again_shows_the_minimized_window(
    qtbot: QtBot, window: MainWindow, clip_keyframes: Path
) -> None:
    window.showMinimized()
    window.started_again(())
    assert not window.isMinimized() and window.current_page is window.home
    window.started_again((clip_keyframes,))
    assert window.current_page is window.edit
    settle(qtbot, window.edit)


# --- Closing --------------------------------------------------------------------------------------


def test_closing_while_something_runs_asks_first(
    window: MainWindow, shown: Shown, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = window.session
    session.set_running(Step.COMPRESS, "212 of 1,386 done")
    session.set_clip_job("encoding, 45%")
    assert not window.close() and window.isVisible()  # the stub answers "keep running"
    asked = shown.called("ask_close")
    assert asked == [(["Compress: 212 of 1,386 done", "Clip editing: encoding, 45%"],)]
    monkeypatch.setattr(dialogs, "ask_close", lambda _w, _r, **_k: True)
    event = QCloseEvent()
    window.closeEvent(event)
    assert event.isAccepted()


def test_moving_copies_and_restoring_say_that_they_run(
    qtbot: QtBot, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The question before closing only knows what is announced."""
    captures, out = tmp_path / "Captures", tmp_path / "out"
    captures.mkdir()
    save_layout(Layout(out).with_source(captures, Kind.COLLECTION))
    session.set_out_dir(out)
    window = MainWindow(session)
    qtbot.addWidget(window)
    seen: list[dict[Step, str]] = []

    def restore(*_args: object) -> list[object]:
        seen.append(dict(session.running))
        return []

    def finish(_out: Path) -> MoveReport:
        seen.append(dict(session.running))
        return MoveReport(0, ())

    monkeypatch.setattr(quarantine, "run_restore", restore)
    window.free.restore_all()
    settle(qtbot, window.free)
    monkeypatch.setattr(folder_base, "resume", finish)
    answer = folder_dialogs.Interrupted.FINISH
    monkeypatch.setattr(folder_dialogs, "ask_interrupted", lambda _w, _o: answer)
    session.layout = replace(session.layout, interrupted=True)
    window.folders.offer_update()
    settle(qtbot, window.folders)
    assert seen == [{Step.FREE: "Restoring..."}, {Step.ADD: "Moving copies..."}]
    assert session.running == {}
    window.close()


def test_closing_without_work_asks_nothing(window: MainWindow, shown: Shown) -> None:
    assert window.close() and shown.called("ask_close") == []


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_the_question_before_closing(qtbot: QtBot, qapp: QApplication, dark: bool) -> None:
    theme.apply(qapp, dark=dark)
    lines = ["Review library: Scanning 12,345 of 12,345", "Compress: 12,345 of 12,345 done"]
    dialog = dialogs.CloseDialog(lines)
    qtbot.addWidget(dialog)
    dialog.show()
    assert cut_texts(dialog) == []
    qtbot.keyClick(dialog, Qt.Key.Key_Return)  # Enter keeps it running
    assert not dialog.isVisible() and dialog.result() == 0


def test_the_window_comes_back_where_it_was(qtbot: QtBot, session: Session) -> None:
    first = MainWindow(session)
    qtbot.addWidget(first)
    assert (first.width(), first.height()) == (1280, 800)
    first.show()
    first.resize(1080, 760)  # no wider: Qt keeps it on the screen, which is 800 px wide here
    first.close()
    again = MainWindow(session)
    qtbot.addWidget(again)
    again.show()
    assert (again.width(), again.height()) == (1080, 760)
    again.close()


# --- Between the areas ----------------------------------------------------------------------------


def test_an_unfinished_undo_waits_for_storage_optimization(
    qtbot: QtBot,
    session: Session,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captures, out = tmp_path / "Captures", tmp_path / "out"
    captures.mkdir()
    save_layout(Layout(out).with_source(captures, Kind.COLLECTION))
    session.set_out_dir(out)
    monkeypatch.setattr(clip_actions, "is_unfinished", lambda _out: True)
    session.set_opens_with("storage")
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    window.open_editor(CUT)  # a clip was given at the start: the question has to wait
    qtbot.wait(50)
    window.open_area(Area.STORAGE)
    window.open_home()  # left again before it could be asked
    qtbot.wait(50)
    assert shown.called("ask_unfinished") == []
    question: list[QWidget | None] = [window]
    monkeypatch.setattr(QApplication, "activeModalWidget", lambda: question[0])
    window.open_area(Area.STORAGE)
    qtbot.wait(50)
    assert shown.called("ask_unfinished") == []  # not on top of another question
    question[0] = None
    qtbot.waitUntil(lambda: len(shown.called("ask_unfinished")) == 1)
    window.open_home()
    window.open_area(Area.STORAGE)
    qtbot.wait(50)
    assert len(shown.called("ask_unfinished")) == 1  # once
    settle_steps(qtbot, session)
    window.close()


def test_edit_this_clip_leads_to_the_editor_and_back(
    qtbot: QtBot,
    session: Session,
    tmp_path: Path,
    make_overview: Callable[[Session], LibraryOverview],
) -> None:
    captures, out = tmp_path / "Captures", tmp_path / "out"
    captures.mkdir()
    save_layout(Layout(out).with_source(captures, Kind.COLLECTION))
    session.set_out_dir(out)
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    overview, page = make_overview(session), window.overview
    window.show_page(type(page))
    page.games.set_checked([page.games.rows[0].key])
    assert page.ticked.isVisible() and not page.edit_button.isVisible()  # a game is no clip
    page.open_game(overview.games[0].folder)
    files = {f.video.path: f.state for f in overview.files_of(overview.games[0])}
    good = [path for path, state in files.items() if state is not FileState.UNREADABLE]
    bad = [path for path, state in files.items() if state is FileState.UNREADABLE]
    page.clips.set_checked(good[:2])
    assert page.ticked.isVisible() and not page.edit_button.isVisible()
    page.clips.set_checked(bad[:1])
    assert not page.edit_button.isVisible()
    page.clips.set_checked(good[:1])
    assert page.edit_button.isVisible()
    # A game with a single clip is still a game.
    page.go_back()
    only = tuple(f for f in overview.files if f.video.path == good[0])
    session.set_overview(replace(overview, files=only, games=tuple(summarize(only))))
    page.games.set_checked([page.games.rows[0].key])
    assert page.ticked.isVisible() and not page.edit_button.isVisible()
    session.set_overview(overview)
    page.open_game(overview.games[0].folder)
    page.clips.set_checked(good[:1])
    opened: list[Path] = []
    window.edit.open_clip = lambda path, marks=(None, None): opened.append(path)  # type: ignore[method-assign]
    page.edit_button.click()
    assert opened == good[:1] and window.current_page is window.edit and window.edit.view == CUT
    window.sidebar.switch.click()
    assert window.current_page is page and page.game == overview.games[0].folder
    window.close()
