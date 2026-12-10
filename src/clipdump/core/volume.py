"""How precisely a volume stores file times.

The resume check compares an output's mtime with its source's. NTFS keeps them exactly (to
100 ns), but FAT and exFAT round, so an output on such a drive needs some slack.
"""

from __future__ import annotations

import sys
from pathlib import Path

_COARSE_FILESYSTEMS = frozenset({"FAT", "FAT32", "EXFAT"})
FAT_TOLERANCE_NS = 2_000_000_000  # FAT32's write-time granularity (exFAT's is finer)


def tolerance_for_filesystem(name: str | None) -> int:
    """Allowed mtime difference. Unknown filesystems get none: a wrong "conflict" is harmless,
    a wrong "already done" is not."""
    if name is not None and name.upper() in _COARSE_FILESYSTEMS:
        return FAT_TOLERANCE_NS
    return 0


def filesystem_name(path: Path) -> str | None:
    """The name Windows reports for the volume holding `path` ("NTFS", "exFAT", ...).

    None if it cannot be determined, including on other operating systems.
    """
    if sys.platform != "win32":
        return None
    import ctypes

    kernel32 = ctypes.windll.kernel32
    # The volume's mount point, which is not always a drive letter (mounted folders, UNC).
    root = ctypes.create_unicode_buffer(32768)
    if not kernel32.GetVolumePathNameW(str(path.resolve()), root, len(root)):
        return None
    name = ctypes.create_unicode_buffer(261)
    if not kernel32.GetVolumeInformationW(root.value, None, 0, None, None, None, name, len(name)):
        return None
    return name.value


def timestamp_tolerance_ns(path: Path) -> int:
    return tolerance_for_filesystem(filesystem_name(path))
