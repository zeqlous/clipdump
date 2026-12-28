"""Quarantine page and the typed confirmation dialog (invariant 7)."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLabel
from pytestqt.qtbot import QtBot

from clipdump.core import quarantine as q
from clipdump.core.batch import BatchOptions, Status, run_batch
from clipdump.core.encoder import EncodeOptions
from clipdump.core.lock import LockError
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.sources import Kind, load_layout
from clipdump.core.vault import Vault, default_vault_path
from clipdump.core.verify import VerifyOptions
from clipdump.gui import confirm, dialogs, theme
from clipdump.gui.confirm import TypedConfirmDialog
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages import quarantine
from clipdump.gui.pages.folders import FoldersPage
from clipdump.gui.pages.quarantine import QuarantinePage
from clipdump.gui.session import Session
from clipdump.gui.steps import Step
from clipdump.gui.table import Cell, Table

from .conftest import Shown
from .support import cut_texts, make_names, press, settle, texts, watch_running

Held = Callable[..., AbstractContextManager[None]]  # the `held_elsewhere` fixture
OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)
REQUEST = q.ConfirmRequest("replace", "replace", 2, 2 * 2**20, 3 * 2**19, "Type replace")


@pytest.fixture(scope="module")
def tiny_clip(tmp_path_factory: pytest.TempPathFactory, make_clip: Callable[..., Path]) -> Path:
    return make_clip(tmp_path_factory.mktemp("tiny") / "tiny.mp4", duration=1.0, size="160x90")


@pytest.fixture
def library(tmp_path: Path, tiny_clip: Path) -> tuple[Path, Path]:
    """lib/Game/a.mp4 + b.mp4, compressed into out/."""
    root, out = tmp_path / "lib", tmp_path / "out"
    for name in ("a.mp4", "b.mp4"):
        target = root / "Game" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tiny_clip, target)
    with Vault.open(default_vault_path(out)) as vault:
        result = run_batch(root, out, OPTIONS, vault=vault)
    assert result.count(Status.COMPRESSED) == 2
    return root, out


class Answers:
    """Stands in for the typed dialog: records each request, answers with `word`."""

    def __init__(self) -> None:
        self.word: str | None = None
        self.requests: list[q.ConfirmRequest] = []

    def __call__(self, _parent: object, request: q.ConfirmRequest, _where: str = "") -> str | None:
        self.requests.append(request)
        return self.word


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Answers:
    record = Answers()
    monkeypatch.setattr(confirm, "ask_typed_confirmation", record)
    return record


@pytest.fixture
def page(qtbot: QtBot, session: Session, library: tuple[Path, Path]) -> QuarantinePage:
    _root, out = library
    session.set_out_dir(out)
    widget = QuarantinePage(session)
    qtbot.addWidget(widget)
    widget.refresh()
    idle(qtbot, widget)
    return widget


def idle(qtbot: QtBot, page: QuarantinePage) -> None:
    """Until nothing runs: a change reads the folders again, which starts the next check."""
    settle(qtbot, page)
    qtbot.wait(20)
    settle(qtbot, page)


def replace_both(qtbot: QtBot, page: QuarantinePage, answers: Answers) -> None:
    answers.word = "replace"
    page.replace()
    idle(qtbot, page)


# --- The dialog ---


def test_confirm_button_is_disabled_until_the_exact_word(qtbot: QtBot) -> None:
    dialog = TypedConfirmDialog(REQUEST)
    qtbot.addWidget(dialog)
    assert not dialog.confirm_button.isEnabled()
    for wrong in ("repl", "Replace", "REPLACE", "replace it", "purge"):
        dialog.answer.setText(wrong)
        assert not dialog.confirm_button.isEnabled(), wrong
        dialog.accept()  # even forced, it does not accept without the word
        assert dialog.typed() is None
    dialog.answer.setText("replace")
    assert dialog.confirm_button.isEnabled()
    dialog.confirm_button.click()
    assert dialog.typed() == "replace"


def test_dialog_shows_count_size_and_space_freed(qtbot: QtBot) -> None:
    dialog = TypedConfirmDialog(REQUEST)
    qtbot.addWidget(dialog)
    shown_text = texts(dialog)
    assert "Replace 2 originals?" in shown_text and "Type <b>replace</b>" in shown_text
    prompt = next(w for w in dialog.findChildren(QLabel) if "<b>" in w.text())
    assert prompt.textFormat() == Qt.TextFormat.RichText  # shown in bold, not as a tag
    assert "2.0 MB" in shown_text and "1.5 MB" in shown_text
    assert ("Originals that move to quarantine", "2") in confirm.facts(REQUEST)
    assert ("Space freed once they are deleted from quarantine", "1.5 MB") in confirm.facts(REQUEST)
    assert confirm.facts(REQUEST, "30 days")[-1][1] == "30 days"
    purge = q.ConfirmRequest("purge", "purge", 3, 9_000_000, 9_000_000, "Type purge")
    assert "permanently deleted" in confirm.explain(purge)
    assert "cannot be undone" in confirm.explain(purge)
    assert [value for _label, value in confirm.facts(purge)] == ["3", "8.6 MB", "8.6 MB"]


def test_cancelling_the_dialog_returns_nothing(qtbot: QtBot) -> None:
    dialog = TypedConfirmDialog(REQUEST)
    qtbot.addWidget(dialog)
    dialog.answer.setText("replace")
    dialog.reject()
    assert dialog.typed() is None


@pytest.mark.slow
def test_core_refuses_without_a_confirmation_callback(library: tuple[Path, Path]) -> None:
    root, out = library
    with Vault.open(default_vault_path(out)) as vault:
        plan = q.plan_replace(out, vault.compressed_outputs())
    before = sorted(p.name for p in (root / "Game").iterdir())
    with pytest.raises(q.ReplaceRefused):
        q.confirm_and_replace(plan, confirm=None)
    assert sorted(p.name for p in (root / "Game").iterdir()) == before
    assert not q.quarantine_root(root / "Game").exists() or q.load_manifest(root / "Game") == []


# --- The page ---


@pytest.mark.slow
def test_cancelling_the_replace_changes_nothing(
    qtbot: QtBot, page: QuarantinePage, answers: Answers, library: tuple[Path, Path], shown: Shown
) -> None:
    root, _out = library
    original = (root / "Game" / "a.mp4").read_bytes()
    (row,) = page.games.rows
    assert [c.text for c in row.cells[:2]] == ["Game", "2"]
    answers.word = None  # the user cancels
    session, announced = page.session, list[str]()
    session.steps_changed.connect(lambda: announced.extend(session.running.values()))
    page.replace()
    idle(qtbot, page)
    assert announced == []  # a question is no work
    assert len(answers.requests) == 1
    assert answers.requests[0].files == 2 and answers.requests[0].word == "replace"
    assert (root / "Game" / "a.mp4").read_bytes() == original
    assert q.load_manifest(root / "Game") == []
    assert shown.titles() == ["Nothing was changed"]


@pytest.mark.slow
def test_a_wrong_word_changes_nothing(
    qtbot: QtBot, page: QuarantinePage, answers: Answers, library: tuple[Path, Path]
) -> None:
    root, _out = library
    answers.word = "yes"
    page.replace()
    idle(qtbot, page)
    assert q.load_manifest(root / "Game") == []


@pytest.mark.slow
def test_replace_restore_cycle(
    qtbot: QtBot,
    page: QuarantinePage,
    answers: Answers,
    library: tuple[Path, Path],
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _out = library
    original = (root / "Game" / "a.mp4").read_bytes()
    running = watch_running(monkeypatch, q, "_replace_all", page.session)
    replace_both(qtbot, page, answers)
    assert running == [{Step.FREE: "Replacing..."}] and page.session.running == {}
    assert shown.messages == []
    assert "2 of 2 originals replaced" in page.status.text()
    assert len(page.held.rows) == 2
    assert (root / "Game" / "a.mp4").read_bytes() != original
    assert (q.quarantine_root(root / "Game") / "a.mp4").read_bytes() == original

    page.held.set_checked([page.held.rows[0].key])
    page.restore_selected()
    idle(qtbot, page)
    assert len(page.held.rows) == 1
    page.restore_all()
    idle(qtbot, page)
    assert len(page.held.rows) == 0
    assert (root / "Game" / "a.mp4").read_bytes() == original


def age_manifest(root: Path, days: int) -> None:
    """Pretend every replacement happened `days` ago."""
    path = q.quarantine_root(root / "Game") / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    when = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    for entry in data["entries"]:
        entry["replaced_at"] = when
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.slow
def test_setting_a_retention_asks_before_the_purge_it_causes(
    qtbot: QtBot,
    page: QuarantinePage,
    answers: Answers,
    library: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, out = library
    running = watch_running(monkeypatch, quarantine, "run_set_retention", page.session)
    replace_both(qtbot, page, answers)
    age_manifest(root, 10)
    page.refresh()
    idle(qtbot, page)

    answers.word = None  # cancel: nothing saved, nothing deleted
    page.retention_on.setChecked(True)
    page.retention_days.setValue(5)
    page.apply_retention()
    idle(qtbot, page)
    assert answers.requests[-1].action == "purge" and answers.requests[-1].files == 2
    assert q.load_retention(out) is None  # the previous setting (off) stays
    assert not page.retention_on.isChecked()  # and the controls show it again
    assert len(list(q.quarantine_root(root / "Game").glob("*.mp4"))) == 2
    assert "The setting was not changed" in page.status.text()
    assert "nothing was purged" in page.status.text()

    answers.word = "purge"
    page.retention_on.setChecked(True)
    page.retention_days.setValue(5)
    page.apply_retention()
    idle(qtbot, page)
    assert not (q.quarantine_root(root / "Game") / "a.mp4").exists()
    assert len(page.held.rows) == 0
    assert q.load_retention(out) == 5
    assert running == [{Step.FREE: "Checking..."}] * 2 and page.session.running == {}


@pytest.mark.slow
def test_editing_the_folders_does_not_turn_deleting_on_again(
    qtbot: QtBot, session: Session, library: tuple[Path, Path], answers: Answers, tmp_path: Path
) -> None:
    """Turned off on this page, then a folder added on another one: the old period came back, and
    the next compress deleted the originals the user had chosen to keep."""
    root, out = library
    q.save_retention(out, 30)
    session.set_out_dir(out)
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show_page(QuarantinePage)
    idle(qtbot, window.free)
    replace_both(qtbot, window.free, answers)
    window.free.retention_on.setChecked(False)
    window.free.apply_retention()
    idle(qtbot, window.free)
    assert q.load_retention(out) is None and session.layout.retention_days is None

    window.show_page(FoldersPage)
    settle(qtbot, window.folders)
    more = make_names(tmp_path / "More", "Celeste/c.mp4")
    window.folders._save(window.folders.layout_shown.with_source(more, Kind.COLLECTION))
    settle(qtbot, window.folders)
    assert len(load_layout(out).sources) == 2 and q.load_retention(out) is None
    age_manifest(root, 400)
    assert q.purge(out).removed == () and len(q.load_entries(out)) == 2


@pytest.mark.slow
def test_retention_that_frees_nothing_does_not_ask(
    qtbot: QtBot, page: QuarantinePage, answers: Answers, library: tuple[Path, Path]
) -> None:
    _root, out = library
    replace_both(qtbot, page, answers)
    asked = len(answers.requests)
    page.retention_on.setChecked(True)
    page.retention_days.setValue(30)
    page.apply_retention()
    idle(qtbot, page)
    assert len(answers.requests) == asked
    assert q.load_retention(out) == 30
    assert len(page.held.rows) == 2


@pytest.mark.slow
def test_nothing_moves_while_another_run_uses_the_folder(
    qtbot: QtBot,
    page: QuarantinePage,
    answers: Answers,
    library: tuple[Path, Path],
    shown: Shown,
    held_elsewhere: Held,
) -> None:
    """Such as this app's own Compress page, which runs on another thread."""
    root, out = library
    replace_both(qtbot, page, answers)
    age_manifest(root, 10)
    q.save_retention(out, 5)
    page.refresh()
    idle(qtbot, page)
    asked = len(answers.requests)
    quarantined = sorted(q.quarantine_root(root / "Game").iterdir())
    shown.yes_no_answer = True
    with held_elsewhere(out, "compress"):
        page.restore_all()
        idle(qtbot, page)
        page.retention_days.setValue(1)
        page.apply_retention()
        idle(qtbot, page)
        page.purge_now()
        idle(qtbot, page)
    assert [type(e) for e in shown.errors] == [LockError] * 3
    assert len(answers.requests) == asked
    assert q.load_retention(out) == 5
    assert sorted(q.quarantine_root(root / "Game").iterdir()) == quarantined


@pytest.mark.slow
def test_replace_is_refused_while_another_run_uses_the_folder(
    qtbot: QtBot,
    page: QuarantinePage,
    answers: Answers,
    library: tuple[Path, Path],
    shown: Shown,
    held_elsewhere: Held,
) -> None:
    root, out = library
    answers.word = "replace"
    with held_elsewhere(out, "compress"):
        page.replace()
        idle(qtbot, page)
    assert [type(e) for e in shown.errors] == [LockError]
    assert answers.requests == []  # refused before asking
    assert q.load_manifest(root / "Game") == []
    assert (out / "Game" / "a.mp4").is_file()


@pytest.mark.slow
def test_restoring_an_expired_original_does_not_purge_it(
    qtbot: QtBot, page: QuarantinePage, answers: Answers, library: tuple[Path, Path]
) -> None:
    root, out = library
    original = (root / "Game" / "a.mp4").read_bytes()
    replace_both(qtbot, page, answers)
    age_manifest(root, 10)
    q.save_retention(out, 1)
    page.refresh()
    idle(qtbot, page)
    page.restore_all()
    idle(qtbot, page)
    assert (root / "Game" / "a.mp4").read_bytes() == original
    assert {e.state for e in q.load_manifest(root / "Game")} == {q.State.RESTORED}


def test_without_a_compressed_library_the_page_explains(
    qtbot: QtBot, session: Session, tmp_path: Path
) -> None:
    session.set_out_dir(tmp_path / "out")
    widget = QuarantinePage(session)
    qtbot.addWidget(widget)
    widget.refresh()
    idle(qtbot, widget)
    assert "Add your clip folders first" in texts(widget)
    assert not widget.restore_all_button.isEnabled()


# --- Choosing what to replace ---


@pytest.fixture
def two_games(
    tmp_path: Path, tiny_clip: Path, qtbot: QtBot, session: Session
) -> tuple[Path, Path, QuarantinePage]:
    """lib/Anno/a.mp4, lib/Anno/b.mp4 and lib/Valorant/c.mp4, compressed into out/."""
    root, out = tmp_path / "lib", tmp_path / "out"
    for name in ("Anno/a.mp4", "Anno/b.mp4", "Valorant/c.mp4"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tiny_clip, root / name)
    with Vault.open(default_vault_path(out)) as vault:
        run_batch(root, out, OPTIONS, vault=vault)
    session.set_out_dir(out)
    page = QuarantinePage(session)
    qtbot.addWidget(page)
    page.refresh()
    idle(qtbot, page)
    return root, out, page


@pytest.mark.slow
def test_every_game_is_offered_and_only_ticked_ones_are_replaced(
    qtbot: QtBot, two_games: tuple[Path, Path, QuarantinePage], answers: Answers
) -> None:
    root, _out, page = two_games
    assert page.replace_button.text() == "Replace 3 originals..."
    page.games.set_checked(["Valorant"])
    assert page.bar.summary.text().startswith("1 original in 1 game, ")
    answers.word = "replace"
    press(page, "Replace 1 original...")
    idle(qtbot, page)
    assert answers.requests[0].files == 1
    assert len(q.load_manifest(root / "Valorant")) == 1
    assert not q.quarantine_root(root / "Anno").exists()
    assert page.games.checked() == []  # the user had unticked Anno 1800: it stays so
    assert [row.key for row in page.games.rows] == ["Anno"]


@pytest.mark.slow
def test_an_open_game_lists_its_clips_and_replaces_only_them(
    qtbot: QtBot, two_games: tuple[Path, Path, QuarantinePage], answers: Answers
) -> None:
    root, _out, page = two_games
    page.games.opened.emit("Anno")
    assert page.title_label.text() == "Anno"
    assert sorted(row.cells[0].text for row in page.clips.rows) == ["a.mp4", "b.mp4"]
    answers.word = "replace"
    press(page, "Replace 2 originals...")
    idle(qtbot, page)
    assert len(q.load_manifest(root / "Anno")) == 2
    assert not q.quarantine_root(root / "Valorant").exists()
    assert page.title_label.text() == "Free up space"  # nothing is left in that game


@pytest.mark.slow
def test_clips_that_cannot_be_replaced_are_explained(
    qtbot: QtBot,
    two_games: tuple[Path, Path, QuarantinePage],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _out, page = two_games
    (root / "Anno" / "a.mp4").write_bytes(b"changed")
    press(page, "Check again")
    idle(qtbot, page)
    assert page.replace_button.text() == "Replace 2 originals..."
    assert "1 compressed clip is not offered" in page.skipped_text.text()
    seen: list[tuple[Cell, ...]] = []
    monkeypatch.setattr(dialogs, "run", lambda d: seen.append(d.findChild(Table).rows[0].cells))
    press(page, "See which")
    assert [c.text for c in seen[0]] == [
        "a.mp4",
        "The original changed since it was compressed",
    ]


@pytest.mark.slow
def test_the_page_notices_what_other_pages_did(
    qtbot: QtBot, two_games: tuple[Path, Path, QuarantinePage], session: Session
) -> None:
    _root, out, page = two_games
    (out / "Anno" / "a.mp4").unlink()
    session.library_changed.emit()  # what a finished run sends
    assert not page.replace_button.isEnabled()  # the old plan is void at once
    page.refresh()  # what opening the page does
    idle(qtbot, page)
    assert page.replace_button.text() == "Replace 2 originals..."


@pytest.mark.slow
def test_the_next_deletion_is_announced(
    qtbot: QtBot,
    page: QuarantinePage,
    answers: Answers,
    library: tuple[Path, Path],
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, out = library
    replace_both(qtbot, page, answers)
    assert page.due_label.text() == "Nothing is ever deleted"
    assert {row.cells[4].text for row in page.held.rows} == {"never"}
    q.save_retention(out, 30)
    page.refresh()
    idle(qtbot, page)
    day = (datetime.now().astimezone() + timedelta(days=30)).date().isoformat()
    assert page.due_label.text() == f"Next: 2 originals on {day}"
    assert {row.cells[4].text for row in page.held.rows} == {day}
    assert "deleted after 30 days" in page.step_three.text()
    assert not page.apply_button.isEnabled()  # nothing to save
    page.retention_days.setValue(31)
    assert page.apply_button.isEnabled()
    age_manifest(root, 40)
    page.refresh()
    idle(qtbot, page)
    page.view.choose("held")
    assert page.due_label.text() == "2 originals can be deleted now"
    assert page.purge_button.isVisibleTo(page)
    running = watch_running(monkeypatch, quarantine, "run_purge", page.session)
    page.purge_now()  # answered with no
    assert not page.busy and running == []
    shown.yes_no_answer = True
    page.purge_now()
    idle(qtbot, page)
    assert page.held.rows == [] and page.session.running == {}
    assert running == [{Step.FREE: "Deleting..."}]


@pytest.mark.slow
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_nothing_is_cut(
    qtbot: QtBot, qapp: QApplication, page: QuarantinePage, answers: Answers,
    library: tuple[Path, Path], dark: bool,
) -> None:  # fmt: skip
    theme.apply(qapp, dark=dark)
    page.resize(880, 720)  # what the smallest window leaves for a page
    page.show()
    qtbot.wait(20)
    assert cut_texts(page) == []
    page.games.opened.emit(page.games.rows[0].key)
    qtbot.wait(20)
    assert cut_texts(page) == []
    replace_both(qtbot, page, answers)
    assert cut_texts(page) == []
    age_manifest(library[0], 10)
    q.save_retention(library[1], 1)
    page.refresh()
    idle(qtbot, page)
    page.view.choose("held")
    page.held.set_checked([row.key for row in page.held.rows])
    qtbot.wait(20)
    assert cut_texts(page) == []
    for request in (REQUEST, q.ConfirmRequest("purge", "purge", 1234, 9 * 2**40, 9 * 2**40, "")):
        dialog = TypedConfirmDialog(request, "never, until you choose so")
        qtbot.addWidget(dialog)
        dialog.show()
        qtbot.wait(20)
        assert cut_texts(dialog) == []
