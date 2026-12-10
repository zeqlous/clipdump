"""Find video files and group them by game (the top-level folder under the scan root)."""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm", ".flv", ".ts", ".wmv"}
)

# Containers we keep as-is. Anything else (avi, flv, ...) is written as .mkv, which can
# hold HEVC plus any number of audio tracks with their metadata.
KEEP_CONTAINERS = frozenset({".mp4", ".mkv", ".mov", ".m4v"})

# Windows system folders that can appear at the root of a drive, and clipdump's quarantine of
# replaced originals (see quarantine.py), which must never be scanned or compressed.
QUARANTINE_DIRNAME = ".clipdump-quarantine"
_SKIP_DIRS = frozenset({"$recycle.bin", "system volume information", QUARANTINE_DIRNAME})


class ScanError(Exception):
    """The scan target does not exist or is not a video file or folder."""


@dataclass(frozen=True, slots=True)
class VideoFile:
    path: Path
    root: Path  # the folder that was scanned; `relative` is measured from here
    size_bytes: int
    mtime_ns: int  # with path and size, the vault's fingerprint of this exact file version

    @property
    def relative(self) -> Path:
        return self.path.relative_to(self.root)

    @property
    def game(self) -> str:
        parts = self.relative.parts
        if len(parts) > 1:
            return parts[0]
        return self.root.name or str(self.root)


def scan(
    path: Path | str, *, exclude: Path | str | None = None, root: Path | str | None = None
) -> list[VideoFile]:
    """Find every video under `path` (or the single file `path`), sorted for stable output.

    `exclude` prunes a directory from the walk. `compress` passes its output folder so a
    run never rescans its own results when --out sits inside the source tree.

    `root` is the folder `relative` (and so game names and output paths) is measured from; it
    must contain `path`. It defaults to the scanned folder. Both are resolved when it is given.
    """
    target = Path(path)
    base = None
    if root is not None:
        target, base = target.resolve(), Path(root).resolve()
    if target.is_file():
        if target.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ScanError(f"{target}: not a recognised video file")
        stat = target.stat()
        return [VideoFile(target, base or target.parent, stat.st_size, stat.st_mtime_ns)]
    if not target.is_dir():
        raise ScanError(f"{target}: not found")

    excluded = Path(exclude).resolve() if exclude is not None else None
    found: list[VideoFile] = []
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = [
            d
            for d in dirnames
            if d.lower() not in _SKIP_DIRS
            and (excluded is None or Path(dirpath, d).resolve() != excluded)
        ]
        for name in filenames:
            if Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            file = Path(dirpath, name)
            try:
                stat = file.stat()
            except OSError:
                continue  # vanished or unreadable; one bad entry shouldn't abort the scan
            found.append(VideoFile(file, base or target, stat.st_size, stat.st_mtime_ns))

    found.sort(key=lambda v: tuple(part.lower() for part in v.relative.parts))
    return found


def group_by_game(files: Iterable[VideoFile]) -> dict[str, list[VideoFile]]:
    """Group files by game, preserving the order they were given in."""
    groups: dict[str, list[VideoFile]] = defaultdict(list)
    for video in files:
        groups[video.game].append(video)
    return dict(groups)


def output_path(video: VideoFile, out_dir: Path | str) -> Path:
    """Where the compressed version of `video` goes: same relative path under `out_dir`.

    The extension is always lowercased, and switched to .mkv for containers we don't keep.
    """
    relative = video.relative
    suffix = relative.suffix.lower()
    if suffix not in KEEP_CONTAINERS:
        suffix = ".mkv"
    return Path(out_dir) / relative.with_suffix(suffix)
