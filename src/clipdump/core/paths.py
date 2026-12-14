"""Names and small path helpers shared by the rest of the core. Imports nothing from clipdump,
so every other module can use it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# clipdump's own folder inside an output folder (vault, source list, lock, journal).
VAULT_DIRNAME = ".clipdump"
# Replaced originals, inside each game folder (see quarantine.py). Never scanned or compressed.
QUARANTINE_DIRNAME = ".clipdump-quarantine"

VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm", ".flv", ".ts", ".wmv"}
)
# Containers we keep as-is. Anything else (avi, flv, ...) is written as .mkv, which can
# hold HEVC plus any number of audio tracks with their metadata.
KEEP_CONTAINERS = frozenset({".mp4", ".mkv", ".mov", ".m4v"})

# Where a recorder keeps unfinished footage, beside the finished clips: Radeon ReLive's buffer for
# instant replay. (NVIDIA's lies in the Windows temp folder, under no name that is known here.)
RECORDER_DIRS = frozenset({"replay_cache"})
# Windows system folders that can appear at the root of a drive, and clipdump's own folders.
SYSTEM_DIRS = frozenset(
    {"$recycle.bin", "system volume information", QUARANTINE_DIRNAME, VAULT_DIRNAME}
)
# Never looked into when finding games and clips.
SKIP_DIRS = SYSTEM_DIRS | RECORDER_DIRS


def path_key(path: Path | str) -> str:
    """Absolute, case-normalised path text. Windows paths are case-insensitive, so `normcase`
    makes `D:\\Clips\\A.mp4` and `d:\\clips\\a.mp4` the same key (it is a no-op elsewhere)."""
    return os.path.normcase(str(Path(path).resolve()))


def is_video(name: str) -> bool:
    return Path(name).suffix.lower() in VIDEO_EXTENSIONS


def output_suffix(suffix: str) -> str:
    """The extension of a clip's compressed copy: lowercase, .mkv for containers we don't keep."""
    lower = suffix.lower()
    return lower if lower in KEEP_CONTAINERS else ".mkv"


def output_filename(name: str) -> str:
    """`Clip.AVI` -> `Clip.mkv`: what the compressed copy of a clip is called."""
    return str(Path(name).with_suffix(output_suffix(Path(name).suffix)))


def write_json_atomically(path: Path, data: dict[str, Any]) -> None:
    """Write to a temp file, flush it to disk, then swap it in: a crash leaves either the
    old file or the new one, never half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
