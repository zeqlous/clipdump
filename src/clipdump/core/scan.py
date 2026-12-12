"""Find the clips in the source folders, and say where each one's compressed copy goes.

Which game a clip belongs to is decided by `sources.Layout`. This module walks the folders,
and flags the clips that must not be compressed because their copy would share an output path
with another clip (invariant 13).
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from clipdump.core.paths import (
    KEEP_CONTAINERS,
    QUARANTINE_DIRNAME,
    SKIP_DIRS,
    VAULT_DIRNAME,
    VIDEO_EXTENSIONS,
    is_video,
    output_filename,
)
from clipdump.core.sources import Kind, Layout, Source, detect_kind, output_names_in

__all__ = [
    "KEEP_CONTAINERS",
    "QUARANTINE_DIRNAME",
    "VIDEO_EXTENSIONS",
    "ScanError",
    "VideoFile",
    "group_by_game",
    "output_path",
    "scan",
    "scan_layout",
]


class ScanError(Exception):
    """The scan target does not exist or is not a video file or folder."""


@dataclass(frozen=True, slots=True)
class VideoFile:
    path: Path
    game_folder: Path  # everything inside it is one game; `inside` is measured from here
    size_bytes: int
    mtime_ns: int  # with path and size, the vault's fingerprint of this exact file version
    output_name: str | None = None  # the game's name in the output folder, if not its folder's
    problem: str = ""  # why it has no safe output path; it is reported and never compressed
    # Only for looking at an output folder that still needs the update: its old library root.
    legacy_root: Path | None = None

    @property
    def game(self) -> str:
        return self.output_name or self.game_folder.name or str(self.game_folder)

    @property
    def inside(self) -> Path:
        """The path within the game folder."""
        return self.path.relative_to(self.game_folder)

    @property
    def relative(self) -> Path:
        """Where it goes under the output folder, before the extension is adjusted."""
        if self.legacy_root is not None:
            return self.path.relative_to(self.legacy_root)
        return Path(self.game) / self.inside


def scan(
    path: Path | str, *, exclude: Path | str | None = None, kind: Kind | None = None
) -> list[VideoFile]:
    """Find every video under `path` (or the single file `path`) on its own, without an output
    folder's list of source folders. A folder is taken as `kind`, or as what it looks like."""
    target = Path(path)
    if not target.is_absolute() or not target.name:  # "." has no name to call the game by
        target = target.resolve()
    if target.is_file():
        source = Source(target.parent, Kind.GAME)
    elif target.is_dir():
        excluded = Path(exclude).resolve() if exclude is not None else None
        source = Source(target, kind or detect_kind(target, exclude=excluded).kind)
    else:
        raise ScanError(f"{target}: not found")
    no_output = source.path / VAULT_DIRNAME  # a layout needs one; never looked into anyway
    return scan_layout(Layout(no_output, (source,)), [target], exclude=exclude)


def scan_layout(
    layout: Layout, targets: Sequence[Path] | None = None, *, exclude: Path | str | None = None
) -> list[VideoFile]:
    """Every clip in the layout's source folders, or only those that are, or are inside, one of
    `targets`. Sorted by game folder, each clip once, however many source folders contain it.

    The output folder is never looked into, nor is `exclude`. A source folder that is not there
    (an unplugged drive) simply has no clips.
    """
    if targets is None:
        roots = [s.path for s in layout.sources]
    else:
        roots = list(targets)
        for target in roots:
            if target.is_file() and not is_video(target.name):
                raise ScanError(f"{target}: not a recognised video file")
            if not target.exists():
                raise ScanError(f"{target}: not found")
    skip = {layout.out_dir} | ({Path(exclude).resolve()} if exclude is not None else set())

    finder = _Finder(layout)
    for root in roots:
        if root.is_file():
            finder.add(root)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d
                for d in dirnames
                if d.lower() not in SKIP_DIRS and Path(dirpath, d).resolve() not in skip
            ]
            for name in filenames:
                if is_video(name):
                    finder.add(Path(dirpath, name))

    return sorted(finder.found.values(), key=_order)


class _Finder:
    """Collects clips, remembering per folder what is the same for all clips in it."""

    def __init__(self, layout: Layout) -> None:
        self.layout = layout
        self.found: dict[Path, VideoFile] = {}
        self._games: dict[Path, tuple[str, str]] = {}  # game folder -> (output name, problem)
        self._names: dict[Path, dict[str, list[str]]] = {}

    def add(self, path: Path) -> None:
        if path in self.found:
            return
        folder = path.parent
        game_folder = self.layout.game_folder(folder)
        if game_folder is None:
            return
        try:
            stat = path.stat()
        except OSError:
            return  # vanished or unreadable; one bad entry shouldn't abort the scan
        if game_folder not in self._games:
            name = self.layout.name_of(game_folder)
            self._games[game_folder] = (name.name, name.problem)
        name, problem = self._games[game_folder]
        problem = problem or self._twin(folder, path.name)
        if self.layout.legacy_root is not None:
            problem = ""  # nothing is written into an old folder, and its paths are the old ones
        self.found[path] = VideoFile(
            path,
            game_folder,
            stat.st_size,
            stat.st_mtime_ns,
            name,
            problem,
            self.layout.legacy_root,
        )

    def _twin(self, folder: Path, name: str) -> str:
        """`clip.avi` and `clip.mkv` would both become `clip.mkv`. Looks at the folder itself,
        not at what was selected, so compressing just one of them is refused too."""
        if folder not in self._names:
            self._names[folder] = output_names_in(folder)
        group = self._names[folder].get(output_filename(name).casefold(), [])
        others = [n for n in group if n.casefold() != name.casefold()]
        if not others:
            return ""
        return (
            f"its copy would have the same name as the copy of {' and '.join(others)} "
            "in the same folder; rename one of them"
        )


def _order(video: VideoFile) -> tuple[str, ...]:
    # Game names first, so every game's clips stay together; the folder tells two games with
    # one name apart.
    inside = (part.lower() for part in video.inside.parts)
    return (video.game.lower(), str(video.game_folder).lower(), *inside)


def group_by_game(files: Iterable[VideoFile]) -> dict[str, list[VideoFile]]:
    """Group files by game, preserving the order they were given in."""
    groups: dict[str, list[VideoFile]] = defaultdict(list)
    for video in files:
        groups[video.game].append(video)
    return dict(groups)


def output_path(video: VideoFile, out_dir: Path | str) -> Path:
    """Where the compressed version of `video` goes: `<out>/<game>/<path inside the game>`.

    The extension is always lowercased, and switched to .mkv for containers we don't keep.
    Raises ScanError for a clip with a `problem`: it has no path of its own, and using one
    anyway could mix up two clips.
    """
    if video.problem:
        raise ScanError(f"{video.path}: {video.problem}")
    relative = video.relative
    return Path(out_dir) / relative.with_name(output_filename(relative.name))
