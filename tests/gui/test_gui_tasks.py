"""Background tasks and the confirmation bridge."""

from __future__ import annotations

import threading

from pytestqt.qtbot import QtBot

from clipdump.core.cancel import CancelToken
from clipdump.core.quarantine import ConfirmRequest
from clipdump.gui.tasks import ConfirmBridge, Report, Task

REQUEST = ConfirmRequest("replace", "replace", 2, 3000, 1000, "Type 'replace': ")


def test_task_runs_off_the_ui_thread_and_reports(qtbot: QtBot) -> None:
    seen: dict[str, object] = {}

    def work(_token: CancelToken, report: Report) -> int:
        seen["thread"] = threading.current_thread()
        report("halfway")
        return 42

    task = Task(work)
    progress: list[object] = []
    task.progress.connect(progress.append)
    with qtbot.waitSignal(task.succeeded) as done:
        task.start()
    task.wait()
    assert done.args == [42]
    assert progress == ["halfway"]
    assert seen["thread"] is not threading.main_thread()


def test_task_failure_is_a_signal_not_a_crash(qtbot: QtBot) -> None:
    def work(_token: CancelToken, _report: Report) -> None:
        raise ValueError("bad input")

    task = Task(work)
    with qtbot.waitSignal(task.failed) as failed:
        task.start()
    task.wait()
    assert failed.args is not None and isinstance(failed.args[0], ValueError)


def test_cancel_reaches_the_work_through_its_token(qtbot: QtBot) -> None:
    started = threading.Event()

    def work(token: CancelToken, _report: Report) -> None:
        started.set()
        while True:
            token.raise_if_cancelled()
            token.wait(0.05)

    task = Task(work)
    with qtbot.waitSignal(task.cancelled, timeout=5000):
        task.start()
        assert started.wait(5)
        task.cancel()
    task.wait()


def test_work_that_returns_after_a_cancel_reports_its_result(qtbot: QtBot) -> None:
    """A cancelled compress run returns what it finished; the UI must get that."""

    def work(token: CancelToken, _report: Report) -> str:
        token.cancel()
        return "partial result"

    task = Task(work)
    with qtbot.waitSignal(task.succeeded) as done:
        task.start()
    task.wait()
    assert done.args == ["partial result"]


def test_confirm_bridge_asks_on_the_ui_thread_and_returns_the_answer(qtbot: QtBot) -> None:
    asked_on: list[threading.Thread] = []

    def show(request: ConfirmRequest) -> str | None:
        asked_on.append(threading.current_thread())
        return request.word

    bridge = ConfirmBridge(show)

    def work(_token: CancelToken, _report: Report) -> str | None:
        return bridge.ask(REQUEST)

    task = Task(work)
    with qtbot.waitSignal(task.succeeded) as done:
        task.start()
    task.wait()
    assert done.args == ["replace"]
    assert asked_on == [threading.main_thread()]
