"""Find the clips in the source folders, and say where each one's compressed copy goes.

Which game a clip belongs to is decided by `sources.Layout`. This module walks the folders,
and flags the clips that must not be compressed because another clip has, or wants, the same
output path (invariant 13; the rule is in `claims.py`).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from clipdump.core.claims import Claims, Taken
from clipdump.core.paths import (
    KEEP_CONTAINERS,
    QUARANTINE_DIRNAME,
    VAULT_DIRNAME,
    VIDEO_EXTENSIONS,
    is_video,
    output_filename,
    walk_videos,
)
from clipdump.core.sources import Kind, Layout, Source, detect_kind

__all__ = [
    "EXCLUDED",
    "KEEP_CONTAINERS",
    "QUARANTINE_DIRNAME",
    "VIDEO_EXTENSIONS",
    "ScanError",
    "SkippedLink",
    "VideoFile",
    "group_by_game",
    "output_path",
    "scan",
    "scan_layout",
    "skipped_links",
]


# By what `Layout.exclusion` answers. Said wherever a clip is left out for it.
EXCLUDED = {
    "": "",
    "clip": "you asked not to compress this clip",
    "game": "you asked not to compress this game",
}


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
    excluded: str = ""  # why the user does not want it compressed (see `EXCLUDED`)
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


@dataclass(frozen=True, slots=True)
class SkippedLink:
    """A linked folder or clip that was not looked into (see `paths.walk_videos`)."""

    path: Path
    target: Path  # what it points to
    folder: Path  # the folder to add if its clips are wanted: the target, or the one it is in

    def covered(self, layout: Layout) -> bool:
        """The clips it leads to are in a source folder anyway, or are finished copies."""
        inside = self.folder.is_relative_to(layout.out_dir)
        return inside or layout.game_folder(self.folder) is not None

    def __str__(self) -> str:
        add = "that folder" if self.folder == self.target else f"the folder {self.folder}"
        return f"{self.path} is a link to {self.target} and was skipped. To include it, add {add}."


OnLink = Callable[[SkippedLink], None]


def scan(
    path: Path | str,
    *,
    exclude: Path | str | None = None,
    kind: Kind | None = None,
    on_link: OnLink | None = None,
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
    layout = Layout(no_output, (source,))
    return scan_layout(layout, [target], exclude=exclude, on_link=on_link)


def scan_layout(
    layout: Layout,
    targets: Sequence[Path] | None = None,
    *,
    taken: Taken | None = None,
    exclude: Path | str | None = None,
    on_link: OnLink | None = None,
) -> list[VideoFile]:
    """Every clip in the layout's source folders, or only those that are, or are inside, one of
    `targets`. Sorted by game folder, each clip once, however many source folders contain it.

    `taken` (from `quarantine.taken`) is needed to know which output paths replaced clips keep.

    The output folder is never looked into, nor is `exclude`. A source folder that is not there
    (an unplugged drive) simply has no clips. Links are not followed; `on_link` is told about each
    one that leads to clips outside the source folders.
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
    skip = [layout.out_dir] + ([Path(exclude).resolve()] if exclude is not None else [])
    links: list[Path] = []

    finder = _Finder(layout, taken)
    for root in roots:
        if root.is_file():
            finder.add(root)
            continue
        for folder, names in walk_videos(root, exclude=skip, links=links):
            for name in names:
                finder.add(folder / name)
    if on_link is not None:
        for link in _outside(layout, links):
            on_link(link)

    return sorted(finder.found.values(), key=_order)


def skipped_links(layout: Layout, source: Source) -> list[SkippedLink]:
    """The links in one source folder that lead to clips outside the source folders. A link inside
    another listed folder is left to that one."""
    links: list[Path] = []
    for _ in walk_videos(source.path, exclude=[layout.out_dir], links=links):
        pass
    return _outside(layout, [link for link in links if layout.owner(link.parent) == source])


def _outside(layout: Layout, links: Iterable[Path]) -> list[SkippedLink]:
    found: list[SkippedLink] = []
    for path in dict.fromkeys(links):
        target = path.resolve()
        # By its name: a link whose target is gone (an unplugged drive) cannot be asked.
        clip = is_video(path.name) and not target.is_dir()
        link = SkippedLink(path, target, target.parent if clip else target)
        if not link.covered(layout):
            found.append(link)
    return found


class _Finder:
    """Collects clips, remembering per folder what is the same for all clips in it."""

    def __init__(self, layout: Layout, taken: Taken | None) -> None:
        self.layout = layout
        self.claims = Claims(layout, taken)
        self.found: dict[Path, VideoFile] = {}

    def add(self, path: Path) -> None:
        if path in self.found:
            return
        game_folder = self.layout.game_folder(path.parent)
        if game_folder is None:
            return
        try:
            stat = path.stat()
        except OSError:
            return  # vanished or unreadable; one bad entry shouldn't abort the scan
        name = self.layout.name_of(game_folder)
        problem = ""
        if self.layout.legacy_root is None:  # else nothing is written, and the paths are old ones
            problem = name.problem or self.claims.problem(path)
        self.found[path] = VideoFile(
            path,
            game_folder,
            stat.st_size,
            stat.st_mtime_ns,
            name.name,
            problem,
            EXCLUDED[self.layout.exclusion(path)],
            self.layout.legacy_root,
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
