"""Undo and "don't compress again" in the app. The core's own tests cover what Undo may remove;
here: the right questions are asked, their answers are what the core gets, and the pages show it.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core import undo as core_undo
from clipdump.core.overview import FileState
from clipdump.core.quarantine import Entry, MoveResult, State
from clipdump.core.sources import Kind, Layout, load_layout, save_layout
from clipdump.core.undo import UndoItem, UndoPlan
from clipdump.gui import clip_actions, dialogs, undo_dialogs
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages.overview import OverviewPage
from clipdump.gui.session import Session
from clipdump.gui.steps import Step

from .conftest import Shown
from .support import cut_texts, make_names, settle, texts


@pytest.fixture
def window(qtbot: QtBot, session: Session, tmp_path: Path) -> MainWindow:
    """Two games of names only, scanned (as unreadable clips, which is enough to exclude them)."""
    root = make_names(tmp_path / "Captures", "Anno/a.mp4", "Anno/b.mp4", "Rust/c.mp4")
    out = (tmp_path / "out").resolve()
    save_layout(Layout(out).with_source(root, Kind.COLLECTION))
    session.set_out_dir(out)
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    window.show_page(OverviewPage)
    window.overview.scan()
    settle(qtbot, window.overview)
    return window


def states(session: Session) -> dict[str, FileState]:
    assert session.overview is not None
    return {f.video.path.name: f.state for f in session.overview.files}


def test_a_game_is_excluded_and_allowed_again(window: MainWindow, session: Session) -> None:
    page = window.overview
    assert page.ticked.isHidden()
    anno = next(r for r in page.games.rows if r.cells[0].text == "Anno")
    page.games.set_checked([anno.key])
    assert not page.ticked.isHidden() and not page.ticked.undo_button.isEnabled()
    assert page.ticked.include_button.isHidden()
    page.ticked.exclude_button.click()
    assert load_layout(session.out_dir or Path()).excluded_games  # type: ignore[arg-type]
    assert states(session)["a.mp4"] is FileState.EXCLUDED
    assert states(session)["c.mp4"] is not FileState.EXCLUDED
    assert page.games.checked() == [anno.key] and page.ticked.exclude_button.isHidden()
    page.open_game(Path(str(anno.key)))
    assert {r.cells[5].text for r in page.clips.rows} == {"Excluded"}
    page.close_game()
    page.ticked.include_button.click()
    assert states(session)["a.mp4"] is FileState.UNREADABLE


def test_a_single_clip_is_excluded(
    qtbot: QtBot, window: MainWindow, session: Session, shown: Shown
) -> None:
    page = window.overview
    page.open_game(Path(str(page.games.rows[0].key)))
    first = page.clips.rows[0].key
    page.clips.set_checked([first])
    page.ticked.exclude_button.click()
    assert load_layout(session.out_dir or Path()).excluded_clips == (first,)
    assert shown.errors == []
    QApplication.processEvents()
    qtbot.wait(20)
    assert cut_texts(window) == []


def a_plan(out: Path, *, no_bin: str = "") -> UndoPlan:
    item = UndoItem(out / "a.mp4", out / "copy.mp4", 5, 1, 9, 1, no_bin=no_bin)
    return UndoPlan(out, (item,), ())


@pytest.mark.parametrize(
    ("yes", "no_bin", "forever", "ran"),
    [
        (False, "", False, None),
        (True, "", False, False),
        (True, "its drive has no Recycle Bin", False, False),
        (True, "its drive has no Recycle Bin", True, True),
    ],
)
def test_undo_asks_and_hands_on_the_answers(
    qtbot: QtBot,
    window: MainWindow,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    shown: Shown,
    yes: bool,
    no_bin: str,
    forever: bool,
    ran: bool | None,
) -> None:
    out = session.out_dir
    assert out is not None
    plan = a_plan(out, no_bin=no_bin)
    done: list[bool] = []

    def undo(
        got: UndoPlan,
        *,
        confirm: core_undo.Confirm,
        confirm_permanent: core_undo.ConfirmPermanent,
    ) -> list[MoveResult]:
        assert got is plan and confirm(got)
        done.append(confirm_permanent([]))
        return [MoveResult(out / "a.mp4", True, "copy moved to the Recycle Bin")]

    asked: list[str] = []
    monkeypatch.setattr(clip_actions, "plan_undo", lambda *_a: plan)
    monkeypatch.setattr(clip_actions, "undo", undo)
    monkeypatch.setattr(undo_dialogs, "ask_undo", lambda _w, _p: asked.append("undo") or yes)
    monkeypatch.setattr(
        undo_dialogs, "ask_permanent", lambda _w, _i: asked.append("forever") or forever
    )
    actions = window.overview.ticked
    window.overview.games.set_checked([window.overview.games.rows[0].key])
    actions.undo()
    settle(qtbot, window.overview)
    assert done == ([] if ran is None else [ran])
    assert asked == ["undo", *(["forever"] if yes and no_bin else [])]
    assert not actions.busy and session.undoing is None
    assert [t for t in shown.titles() if t.startswith("Done")] == (["Done: 1 clip"] if yes else [])


def test_nothing_to_undo_says_why(qtbot: QtBot, window: MainWindow, shown: Shown) -> None:
    window.overview.games.set_checked([window.overview.games.rows[0].key])
    window.overview.ticked.undo()
    settle(qtbot, window.overview)
    assert shown.titles() == ["Nothing to undo"] and shown.called("ask_undo") == []


def test_an_unfinished_undo_is_offered(
    qtbot: QtBot, window: MainWindow, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers: list[str] = []
    monkeypatch.setattr(clip_actions, "is_unfinished", lambda _out: True)
    monkeypatch.setattr(clip_actions, "cancel_undo", lambda _out: answers.append("cancel") or [])
    monkeypatch.setattr(clip_actions, "resume_undo", lambda _out: answers.append("resume") or [])
    window.overview.ticked.offer_unfinished()  # "Not now"
    assert answers == []
    for answer in (undo_dialogs.Unfinished.FINISH, undo_dialogs.Unfinished.GIVE_UP):
        monkeypatch.setattr(undo_dialogs, "ask_unfinished", lambda _w, _o, a=answer: a)
        window.overview.ticked.offer_unfinished()
        settle(qtbot, window.overview)
    assert answers == ["resume", "cancel"]


def test_the_undo_dialogs_cut_no_text(qtbot: QtBot, tmp_path: Path) -> None:
    folder = tmp_path / ("A very long folder name for old recordings " * 2).strip()
    items = tuple(
        UndoItem(
            folder / f"Counter-Strike 2_replay_2026.11.{n:02d}-23.59.59.mp4",
            None if n % 3 == 0 else folder / f"copy {n}.mp4",
            123_000_000_000,
            1,
            456_000_000_000,
            1,
            entry_id="x" if n % 2 else None,
            no_bin="the Recycle Bin is switched off for its drive" if n % 4 == 1 else "",
            note="the copy is kept: it does not carry the tag of a compressed copy",
        )
        for n in range(30)
    )
    skipped = tuple(
        core_undo.Skipped(folder / f"left {n}.mp4", "the original is not there " * 4)
        for n in range(12)
    )
    plan = UndoPlan(folder, items, skipped)
    for dialog in (
        undo_dialogs.UndoDialog(plan),
        undo_dialogs.PermanentDialog([i for i in items if i.no_bin and i.copy]),
        undo_dialogs.UnfinishedDialog(folder),
        dialogs.Dialog("x", buttons=()),
    ):
        qtbot.addWidget(dialog)
        dialog.show()
        QApplication.processEvents()
        assert cut_texts(dialog) == [], dialog.title_label.text()
        dialog.close()


def test_the_dialog_says_what_goes_back_and_what_is_removed(qtbot: QtBot, tmp_path: Path) -> None:
    dialog = undo_dialogs.UndoDialog(a_plan(tmp_path))
    qtbot.addWidget(dialog)
    dialog.show()
    said = texts(dialog)
    assert "Removed: 1 compressed copy" in said and "No original is ever deleted" in said
    assert dialog.table.shown(tmp_path / "a.mp4")[-2:] == ["stays", "5 B"]


def an_entry(state: State) -> Entry:
    return Entry(
        id="1", original="a", quarantined="b", replacement="c", output="d", original_bytes=1,
        replacement_bytes=1, original_mtime_ns=0, replaced_at="", state=state,
    )  # fmt: skip


def test_giving_up_does_not_say_that_it_was_undone(
    qtbot: QtBot,
    window: MainWindow,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    shown: Shown,
) -> None:
    back = MoveResult(Path("a.mp4"), True, "stays there", an_entry(State.RESTORED))
    still = MoveResult(Path("b.mp4"), True, "as before", an_entry(State.REPLACED))
    stuck = MoveResult(Path("c.mp4"), False, "in the way", an_entry(State.REPLACED))
    logged: list[str] = []
    monkeypatch.setattr(clip_actions, "log_moves", lambda _o, action, _r: logged.append(action))
    monkeypatch.setattr(clip_actions, "is_unfinished", lambda _out: True)
    monkeypatch.setattr(
        undo_dialogs, "ask_unfinished", lambda _w, _o: undo_dialogs.Unfinished.GIVE_UP
    )
    for results in ([back, still, still], [stuck], []):
        monkeypatch.setattr(clip_actions, "cancel_undo", lambda _out, r=results: r)
        window.overview.ticked.offer_unfinished()
        settle(qtbot, window.overview)
    assert logged == ["undo --cancel"] * 3 and session.undoing is None
    assert shown.titles() == ["Undo given up"] * 3
    said = [str(m) for m in shown.messages]
    assert "1 original is back in its place and stays there." in said[0]
    assert "2 clips are still replaced, as before." in said[0]
    assert "c.mp4: in the way" in said[1] and "1 clip is still replaced" in said[1]
    assert "Nothing more was removed." in said[2] and "Compressing would" not in "".join(said)


@pytest.mark.parametrize("fails", [False, True])
def test_a_running_undo_is_announced_until_it_ends(
    qtbot: QtBot,
    window: MainWindow,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    shown: Shown,
    fails: bool,
) -> None:
    out = session.out_dir
    assert out is not None
    going = threading.Event()

    def undo(_plan: UndoPlan, **_answers: object) -> list[MoveResult]:
        assert going.wait(30)
        if fails:
            raise core_undo.UndoError("the drive is gone")
        return []

    monkeypatch.setattr(clip_actions, "plan_undo", lambda *_a: a_plan(out))
    monkeypatch.setattr(clip_actions, "undo", undo)
    monkeypatch.setattr(undo_dialogs, "ask_undo", lambda _w, _p: True)
    window.overview.games.set_checked([window.overview.games.rows[0].key])
    window.overview.ticked.undo()
    try:
        qtbot.waitUntil(lambda: session.undoing is Step.REVIEW)
        assert session.library_work() == ["Review library: Undoing..."]
        assert "Undoing..." in texts(window.steps[Step.REVIEW])
        session.set_running(Step.REVIEW, "Scanning...")  # other work of the page comes and goes
        session.set_running(Step.REVIEW, None)
        assert session.library_work() == ["Review library: Undoing..."]
        monkeypatch.setattr(clip_actions, "is_unfinished", lambda _out: True)  # as its journal says
        for actions in (window.overview.ticked, window.compress.ticked, window.free.ticked):
            assert not actions.exclude_button.isEnabled() and not actions.undo_button.isEnabled()
            actions.offer_unfinished()
        assert shown.called("ask_unfinished") == []  # it was not cut short: it is running
        assert not window.close()  # it asks, and the answer is "keep running"
        assert len(shown.called("ask_close")) == 1
    finally:
        going.set()
        settle(qtbot, window.overview)
    assert session.undoing is None and session.library_work() == []
    qtbot.waitUntil(window.free.ticked.exclude_button.isEnabled)  # on the other pages too
    assert len(shown.errors) == (1 if fails else 0)


def test_closing_says_that_it_waits_for_an_undo(qtbot: QtBot) -> None:
    for undoing in (False, True):
        dialog = dialogs.CloseDialog(["Review library: Undoing..."], undoing=undoing)
        qtbot.addWidget(dialog)
        dialog.show()
        assert ("finished first" in texts(dialog)) is undoing and cut_texts(dialog) == []
