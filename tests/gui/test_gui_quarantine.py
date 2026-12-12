"""Quarantine page and the typed confirmation dialog (invariant 7)."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

from clipdump.core import quarantine as q
from clipdump.core.batch import BatchOptions, Status, run_batch
from clipdump.core.encoder import EncodeOptions
from clipdump.core.lock import LockError
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.vault import Vault, default_vault_path
from clipdump.core.verify import VerifyOptions
from clipdump.gui import confirm
from clipdump.gui.confirm import TypedConfirmDialog
from clipdump.gui.pages.quarantine import QuarantinePage
from clipdump.gui.session import Session

from .conftest import Shown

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
    root, out = library
    session.set_folders(root, out)
    widget = QuarantinePage(session)
    qtbot.addWidget(widget)
    widget.refresh()
    idle(qtbot, widget)
    return widget


def idle(qtbot: QtBot, page: QuarantinePage) -> None:
    qtbot.waitUntil(lambda: not page.busy, timeout=60_000)
    qtbot.wait(20)
    qtbot.waitUntil(lambda: not page.busy, timeout=60_000)


def replace_both(qtbot: QtBot, page: QuarantinePage, answers: Answers) -> None:
    page.look_for_candidates()
    idle(qtbot, page)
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
    text = confirm.explain(REQUEST)
    assert "2 file(s)" in text and "2.0 MB" in text and "1.5 MB" in text
    purge = q.ConfirmRequest("purge", "purge", 3, 9_000_000, 9_000_000, "Type purge")
    assert "permanently deleted" in confirm.explain(purge)
    assert "cannot be undone" in confirm.explain(purge)


def test_cancelling_the_dialog_returns_nothing(qtbot: QtBot) -> None:
    dialog = TypedConfirmDialog(REQUEST)
    qtbot.addWidget(dialog)
    dialog.answer.setText("replace")
    dialog.reject()
    assert dialog.typed() is None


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


def test_cancelling_the_replace_changes_nothing(
    qtbot: QtBot, page: QuarantinePage, answers: Answers, library: tuple[Path, Path], shown: Shown
) -> None:
    root, _out = library
    original = (root / "Game" / "a.mp4").read_bytes()
    page.look_for_candidates()
    idle(qtbot, page)
    assert page.candidates.rowCount() == 2
    answers.word = None  # the user cancels
    page.replace()
    idle(qtbot, page)
    assert len(answers.requests) == 1
    assert answers.requests[0].files == 2 and answers.requests[0].word == "replace"
    assert (root / "Game" / "a.mp4").read_bytes() == original
    assert q.load_manifest(root / "Game") == []
    assert shown.titles() == ["Nothing was changed"]


def test_a_wrong_word_changes_nothing(
    qtbot: QtBot, page: QuarantinePage, answers: Answers, library: tuple[Path, Path]
) -> None:
    root, _out = library
    page.look_for_candidates()
    idle(qtbot, page)
    answers.word = "yes"
    page.replace()
    idle(qtbot, page)
    assert q.load_manifest(root / "Game") == []


def test_replace_restore_cycle(
    qtbot: QtBot, page: QuarantinePage, answers: Answers, library: tuple[Path, Path], shown: Shown
) -> None:
    root, _out = library
    original = (root / "Game" / "a.mp4").read_bytes()
    replace_both(qtbot, page, answers)
    assert shown.messages == []
    assert "2 of 2 replaced" in page.status.text()
    assert page.held.rowCount() == 2
    assert (root / "Game" / "a.mp4").read_bytes() != original
    assert (q.quarantine_root(root / "Game") / "a.mp4").read_bytes() == original

    page.held.selectRow(0)
    page.restore_selected()
    idle(qtbot, page)
    assert page.held.rowCount() == 1
    page.restore_all()
    idle(qtbot, page)
    assert page.held.rowCount() == 0
    assert (root / "Game" / "a.mp4").read_bytes() == original


def age_manifest(root: Path, days: int) -> None:
    """Pretend every replacement happened `days` ago."""
    path = q.quarantine_root(root / "Game") / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    when = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    for entry in data["entries"]:
        entry["replaced_at"] = when
    path.write_text(json.dumps(data), encoding="utf-8")


def test_setting_a_retention_asks_before_the_purge_it_causes(
    qtbot: QtBot, page: QuarantinePage, answers: Answers, library: tuple[Path, Path]
) -> None:
    root, out = library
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
    assert "Retention not changed" in page.status.text()
    assert "nothing was purged" in page.status.text()

    answers.word = "purge"
    page.retention_on.setChecked(True)
    page.retention_days.setValue(5)
    page.apply_retention()
    idle(qtbot, page)
    assert not (q.quarantine_root(root / "Game") / "a.mp4").exists()
    assert page.held.rowCount() == 0
    assert q.load_retention(out) == 5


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
    assert page.held.rowCount() == 2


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


def test_replace_is_refused_while_another_run_uses_the_folder(
    qtbot: QtBot,
    page: QuarantinePage,
    answers: Answers,
    library: tuple[Path, Path],
    shown: Shown,
    held_elsewhere: Held,
) -> None:
    root, out = library
    page.look_for_candidates()
    idle(qtbot, page)
    answers.word = "replace"
    with held_elsewhere(out, "compress"):
        page.replace()
        idle(qtbot, page)
    assert [type(e) for e in shown.errors] == [LockError]
    assert answers.requests == []  # refused before asking
    assert q.load_manifest(root / "Game") == []
    assert (out / "Game" / "a.mp4").is_file()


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
    session.set_folders(tmp_path / "lib", tmp_path / "out")
    widget = QuarantinePage(session)
    qtbot.addWidget(widget)
    widget.refresh()
    idle(qtbot, widget)
    assert "no source folders are recorded" in widget.where.text().lower()
    assert not widget.restore_all_button.isEnabled()
