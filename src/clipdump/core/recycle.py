"""The Windows Recycle Bin, through the shell API (no dependency).

Windows deletes for good, without saying so, when a volume has no Recycle Bin and it was told not
to ask. So `bin_problem` looks first, and `send_to_bin` also asks Windows to warn before it would
destroy a file, in case the look was wrong.
"""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path

_DRIVE_FIXED = 3
_FO_DELETE = 3
_FOF_SILENT = 0x4
_FOF_NOCONFIRMATION = 0x10
_FOF_ALLOWUNDO = 0x40  # to the Recycle Bin
_FOF_NOERRORUI = 0x400
_FOF_WANTNUKEWARNING = 0x4000  # show a warning if it would be destroyed instead
_EXPLORER = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume"
_POLICY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"

NO_BIN = "its drive has no Recycle Bin"


def bin_problem(path: Path, size: int) -> str:
    """Why deleting `path` (of `size` bytes) would not put it in the Recycle Bin, or "" if it
    would. When unsure it says there is none: then the user is asked."""
    if sys.platform != "win32":
        return NO_BIN
    import winreg

    anchor = Path(path).resolve().anchor
    if not anchor.endswith("\\"):
        anchor += "\\"
    kernel32 = ctypes.windll.kernel32
    if kernel32.GetDriveTypeW(anchor) != _DRIVE_FIXED:  # network, USB stick, RAM disk
        return NO_BIN
    if _policy_forbids(winreg):
        return "the Recycle Bin is switched off on this computer"
    volume = ctypes.create_unicode_buffer(64)
    if not kernel32.GetVolumeNameForVolumeMountPointW(anchor, volume, len(volume)):
        return NO_BIN
    guid = volume.value[volume.value.find("{") : volume.value.find("}") + 1]
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{_EXPLORER}\{guid}") as key:
            if _value(winreg, key, "NukeOnDelete"):
                return "the Recycle Bin is switched off for its drive"
            megabytes = _value(winreg, key, "MaxCapacity")
    except OSError:
        return ""  # never configured: Windows' default, a bin that is on
    if megabytes is not None and size > megabytes * 1024 * 1024:
        return "it is too large for the Recycle Bin of its drive"
    return ""


def _value(winreg: object, key: object, name: str) -> int | None:
    try:
        return int(winreg.QueryValueEx(key, name)[0])  # type: ignore[attr-defined]
    except OSError:
        return None


def _policy_forbids(winreg: object) -> bool:
    for hive in ("HKEY_CURRENT_USER", "HKEY_LOCAL_MACHINE"):
        try:
            with winreg.OpenKey(getattr(winreg, hive), _POLICY) as key:  # type: ignore[attr-defined]
                if _value(winreg, key, "NoRecycleFiles"):
                    return True
        except OSError:
            continue
    return False


class _FileOperation(ctypes.Structure):
    """SHFILEOPSTRUCTW (64-bit Windows packs it normally)."""

    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_void_p),
        ("pTo", ctypes.c_void_p),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", ctypes.c_int),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


def send_to_bin(path: Path) -> None:
    """Move one file to the Recycle Bin. Call `bin_problem` first. Raises OSError."""
    if sys.platform != "win32":
        raise OSError(NO_BIN)
    full = str(Path(path).resolve())
    # A list of names, each ended by a null, then one more null: the buffer adds the last.
    names = ctypes.create_unicode_buffer(full + "\0")
    flags = (
        _FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI | _FOF_WANTNUKEWARNING
    )
    operation = _FileOperation(
        wFunc=_FO_DELETE, pFrom=ctypes.cast(names, ctypes.c_void_p), fFlags=flags
    )
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    if code != 0:
        raise OSError(f"Windows could not move it to the Recycle Bin (error {code:#x})")
    if operation.fAnyOperationsAborted or Path(full).exists():
        raise OSError("it was not moved to the Recycle Bin")
