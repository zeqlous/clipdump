"""What every page has in common: the shared session, and running one background task at a
time with errors shown as dialogs."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QLabel, QWidget

from clipdump.gui import dialogs
from clipdump.gui.session import Session
from clipdump.gui.tasks import Task, Work


class Page(QWidget):
    busy_changed = Signal(bool)

    title = ""

    def __init__(self, session: Session) -> None:
        super().__init__()
        self.session = session
        self.task: Task | None = None
        # The last finished task, kept until the next one starts. Tasks have no Qt parent:
        # Python owns them, so the page never deletes a thread object that Python still
        # references (that crashed on teardown), and a task is never freed inside the slot
        # its own `ended` signal is running.
        self._last_task: Task | None = None
        self._lookups: list[Task] = []

    @property
    def busy(self) -> bool:
        return self.task is not None

    def start(
        self,
        work: Work,
        on_success: Callable[[object], None],
        *,
        on_progress: Callable[[object], None] | None = None,
        on_cancelled: Callable[[], None] | None = None,
        on_failed: Callable[[BaseException], None] | None = None,
    ) -> Task | None:
        """Run `work` in the background. Returns None (and does nothing) if a task is
        already running on this page."""
        if self.task is not None:
            return None
        task = Task(work)  # no Qt parent on purpose (see __init__)
        if on_progress is not None:
            task.progress.connect(on_progress)
        task.succeeded.connect(on_success)
        task.failed.connect(on_failed or self.show_error)
        if on_cancelled is not None:
            task.cancelled.connect(on_cancelled)
        task.ended.connect(self._task_ended)
        self.task = task
        self.busy_changed.emit(True)
        task.start()
        return task

    def cancel_task(self) -> None:
        if self.task is not None:
            self.task.cancel()

    def _task_ended(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.wait()  # `ended` is the last thing run() does; this returns at once
        self._last_task = task
        self.busy_changed.emit(False)

    def lookup(
        self,
        work: Work,
        on_success: Callable[[object], None],
        *,
        on_failed: Callable[[BaseException], None] | None = None,
    ) -> Task:
        """Run a short, read-only lookup (probe a clip, find a keyframe, test encoders) in the
        background. Unlike `start`, several may run at once and alongside the main task; the
        page keeps them until they end, and `shutdown` waits for them."""
        task = Task(work)
        task.succeeded.connect(on_success)
        task.failed.connect(on_failed or self.show_error)
        task.ended.connect(lambda: self._lookup_ended(task))
        self._lookups.append(task)
        task.start()
        return task

    def _lookup_ended(self, task: Task) -> None:
        task.wait()
        # Dropped on the next lookup's end, never inside the slot of its own signal.
        self._lookups = [t for t in self._lookups if t is task or t.isRunning()]

    def shutdown(self) -> None:
        """Cancel and wait for the running tasks (the app is closing)."""
        for task in [self.task, *self._lookups]:
            if task is not None:
                task.cancel()
                task.wait()

    def show_error(self, exc: object) -> None:
        if isinstance(exc, BaseException):
            dialogs.show_error(self, exc)

    def refresh(self) -> None:
        """Called when the page is shown. Default: nothing."""


def heading(text: str) -> QLabel:
    label = QLabel(text)
    font = label.font()
    font.setPointSizeF(font.pointSizeF() * 1.4)
    font.setBold(True)
    label.setFont(font)
    return label


def hint(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
    return label
