"""Running core work off the UI thread.

A `Task` runs one function on a QThread and reports back through Qt signals, which Qt
delivers on the UI thread (signals emitted from another thread are queued). The function gets
two things: the task's `CancelToken`, to pass on to the core, and `report`, to send progress
payloads to the UI. Nothing here knows about clips or ffmpeg.

`ConfirmBridge` lets core code running on a worker thread ask the user something through a
modal dialog, which must be shown on the UI thread: the worker blocks until the user answers.
"""

from __future__ import annotations

import traceback
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot

from clipdump.core.cancel import Cancelled, CancelToken
from clipdump.core.quarantine import ConfirmRequest

Report = Callable[[object], None]
Work = Callable[[CancelToken, Report], Any]


class Task(QThread):
    """Runs `work(token, report)` on its own thread. Exactly one of `succeeded` (it
    returned), `failed` (it raised) or `cancelled` (it raised Cancelled) is emitted at the
    end, then `ended`."""

    progress = Signal(object)  # whatever the work passes to `report`
    succeeded = Signal(object)  # the work's return value
    failed = Signal(object)  # the exception it raised
    cancelled = Signal()
    ended = Signal()

    def __init__(self, work: Work, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._work = work
        self.token = CancelToken()

    def cancel(self) -> None:
        """Ask the work to stop. ffmpeg is stopped and partials removed (see core.cancel)."""
        self.token.cancel()

    def run(self) -> None:  # runs on the worker thread
        try:
            result = self._work(self.token, self.progress.emit)
        except Cancelled:
            self.cancelled.emit()
        except KeyboardInterrupt:  # not expected off the main thread; treat as a cancel
            self.cancelled.emit()
        except Exception as exc:  # shown to the user as a dialog, never a crash
            # The traceback's frames hold the worker's local variables (open files, Qt
            # objects). Drop them, keep the lines: the UI only needs the text.
            traceback.clear_frames(exc.__traceback__)
            self.failed.emit(exc)
        else:
            # Work that returns has a result worth showing, even after a cancel: a cancelled
            # compress run returns what it finished (BatchResult.interrupted).
            self.succeeded.emit(result)
        finally:
            self.ended.emit()


class ConfirmBridge(QObject):
    """Shows a confirmation on the UI thread for core code running on a worker thread.

    `ask` is a `quarantine.Confirm` callback: the worker calls it, the UI thread runs
    `show(request)` (a modal dialog), and the worker gets the typed answer back. Must be
    created on the UI thread.
    """

    _requested = Signal(object)

    def __init__(self, show: Callable[[ConfirmRequest], str | None]) -> None:
        super().__init__()
        self._show = show
        self._answer: str | None = None
        # Blocking: the worker waits right here until the dialog has been answered.
        self._requested.connect(self._on_request, Qt.ConnectionType.BlockingQueuedConnection)

    def ask(self, request: ConfirmRequest) -> str | None:
        """Called on the worker thread."""
        self._answer = None
        self._requested.emit(request)
        return self._answer

    @Slot(object)
    def _on_request(self, request: ConfirmRequest) -> None:  # runs on the UI thread
        self._answer = self._show(request)
