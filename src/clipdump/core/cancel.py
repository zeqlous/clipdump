"""Cancelling long work from another thread (a GUI's Cancel button).

The CLI stops work with Ctrl+C, which raises KeyboardInterrupt in the main thread. A GUI runs
the work in a worker thread, where no KeyboardInterrupt arrives, so it hands the core a
`CancelToken` instead and calls `cancel()` from the UI thread.

What cancelling does, and why it gives the same guarantees as Ctrl+C:
- Every ffmpeg/ffprobe process started with a token is watched by a helper thread
  (`stop_on_cancel`). When the token is cancelled, the helper stops the process at once,
  even if ffmpeg is in a quiet stretch that prints no progress.
- The code that was waiting for the process then raises `Cancelled`. Like KeyboardInterrupt,
  it derives from BaseException, so it passes through every `except Exception` (one failed
  file never stops a batch, but a cancel does) and runs every `except BaseException` cleanup
  that removes partial files.
- Between steps (before each file, at each stage) the core calls `raise_if_cancelled`, so a
  cancel between two processes is noticed too.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from clipdump.core.proc import run_process

# How often the watcher thread looks at the token. Short enough to feel instant.
_POLL_SECONDS = 0.1


class Cancelled(BaseException):
    """The work was cancelled through a CancelToken. Partial outputs have been removed."""


class CancelToken:
    """A thread-safe "please stop" flag. Create one per run; cancelling cannot be undone."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: float) -> bool:
        """Block up to `timeout` seconds; True as soon as the token is cancelled."""
        return self._event.wait(timeout)

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise Cancelled("cancelled")


def check(token: CancelToken | None) -> None:
    """`token.raise_if_cancelled()`, for code where the token is optional."""
    if token is not None:
        token.raise_if_cancelled()


def stop_process(proc: subprocess.Popen[str]) -> None:
    """End a process and everything it started; force it if that takes more than 5 seconds."""
    if proc.poll() is None:
        _stop_children(proc)
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _stop_children(proc: subprocess.Popen[str]) -> None:
    """On Windows, end the whole process tree under `proc`.

    The ffmpeg.exe that Chocolatey puts on PATH is a small launcher that runs the real ffmpeg as
    its child. Windows does not end children along with their parent, so stopping only the
    launcher would leave ffmpeg writing to the partial, and us waiting for its output forever.
    """
    if sys.platform != "win32":
        return
    taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
    with suppress(OSError, subprocess.TimeoutExpired):  # `terminate` still follows
        run_process(
            [str(taskkill), "/T", "/F", "/PID", str(proc.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )


@contextmanager
def stop_on_cancel(proc: subprocess.Popen[str], token: CancelToken | None) -> Iterator[None]:
    """While the block runs, stop `proc` as soon as `token` is cancelled.

    On leaving the block, raises Cancelled if the token was cancelled (even if the process
    happened to finish anyway): the caller then cleans up exactly as for Ctrl+C.
    """
    if token is None:
        yield
        return
    finished = threading.Event()

    def watch() -> None:
        while not finished.is_set():
            if token.wait(_POLL_SECONDS):
                stop_process(proc)
                return

    watcher = threading.Thread(target=watch, name="clipdump-cancel-watch", daemon=True)
    watcher.start()
    try:
        yield
    except Exception as exc:
        # A process stopped mid-way usually makes the caller fail too (bad exit code,
        # truncated output). Report what really happened: the user cancelled.
        if token.cancelled:
            raise Cancelled("cancelled") from exc
        raise
    finally:
        finished.set()
        watcher.join()
    token.raise_if_cancelled()
