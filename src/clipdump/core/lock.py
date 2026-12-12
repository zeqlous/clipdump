"""One clipdump run at a time per folder.

Two runs sharing an output folder (two terminals, or the app next to a terminal) could write
the same partial file, or each save its own copy of the quarantine manifest and lose the
other's entries. So every command that changes an output folder holds
`<out>/.clipdump/clipdump.lock` while it works, and the code that moves or deletes originals
also holds one in the quarantine folder (two output folders can belong to one library).

The file existing means nothing by itself. What counts is an operating-system lock on one byte
of it, which Windows drops when the process ends, however it ends. A file left by a crashed run
is therefore stale by definition and the next run simply takes it over. Deciding from the PID
in the file instead would be a guess (Windows reuses PIDs), and deleting a "stale" file is a
race between two runs that both found it. The PID is there for the error message.

A lock belongs to one thread: the same thread may take it again (a command holds it around its
retention purge and the batch, which takes it as well), another thread of the app may not.
"""

from __future__ import annotations

import json
import os
import platform
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from clipdump.core.vault import VAULT_DIRNAME, path_key

LOCK_FILENAME = "clipdump.lock"
# The locked byte lies far past the text: Windows also blocks *reading* a locked byte, and a
# refused run must be able to read who holds the lock.
_LOCK_BYTE = 1 << 30


class LockError(Exception):
    """Another run is using the folder (or it cannot be locked). Nothing was changed."""


@dataclass(slots=True)
class _Held:
    fd: int
    thread: int
    action: str
    depth: int = 1


# The locks this process holds, by path key. `_guard` protects the dictionary.
_held: dict[str, _Held] = {}
_guard = threading.Lock()


if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except PermissionError:
            return False  # someone else holds it
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def lock_path(out_dir: Path | str) -> Path:
    return Path(out_dir) / VAULT_DIRNAME / LOCK_FILENAME


@contextmanager
def output_lock(out_dir: Path | str, action: str) -> Iterator[None]:
    """Hold an output folder's lock during the block. Raises LockError at once (never waits)
    if another run holds it. `action` (such as "compress") is what that run will be told."""
    with folder_lock(lock_path(out_dir), Path(out_dir), action):
        yield


@contextmanager
def folder_lock(path: Path, folder: Path, action: str) -> Iterator[None]:
    """Hold the lock file `path` during the block; `folder` is what messages call it."""
    key = path_key(path)
    _acquire(key, path, Path(folder).resolve(), action)
    try:
        yield
    finally:
        _release(key)


def _acquire(key: str, path: Path, folder: Path, action: str) -> None:
    with _guard:
        held = _held.get(key)
        if held is not None:
            if held.thread == threading.get_ident():
                held.depth += 1
                return
            raise LockError(
                f"clipdump is already working on {folder} in this window ({held.action}). "
                "Wait for it to finish or cancel it, then try again. Nothing was changed."
            )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            raise LockError(
                f"could not create the lock file {path} ({exc}). Nothing was changed."
            ) from exc
        try:
            if not _try_lock(fd):
                raise LockError(
                    f"another clipdump run is using {folder}{_owner(path)}. "
                    "Wait for it to finish or stop it, then try again. Nothing was changed."
                )
            _write_owner(fd, action)
        except OSError as exc:
            os.close(fd)  # also drops the lock
            raise LockError(f"could not lock {path} ({exc}). Nothing was changed.") from exc
        except BaseException:
            os.close(fd)
            raise
        _held[key] = _Held(fd, threading.get_ident(), action)


def _release(key: str) -> None:
    with _guard:
        held = _held[key]
        held.depth -= 1
        if held.depth:
            return
        del _held[key]
        try:
            # Emptied but not deleted: another run may have it open already, and two runs
            # must never end up locking two different files under one name.
            os.ftruncate(held.fd, 0)
            _unlock(held.fd)
        except OSError:
            pass  # closing the file drops the lock anyway
        finally:
            os.close(held.fd)


def _write_owner(fd: int, action: str) -> None:
    owner = {
        "pid": os.getpid(),
        "computer": platform.node(),  # the folder may be on a network drive
        "action": action,
        "since": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, json.dumps(owner).encode("utf-8"))


def _owner(path: Path) -> str:
    """` (compress, PID 1234 on DESKTOP, since 14:03)`, or nothing if it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        since = datetime.fromisoformat(data["since"]).astimezone().strftime("%Y-%m-%d %H:%M")
        return f" ({data['action']}, PID {data['pid']} on {data['computer']}, since {since})"
    except (OSError, ValueError, KeyError, TypeError):
        return ""
