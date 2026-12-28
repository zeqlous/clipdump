"""Folders page: first start, adding folders, same names, and moving compressed copies.

The folder picker and the dialogs' `exec` are replaced; everything behind them is real.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QWidget
from pytestqt.qtbot import QtBot

from clipdump.core import migrate
from clipdump.core.exclude import set_excluded
from clipdump.core.outputs import tag_args
from clipdump.core.setup import no_output_yet
from clipdump.core.sources import (
    Kind,
    Layout,
    Source,
    detect_kind,
    load_layout,
    marker_path,
    save_layout,
    sources_path,
)
from clipdump.gui import dialogs, folder_dialogs, theme
from clipdump.gui.folder_dialogs import (
    AddFolderDialog,
    Dialog,
    InterruptedDialog,
    KindDialog,
    MovesDialog,
    NameDialog,
)
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages import folder_base
from clipdump.gui.pages import folders as folders_module
from clipdump.gui.pages.add import AddClipsPage
from clipdump.gui.pages.folders import FoldersPage
from clipdump.gui.pages.overview import OverviewPage
from clipdump.gui.session import Session
from clipdump.gui.steps import Step

from .conftest import REAL_FOLDER_DIALOGS, Shown
from .support import cut_texts, make_names, press, settle, settle_steps, texts, watch_running

Answer = Callable[[QDialog], bool]


@pytest.fixture
def pick(monkeypatch: pytest.MonkeyPatch) -> Callable[[Path | None], None]:
    """`pick(folder)`: what the Windows folder picker returns next."""

    def choose(folder: Path | None) -> None:
        monkeypatch.setattr(dialogs, "ask_folder", lambda *_a, **_k: folder)
        # "Change..." on the Folders page asks first what to switch to.
        browse = folder_dialogs.BROWSE
        monkeypatch.setattr(folder_dialogs, "ask_library", lambda *_a, **_k: browse)

    return choose


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch, qtbot: QtBot) -> list[Answer]:
    """What the user does in the next dialogs, in order: each function gets the dialog and
    returns whether it is accepted. An unexpected dialog fails the test."""
    queue: list[Answer] = []

    def run(dialog: Dialog) -> int:
        assert queue, f"unexpected dialog: {dialog.title_label.text()}"
        dialog.show()
        QApplication.processEvents()
        assert cut_texts(dialog) == []
        accepted = queue.pop(0)(dialog)
        dialog.hide()
        codes = QDialog.DialogCode
        return codes.Accepted if accepted else codes.Rejected

    monkeypatch.setattr(Dialog, "exec", run)
    # These tests answer the real dialogs (the default stubs would cancel them).
    for name, real in REAL_FOLDER_DIALOGS.items():
        monkeypatch.setattr(folder_dialogs, name, real)
    return queue


def open_add_page(qtbot: QtBot, session: Session) -> AddClipsPage:
    page = AddClipsPage(session)
    qtbot.addWidget(page)
    page.resize(848, 720)
    page.show()
    settle(qtbot, page)
    return page


def open_page(qtbot: QtBot, session: Session) -> FoldersPage:
    page = FoldersPage(session)
    qtbot.addWidget(page)
    page.resize(880, 720)
    page.show()
    settle(qtbot, page)
    return page


def accept(_dialog: QDialog) -> bool:
    return True


def refuse(_dialog: QDialog) -> bool:
    return False


# --- First start ------------------------------------------------------------------------------


def test_first_start(
    qtbot: QtBot,
    session: Session,
    tmp_path: Path,
    pick: Callable[[Path | None], None],
    answers: list[Answer],
    shown: Shown,
    videos: Path,
) -> None:
    captures = make_names(tmp_path / "Captures", "Anno/a.mp4", "Anno/b.mp4", "Halo/c.mp4")
    out = (tmp_path / "out").resolve()
    page = open_add_page(qtbot, session)
    assert "Two choices and you are ready" in texts(page)
    assert not page.scan_button.isEnabled()

    def check(dialog: QDialog) -> bool:
        assert isinstance(dialog, AddFolderDialog)
        assert dialog.kinds.kind is Kind.COLLECTION
        assert [dialog.table.shown(str(captures / g)) for g in ("Anno", "Halo")] == [
            ["Anno", "2", "Anno\\"],
            ["Halo", "1", "Halo\\"],
        ]
        assert dialog.add_button.text() == "Add 2 games"
        return True

    pick(captures)
    answers.append(check)
    press(page, "Add a folder...")
    settle(qtbot, page)
    assert "2 games, 3 clips" in texts(page)

    settle(qtbot, page)
    assert str(videos / "clipdump") in texts(page)  # suggested as soon as there is a folder
    assert "new folder on the same drive" in texts(page) and "The copies need up to" in texts(page)
    assert page.scan_button.isEnabled() and not (videos / "clipdump").exists()

    pick(out)
    press(page, "Change...")
    settle(qtbot, page)
    assert "Chosen by you" in texts(page) and page.scan_button.isEnabled()
    assert not out.exists() and not session.ready  # nothing is saved before the last step
    with qtbot.waitSignal(page.setup_done):
        press(page, "Scan my clips")
    assert session.ready and session.out_dir == out
    assert load_layout(out).sources == (Source(captures, Kind.COLLECTION),)
    assert shown.messages == []


def test_a_new_setup_from_the_start_screen_ends_with_a_scan(
    qtbot: QtBot, session: Session, tmp_path: Path
) -> None:
    window = MainWindow(session)
    qtbot.addWidget(window)
    assert window.current_page is window.home
    press(window.home, "Open Storage optimization")
    assert window.current_page is window.start
    settle_steps(qtbot, session)
    press(window.start, "Add clips")
    assert window.current_page is window.add
    setup = window.add.setup
    assert setup is not None
    setup.layout = no_output_yet().with_source(make_names(tmp_path / "Anno", "a.mp4"), Kind.GAME)
    window.add._use_output(tmp_path / "out")
    window.add.finish_setup()
    assert window.current_page is window.overview and window.nav[2].isChecked()
    settle(qtbot, window.overview)  # "Scan my clips" asked for it
    assert session.overview is not None and len(session.recent()) == 1
    window.close()

    again = MainWindow(session)
    qtbot.addWidget(again)
    assert again.current_page is again.home and not again.overview.busy
    again.close()


def test_choosing_a_used_output_folder_brings_its_list(
    qtbot: QtBot, session: Session, tmp_path: Path, pick: Callable[[Path | None], None]
) -> None:
    captures = make_names(tmp_path / "Captures", "Anno/a.mp4")
    out = (tmp_path / "out").resolve()
    save_layout(load_layout(out).with_source(captures, Kind.COLLECTION))
    page = open_add_page(qtbot, session)
    pick(out)
    press(page, "Choose...")
    settle(qtbot, page)
    assert str(captures) in texts(page) and page.scan_button.isEnabled()


# --- Adding folders -----------------------------------------------------------------------------


@pytest.fixture
def ready(session: Session, tmp_path: Path) -> Session:
    """Set up with one game folder, `Captures/Anno`."""
    captures = make_names(tmp_path / "Captures", "Anno/a.mp4", "Halo/b.mp4", "Doom/c.mp4")
    out = (tmp_path / "out").resolve()
    save_layout(load_layout(out).with_source(captures / "Anno", Kind.GAME))
    session.set_out_dir(out)
    return session


def test_an_edit_does_not_undo_what_the_cli_changed_meanwhile(
    qtbot: QtBot, ready: Session, tmp_path: Path, shown: Shown
) -> None:
    captures, out = (tmp_path / "Captures").resolve(), ready.layout.out_dir
    page = open_page(qtbot, ready)
    set_excluded(out, [], ["Anno"], excluded=True)
    page._save(page.layout_shown.with_source(captures / "Halo", Kind.GAME))
    settle(qtbot, page)
    assert shown.errors == [] and load_layout(out).excluded_games == (captures / "Anno",)

    save_layout(load_layout(out).with_source(captures / "Doom", Kind.GAME))
    page._save(page.layout_shown.without_source(captures / "Halo"))
    settle(qtbot, page)
    assert "try again" in str(shown.errors[0]) and len(load_layout(out).sources) == 3
    page._save(page.layout_shown.without_source(captures / "Halo"))  # it read the list again
    settle(qtbot, page)
    listed = [s.path.name for s in load_layout(out).sources]
    assert len(shown.errors) == 1 and listed == ["Anno", "Doom"]


def test_adding_the_folder_above_a_game_is_no_error_and_moves_nothing(
    qtbot: QtBot, ready: Session, tmp_path: Path, answers: list[Answer], shown: Shown
) -> None:
    """The bug that started v0.5: Anno 1800 first, then Captures."""
    captures = (tmp_path / "Captures").resolve()
    page = open_page(qtbot, ready)

    def check(dialog: QDialog) -> bool:
        assert isinstance(dialog, AddFolderDialog)
        assert dialog.add_button.text() == "Add 2 games"
        assert "Anno is already in your list" in dialog.note.text()
        return True

    answers.append(check)
    page.add(captures)
    settle(qtbot, page)
    assert shown.messages == []
    layout = ready.layout
    assert layout.sources == (
        Source(captures / "Anno", Kind.GAME),
        Source(captures, Kind.COLLECTION),
    )
    assert layout.name_of(captures / "Anno").name == "Anno"
    assert load_layout(layout.out_dir) == layout


def test_an_unsure_folder_is_shown_as_a_question(
    qtbot: QtBot, ready: Session, tmp_path: Path, answers: list[Answer]
) -> None:
    odd = make_names(tmp_path / "Valorant", "x.mp4", "Highlights/a.mp4", "2025/b.mp4")
    page = open_page(qtbot, ready)

    def check(dialog: QDialog) -> bool:
        assert isinstance(dialog, AddFolderDialog)
        assert "Please check" in texts(dialog) and dialog.kinds.kind is Kind.GAME
        assert dialog.add_button.text() == "Add Valorant"
        dialog.kinds.choices[Kind.COLLECTION].radio.setChecked(True)
        assert dialog.add_button.text() == "Add 3 games"
        dialog.kinds.choices[Kind.GAME].radio.setChecked(True)
        return True

    answers.append(check)
    page.add(odd)
    settle(qtbot, page)
    assert ready.layout.sources[-1] == Source(odd, Kind.GAME)


def test_a_same_name_folder_joins_the_game(
    qtbot: QtBot, ready: Session, tmp_path: Path, answers: list[Answer]
) -> None:
    second = make_names(tmp_path / "Old" / "Anno", "a.mp4")
    page = open_page(qtbot, ready)
    answers.append(accept)  # only the dialog that adds it: no question about the name
    page.add(second)
    settle(qtbot, page)
    assert ready.layout.name_of(second).name == "Anno"
    assert "Anno needs a name" not in texts(page)


def test_a_name_given_to_another_folder_needs_another_name(
    qtbot: QtBot, ready: Session, tmp_path: Path, answers: list[Answer]
) -> None:
    name_taken(ready, tmp_path)
    second = make_names(tmp_path / "Old" / "Anno", "a.mp4")
    page = open_page(qtbot, ready)

    def name_it(dialog: QDialog) -> bool:
        assert isinstance(dialog, NameDialog)
        assert "Two folders are called Anno" in texts(dialog)
        assert dialog.edit.text() == "Anno (Old)" and dialog.use_button.isEnabled()
        for taken in ("Anno", "anno", "", "a:b"):
            dialog.edit.setText(taken)
            assert not dialog.use_button.isEnabled() and dialog.problem.text(), taken
        dialog.edit.setText("Anno 2019")
        return True

    answers += [accept, refuse]
    page.add(second)
    settle(qtbot, page)
    assert len(ready.layout.sources) == 1  # "Don't add it"

    answers += [accept, name_it]
    page.add(second)
    settle(qtbot, page)
    assert ready.layout.name_of(second).name == "Anno 2019"
    assert "Anno 2019" in texts(page)


def name_taken(session: Session, tmp_path: Path) -> None:
    """The listed game is in a folder called Recordings, and the user named it Anno."""
    folder = make_names(tmp_path / "Recordings", "a.mp4")
    layout = Layout(session.layout.out_dir, (Source(folder, Kind.GAME),))
    save_layout(layout.with_name(folder, "Anno"))
    session.reload()


def test_a_game_left_without_a_name_is_marked(
    qtbot: QtBot, ready: Session, tmp_path: Path, answers: list[Answer]
) -> None:
    name_taken(ready, tmp_path)
    old = make_names(tmp_path / "Old", "Anno/a.mp4", "Tekken/b.mp4")
    page = open_page(qtbot, ready)
    answers += [accept, refuse]  # add the collection, "Not now" for the name
    page.add(old)
    settle(qtbot, page)
    assert ready.layout.sources[-1] == Source(old, Kind.COLLECTION)
    assert "Anno needs a name" in texts(page)
    answers.append(accept)
    press(page, "Choose a name...")
    settle(qtbot, page)
    assert "Anno needs a name" not in texts(page)
    assert ready.layout.name_of(old / "Anno").name == "Anno (Old)"


def test_folders_that_cannot_be_added_say_why(
    qtbot: QtBot, ready: Session, tmp_path: Path, shown: Shown
) -> None:
    page = open_page(qtbot, ready)
    page.add(tmp_path / "Captures" / "Anno")
    assert shown.titles() == ["Already in your list"]
    page.add(ready.layout.out_dir)
    assert "must be different" in shown.messages[-1][2]


def test_the_clip_folder_cannot_be_the_output_folder(
    qtbot: QtBot,
    ready: Session,
    tmp_path: Path,
    shown: Shown,
    pick: Callable[[Path | None], None],
) -> None:
    page = open_page(qtbot, ready)
    out = ready.out_dir
    pick(tmp_path / "Captures" / "Anno")
    press(page, "Change...")
    settle(qtbot, page)
    (kind, title, message) = shown.messages[0]
    assert kind == "error" and title == "Could not do that"
    assert "different" in message and "Traceback" not in message
    assert ready.out_dir == out


def test_removing_a_folder_asks_and_touches_no_file(
    qtbot: QtBot, ready: Session, tmp_path: Path, shown: Shown
) -> None:
    page = open_page(qtbot, ready)
    before = sorted(p for p in tmp_path.rglob("*.mp4"))
    press(page, "Remove")
    assert "No file is touched" in shown.messages[-1][2]
    assert len(ready.layout.sources) == 1
    shown.yes_no_answer = True
    press(page, "Remove")
    settle(qtbot, page)
    assert ready.layout.sources == ()
    assert sorted(p for p in tmp_path.rglob("*.mp4")) == before


# --- Moving compressed copies -----------------------------------------------------------------


@pytest.fixture
def copies(tmp_path: Path, clip_hevc_low: Path) -> Callable[..., list[Path]]:
    """Files that carry clipdump's tag, as a compress run leaves them."""

    def make(folder: Path, *names: str) -> list[Path]:
        tagged = tmp_path / "tagged.mp4"
        if not tagged.exists():
            command = ["ffmpeg", "-v", "error", "-i", str(clip_hevc_low), "-c", "copy"]
            command += [*tag_args("compress"), "-movflags", "use_metadata_tags", str(tagged)]
            subprocess.run(command, check=True)
        made = []
        for name in names:
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(tagged, path)
            made.append(path)
        return made

    return make


@pytest.fixture
def old(session: Session, tmp_path: Path, copies: Callable[..., list[Path]]) -> Session:
    """An output folder made by 0.4 whose library root was the game folder `Anno`."""
    anno = make_names(tmp_path / "Captures" / "Anno", "a.mp4", "b.mp4")
    out = (tmp_path / "out").resolve()
    copies(out, "a.mp4", "b.mp4")
    marker = marker_path(out)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"version": 1, "library_root": str(anno)}), "utf-8")
    session.set_out_dir(out)
    return session


def found(out: Path) -> list[str]:
    return sorted(p.relative_to(out).as_posix() for p in out.rglob("*.mp4"))


@pytest.mark.slow
def test_the_update_is_shown_and_waits_for_a_yes(
    qtbot: QtBot, old: Session, answers: list[Answer], shown: Shown
) -> None:
    out = old.layout.out_dir
    page = open_page(qtbot, old)
    assert "has to be updated first" in texts(page)

    def check(dialog: QDialog) -> bool:
        assert isinstance(dialog, MovesDialog)
        assert dialog.go_button.text() == "Move 2 copies"
        assert dialog.table.shown("a.mp4") == ["a.mp4", str(Path("Anno/a.mp4"))]
        return False

    answers.append(check)
    press(page, "Update...")
    settle(qtbot, page)
    assert found(out) == ["a.mp4", "b.mp4"] and old.layout.needs_update

    answers.append(accept)
    press(page, "Update...")
    settle(qtbot, page)
    assert found(out) == ["Anno/a.mp4", "Anno/b.mp4"]
    assert not old.layout.needs_update and sources_path(out).exists()
    assert "Moved 2 compressed copies" in texts(page)
    assert shown.messages == []


@pytest.mark.slow
@pytest.mark.parametrize("undo", [False, True], ids=["finish", "undo"])
def test_an_interrupted_move_can_be_finished_or_undone(
    qtbot: QtBot,
    old: Session,
    answers: list[Answer],
    monkeypatch: pytest.MonkeyPatch,
    undo: bool,
) -> None:
    out = old.layout.out_dir

    class PowerCut(BaseException):
        pass

    real, moves = migrate.move_new, []

    def dying(source: Path, target: Path) -> None:
        if moves:
            raise PowerCut
        moves.append(target)
        real(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "move_new", dying)
        with pytest.raises(PowerCut):
            migrate.apply(migrate.plan_update(out, Kind.GAME))
    old.reload()
    page = open_page(qtbot, old)
    assert "was interrupted" in texts(page)

    halfway = found(out)
    answers.append(refuse)  # "Not now"
    press(page, "Finish or undo...")
    settle(qtbot, page)
    assert found(out) == halfway and old.layout.interrupted

    def answer(dialog: QDialog) -> bool:
        assert isinstance(dialog, InterruptedDialog)
        press(dialog, "Undo the move" if undo else "Finish the move")
        return True

    answers.append(answer)
    press(page, "Finish or undo...")
    settle(qtbot, page)
    assert found(out) == (["a.mp4", "b.mp4"] if undo else ["Anno/a.mp4", "Anno/b.mp4"])
    assert old.layout.needs_update is undo and not old.layout.interrupted


@pytest.mark.slow
def test_renaming_a_game_moves_its_copies_after_a_yes(
    qtbot: QtBot,
    ready: Session,
    answers: list[Answer],
    copies: Callable[..., list[Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    running = watch_running(monkeypatch, folder_base, "apply", ready)
    out = ready.layout.out_dir
    copies(out, "Anno/a.mp4")
    page = open_page(qtbot, ready)
    changed: list[None] = []
    ready.library_changed.connect(lambda: changed.append(None))

    def rename(dialog: QDialog) -> bool:
        assert isinstance(dialog, NameDialog)
        dialog.edit.setText("Anno 1800")
        return True

    answers += [rename, refuse]
    press(page, "Rename...")
    settle(qtbot, page)
    assert found(out) == ["Anno/a.mp4"]
    answers += [rename, accept]
    press(page, "Rename...")
    settle(qtbot, page)
    assert found(out) == ["Anno 1800/a.mp4"]
    assert changed  # the other pages read the moved copies again
    assert running == [{Step.ADD: "Moving copies..."}] and ready.running == {}


@pytest.mark.slow
def test_choosing_another_output_folder_moves_its_copies_only_after_a_yes(
    qtbot: QtBot,
    ready: Session,
    tmp_path: Path,
    answers: list[Answer],
    pick: Callable[[Path | None], None],
    copies: Callable[..., list[Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The game has another name here than in the folder that is picked."""
    first, other = ready.layout.out_dir, (tmp_path / "other").resolve()
    anno = (tmp_path / "Captures" / "Anno").resolve()
    save_layout(load_layout(other).with_source(anno, Kind.GAME))
    copies(other, "Anno/a.mp4")
    save_layout(ready.layout.with_name(anno, "Anno 1800"))
    ready.reload()
    page = open_page(qtbot, ready)
    pick(other)
    answers.append(refuse)
    press(page, "Change...")
    settle(qtbot, page)
    assert found(other) == ["Anno/a.mp4"] and load_layout(other).games == ()
    assert ready.out_dir == first
    announced = watch_running(monkeypatch, folders_module, "apply", ready)
    threads: list[bool] = []
    for name in ("check_output", "plan_edit", "apply"):
        real = getattr(folders_module, name)

        def watched(*args: object, real: Callable[..., object] = real, **kwargs: object) -> object:
            threads.append(threading.current_thread() is threading.main_thread())
            return real(*args, **kwargs)

        monkeypatch.setattr(folders_module, name, watched)
    answers.append(accept)
    press(page, "Change...")
    settle(qtbot, page)
    assert found(other) == ["Anno 1800/a.mp4"] and ready.out_dir == other
    assert threads == [False] * 3  # the window never waits for the disk
    assert announced == [{Step.ADD: "Moving copies..."}] and ready.running == {}
    assert "Moved 1 compressed copy" in texts(page)


@pytest.mark.slow
def test_changing_the_kind_is_undone_when_the_moves_are_refused(
    qtbot: QtBot, ready: Session, answers: list[Answer], copies: Callable[..., list[Path]],
    tmp_path: Path,
) -> None:  # fmt: skip
    anno = make_names(tmp_path / "Captures" / "Anno", "Ranked/r.mp4")
    copies(ready.layout.out_dir, "Anno/Ranked/r.mp4")
    os.utime(anno / "Ranked" / "r.mp4")
    page = open_page(qtbot, ready)
    kinds = [c for c in page.findChildren(QComboBox) if c.isVisible()]
    answers.append(refuse)
    kinds[0].setCurrentIndex(0)
    kinds[0].activated.emit(0)
    settle(qtbot, page)
    assert ready.layout.sources == (Source(anno, Kind.GAME),)
    shown_now = [c for c in page.findChildren(QComboBox) if c.isVisible()]
    assert shown_now[0].currentData() == Kind.GAME.value


# --- Nothing is cut off -----------------------------------------------------------------------


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_nothing_is_cut_at_the_smallest_window(
    qtbot: QtBot, qapp: QApplication, ready: Session, tmp_path: Path, dark: bool
) -> None:
    theme.apply(qapp, dark=dark)
    name_taken(ready, tmp_path)
    many = make_names(
        tmp_path / "A rather long folder name for old recordings from the laptop",
        "Anno/a.mp4", *[f"Game number {i}/a.mp4" for i in range(12)],
    )  # fmt: skip
    layout = ready.layout.with_source(many, Kind.COLLECTION)
    save_layout(layout)
    ready.reload()
    window = MainWindow(ready)
    qtbot.addWidget(window)
    window.resize(window.minimumSize())
    window.show()
    window.show_page(FoldersPage)
    settle(qtbot, window.folders)
    assert "Anno needs a name" in texts(window.folders)
    assert cut_texts(window.folders) == []
    ready.set_out_dir(None)
    window.show_page(AddClipsPage)
    settle(qtbot, window.add)
    assert "Two choices" in texts(window.add)
    assert cut_texts(window) == []
    window.close()


@pytest.mark.slow
def test_the_kind_question_of_the_update(qtbot: QtBot, old: Session, tmp_path: Path) -> None:
    root = tmp_path / "Captures" / "Anno"
    question = KindDialog(migrate.OldLayout(root, detect_kind(root), True))
    qtbot.addWidget(question)
    question.show()
    QApplication.processEvents()
    assert question.kinds.kind is Kind.GAME
    assert cut_texts(question) == []


def test_dialogs_get_a_parent(
    qtbot: QtBot, ready: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Modal dialogs belong to the window, so they open above it."""
    parents: list[QWidget | None] = []
    page = open_page(qtbot, ready)

    def ask(parent: QWidget | None, *_args: object) -> None:
        parents.append(parent)

    monkeypatch.setattr(folder_dialogs, "ask_rename", ask)
    press(page, "Rename...")
    assert parents == [page]


def test_skipped_links_are_shown_until_the_real_folder_is_added(
    qtbot: QtBot, ready: Session, tmp_path: Path
) -> None:
    captures, out = (tmp_path / "Captures").resolve(), ready.layout.out_dir
    moved = make_names(tmp_path / "Disk", *(f"Game {n}/a.mp4" for n in range(7)))
    for folder in moved.iterdir():
        command = ["cmd", "/c", "mklink", "/J", str(captures / "Anno" / folder.name), str(folder)]
        subprocess.run(command, check=True, capture_output=True)
    window = MainWindow(ready)
    qtbot.addWidget(window)
    window.show()
    window.resize(window.minimumSize())
    window.show_page(FoldersPage)
    settle(qtbot, window.folders)
    assert "7 links were skipped" in texts(window.folders)
    assert f"Game 0 → {moved / 'Game 0'}" in texts(window.folders)
    assert "and 2 more" in texts(window.folders) and cut_texts(window) == []

    window.show_page(OverviewPage)
    window.overview.scan()
    settle(qtbot, window.overview)
    settle_steps(qtbot, ready)  # the message is drawn again once the steps are read
    qtbot.waitUntil(lambda: "Some links were skipped" in texts(window.overview))
    qtbot.waitUntil(lambda: cut_texts(window) == [])  # when the new message has its place

    save_layout(load_layout(out).with_source(moved, Kind.COLLECTION))
    ready.reload()
    settle(qtbot, window.folders)
    settle(qtbot, window.overview)
    assert "links were skipped" not in texts(window.folders)
    assert "links were skipped" not in texts(window.overview)
