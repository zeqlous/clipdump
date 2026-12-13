"""The guard in conftest.py: a test that reaches a real modal dialog fails, wherever it happens.

The guard's own failures are expected here, so each test takes them off the list the
`no_real_modal` fixture checks at the end (`attempts`).
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox
from pytestqt.qtbot import QtBot

from clipdump.gui import confirm, dialogs, folder_dialogs
from clipdump.gui.tasks import ConfirmBridge, Task

from .conftest import RealModalOpened, Shown


def test_exec_of_a_real_dialog_raises_and_names_it(no_real_modal: list[str]) -> None:
    box = QMessageBox()
    box.setWindowTitle("Delete everything")
    with pytest.raises(RealModalOpened, match="Delete everything"):
        box.exec()
    assert len(no_real_modal) == 1
    no_real_modal.clear()


def test_static_pickers_raise(no_real_modal: list[str]) -> None:
    with pytest.raises(RealModalOpened, match=r"QFileDialog\.getExistingDirectory"):
        QFileDialog.getExistingDirectory(None, "Pick")
    with pytest.raises(RealModalOpened, match=r"QMessageBox\.question"):
        QMessageBox.question(None, "Sure?", "Really?")
    no_real_modal.clear()


def test_every_entry_point_of_the_app_is_stubbed(qtbot: QtBot, shown: Shown) -> None:
    """None of the app's own dialog functions opens anything: they record and cancel."""
    assert dialogs.ask_folder(None, "x") is None
    assert dialogs.ask_open_clips(None, None, many=True) == []  # type: ignore[arg-type]
    assert folder_dialogs.ask_interrupted(None, None) is folder_dialogs.Interrupted.LATER  # type: ignore[arg-type]
    assert confirm.ask_typed_confirmation(None, None) is None  # type: ignore[arg-type]
    assert dialogs.ask_yes_no(None, "t", "q") is False
    dialogs.show_info(None, "t", "m")
    assert [name for name, _ in shown.calls] == [
        "ask_folder",
        "ask_open_clips",
        "ask_interrupted",
        "ask_typed_confirmation",
    ]
    assert shown.titles() == ["t", "t"]


class _Opener(QObject):
    """Opens a real dialog from inside a Qt slot, like a page would."""

    go = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.go.connect(self._open)

    @Slot()
    def _open(self) -> None:
        QDialog().exec()


def test_a_slot_that_swallows_nothing_still_leaves_a_record(
    qtbot: QtBot, no_real_modal: list[str]
) -> None:
    """The exception in a slot is only printed by Qt; the record is what fails the test."""
    opener = _Opener()
    with qtbot.captureExceptions() as caught:
        opener.go.emit()
        QTimer.singleShot(0, opener.go.emit)
        qtbot.wait(50)
    assert len(caught) == 2
    assert len(no_real_modal) == 2
    no_real_modal.clear()


def test_a_dialog_from_the_bridge_is_recorded(qtbot: QtBot, no_real_modal: list[str]) -> None:
    """A worker asks through ConfirmBridge; the UI thread reaches a real modal and fails."""

    def show(_request: object) -> str | None:
        QDialog().exec()
        return "replace"

    bridge = ConfirmBridge(show)
    task = Task(lambda _token, _report: bridge.ask(None))  # type: ignore[arg-type]
    with qtbot.captureExceptions() as caught, qtbot.waitSignal(task.ended, timeout=10_000):
        task.start()
    task.wait()
    assert len(caught) <= 1  # pytest-qt may or may not see a slot called across threads
    assert len(no_real_modal) == 1
    no_real_modal.clear()
