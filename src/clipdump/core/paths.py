"""Names and small path helpers shared by the rest of the core. Imports nothing from clipdump,
so every other module can use it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Collection, Iterator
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


def is_link(path: Path | str) -> bool:
    """Is this folder or file only a link to another one (a junction or a symbolic link)?"""
    return os.path.islink(path) or os.path.isjunction(path)


def walk_videos(
    root: Path, *, exclude: Collection[Path] = (), links: list[Path] | None = None
) -> Iterator[tuple[Path, list[str]]]:
    """(folder, names of its videos) for `root` and every folder below it, sorted by name, without
    `SKIP_DIRS` and the folders in `exclude` (resolved paths).

    The only way to walk source folders, because it never follows a link. `os.walk` goes into
    junctions: a clip would be found once more under every link to it, and links that point to a
    folder above never end. `root` itself may be a link, since the user chose it. The links that
    were passed over are added to `links`: folders, and files with a video's name.
    """
    real = root.resolve()
    avoid = {root / e.relative_to(real) for e in exclude if e.is_relative_to(real)}
    waiting = [root]
    while waiting:
        folder = waiting.pop()
        names: list[str] = []
        below: list[str] = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.is_junction() or entry.is_symlink():
                        wanted = (
                            entry.name.lower() not in SKIP_DIRS
                            if entry.is_junction() or os.path.isdir(entry.path)
                            else is_video(entry.name)
                        )
                        if wanted and links is not None:
                            links.append(folder / entry.name)
                    elif entry.is_dir():
                        if entry.name.lower() not in SKIP_DIRS:
                            below.append(entry.name)
                    elif is_video(entry.name):
                        names.append(entry.name)
        except OSError:
            continue  # gone or not readable: one bad folder should not end the walk
        yield folder, sorted(names)
        paths = [folder / name for name in sorted(below, key=str.lower, reverse=True)]
        waiting += [path for path in paths if path not in avoid]


def output_suffix(suffix: str) -> str:
    """The extension of a clip's compressed copy: lowercase, .mkv for containers we don't keep."""
    lower = suffix.lower()
    return lower if lower in KEEP_CONTAINERS else ".mkv"


def output_filename(name: str) -> str:
    """`Clip.AVI` -> `Clip.mkv`: what the compressed copy of a clip is called."""
    return str(Path(name).with_suffix(output_suffix(Path(name).suffix)))


def remove_empty(folder: Path, top: Path) -> None:
    """Tidy `folder` and the folders above it that are empty now, up to `top`, which stays. Never
    removes a folder with anything in it, or one that is not inside `top`."""
    while folder != top and folder.is_relative_to(top):
        try:
            folder.rmdir()  # fails unless empty
        except OSError:
            return
        folder = folder.parent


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
