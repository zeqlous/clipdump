"""The one place clipdump starts ffmpeg/ffprobe processes.

Why a helper: on Windows a console program (ffmpeg, ffprobe) started from a process that has
no console of its own, such as `clipdump-gui.exe`, gets a brand-new console window. Without
the CREATE_NO_WINDOW flag that window flashes open and shut for every probe, so a scan of 200
clips flickers 200 times and is slower for it. From a terminal (the CLI) the child shares the
existing console and there is nothing to hide, so the flag is only added when there is no
console: the CLI starts processes exactly as before, and its Ctrl+C handling (encoder.py's own
process group) does not change.

`run_process` and `start_process` take the same arguments as `subprocess.run` /
`subprocess.Popen`; any `creationflags` passed in are kept and combined with the extra flag.
A test (`tests/test_proc.py`) checks that no other module in clipdump calls subprocess directly.
"""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

# Both attributes only exist on Windows, hence getattr with 0 (no flag) elsewhere.
CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_PROCESS_GROUP: int = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def has_console() -> bool:
    """True if this process is attached to a console (always True off Windows).

    `GetConsoleProcessList` counts the processes sharing our console and returns 0 when there
    is none, which is how a GUI-subsystem executable (pythonw, clipdump-gui.exe) starts. It is
    used rather than `GetConsoleWindow` because a console can exist without a visible window
    (a hidden or pseudo console); children then share it and no window flashes, so nothing
    needs hiding. Asked on every call because a process can attach or detach a console while
    it runs; the call costs microseconds.
    """
    if sys.platform != "win32":
        return True
    import ctypes

    ids = (ctypes.c_uint32 * 1)()
    return ctypes.windll.kernel32.GetConsoleProcessList(ids, 1) > 0


def creation_flags(extra: int = 0) -> int:
    """`extra`, plus CREATE_NO_WINDOW when this process has no console."""
    return extra if has_console() else extra | CREATE_NO_WINDOW


def own_dll_folder() -> str:
    """The folder of ours that Windows searches for DLLs, also for the programs we start ("" if
    there is none: only a PyInstaller exe has one)."""
    if sys.platform != "win32":
        return ""
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    ctypes.windll.kernel32.GetDllDirectoryW(len(buffer), buffer)
    return buffer.value


def keep_own_dlls_private() -> None:
    """Call once when the app starts. The exe's loader tells Windows to look for DLLs in the exe's
    own folder first, and a started program inherits that: ffmpeg and the graphics driver it loads
    would get our copies of common DLLs instead of the ones they were made for."""
    if sys.platform == "win32" and own_dll_folder():
        import ctypes

        ctypes.windll.kernel32.SetDllDirectoryW(None)


def stop_tree(proc: subprocess.Popen[str]) -> None:
    """On Windows, end a process and everything it started.

    The ffmpeg.exe that Chocolatey puts on PATH is a small launcher that runs the real ffmpeg as
    its child. Windows does not end children along with their parent, so stopping only the
    launcher would leave ffmpeg writing to the partial, and us waiting for its output forever.
    """
    if sys.platform != "win32":
        return
    taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
    with suppress(OSError, subprocess.TimeoutExpired):  # the caller still ends `proc` itself
        subprocess.run(
            [str(taskkill), "/T", "/F", "/PID", str(proc.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            creationflags=creation_flags(),
        )


def run_process(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """`subprocess.run`, without a console window flashing up from a GUI, and with a `timeout`
    that also holds for what the program started.

    `subprocess.run` ends only the program itself and then waits for its output to close. If that
    program is a launcher (`stop_tree`), the real ffprobe keeps the output open and runs on.
    """
    kwargs["creationflags"] = creation_flags(kwargs.get("creationflags", 0))
    timeout: float | None = kwargs.pop("timeout", None)
    if timeout is None:
        return subprocess.run(cmd, **kwargs)
    if kwargs.pop("capture_output", False):
        kwargs |= {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    check: bool = kwargs.pop("check", False)
    proc: subprocess.Popen[str] = subprocess.Popen(cmd, **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:  # the time is up, or Ctrl+C
        stop_tree(proc)
        proc.kill()
        with suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=5)
        raise
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def start_process(cmd: list[str], **kwargs: Any) -> subprocess.Popen[str]:
    """`subprocess.Popen`, without a console window flashing up from a GUI."""
    kwargs["creationflags"] = creation_flags(kwargs.get("creationflags", 0))
    return subprocess.Popen(cmd, **kwargs)
