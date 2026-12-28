"""One window per profile: starting the app again brings the running window forward, and hands it
the clips the second start was given (a clip dropped on the desktop shortcut).

Two parts. A lock file decides who is first: asking "does somebody answer?" alone would let two
quick double-clicks both hear nothing and both open. Then the later start talks to the first one
through a local socket (a named pipe on Windows), which only this Windows user may open.

If the first one never answers, the later start opens a window after all. That is safe: the core
locks the output folder for every run, so two windows cannot damage anything.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

PATIENCE = 10.0  # seconds to wait for the first window: it may still be starting, or closing
ANSWER = b"ok\n"


class OneWindow(QObject):
    asked = Signal(object)  # the app was started again: the clips it was given (maybe none)

    def __init__(self, lock_path: Path) -> None:
        super().__init__()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = QLockFile(str(lock_path))
        self._lock.setStaleLockTime(0)  # only stale if the program that holds it is gone
        # The name follows from the lock's path, so it is this user's and this profile's.
        digest = hashlib.sha256(str(lock_path).casefold().encode()).hexdigest()
        self._name = f"clipdump-{digest[:24]}"
        self._server: QLocalServer | None = None
        self._callers: list[QLocalSocket] = []  # later starts that are connected right now

    def is_first(self, clips: Sequence[Path] = (), patience: float = PATIENCE) -> bool:
        """True: open a window. False: another one is open and has been given `clips`."""
        until = time.monotonic() + patience
        while not self._claim():
            if self._hand_over(clips, until):
                return False
            if time.monotonic() >= until:
                return True
            time.sleep(0.05)  # it is about to listen, or about to be gone
        return True

    def release(self) -> None:
        for caller in self._callers:
            caller.abort()
        if self._server is not None:
            self._server.close()
        self._lock.unlock()

    def _claim(self) -> bool:
        if not self._lock.tryLock(0):
            return False
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._connected)
        self._server.listen(self._name)  # if this fails, a second start opens a second window
        return True

    # --- The later start ---

    def _hand_over(self, clips: Sequence[Path], until: float) -> bool:
        """Whether the first window took the clips."""

        def left() -> int:
            return max(round((until - time.monotonic()) * 1000), 1)

        socket = QLocalSocket()
        socket.connectToServer(self._name)
        if not socket.waitForConnected(left()):
            return False
        _let_others_come_forward()
        socket.write(json.dumps([str(clip) for clip in clips]).encode() + b"\n")
        socket.flush()
        while not socket.canReadLine():
            if not socket.waitForReadyRead(left()):
                return False  # it closed, or it does not answer
        return bytes(socket.readLine().data()) == ANSWER

    # --- The first window ---

    def _connected(self) -> None:
        while self._server is not None and self._server.hasPendingConnections():
            # Kept in a list and read by one slot, not by a function per socket: those outlived the
            # sockets, and the app crashed when it closed.
            self._callers = [c for c in self._callers if c.isValid()]
            self._callers.append(self._server.nextPendingConnection())
            self._callers[-1].readyRead.connect(self._read)
            self._read()  # it may have arrived before anyone listened

    def _read(self) -> None:
        for caller in list(self._callers):
            if caller.canReadLine():
                self._take(caller)

    def _take(self, socket: QLocalSocket) -> None:
        try:
            names = json.loads(bytes(socket.readLine().data()))
            clips = tuple(Path(str(name)) for name in names)
        except (ValueError, TypeError):
            return  # not from this app
        socket.write(ANSWER)
        socket.flush()
        self.asked.emit(clips)


def _let_others_come_forward() -> None:
    """Windows only lets the program the user just started take the front. This start passes that
    right on; without it the first window would only blink in the taskbar."""
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(ctypes.c_uint32(0xFFFFFFFF))  # any program
