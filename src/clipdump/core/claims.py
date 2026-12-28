"""Who may have an output path that several clips want (invariant 13).

Two clips want the same path if they are in folders of one game, at the same path inside, or if
they lie side by side and differ only in an extension that clipdump changes (`clip.avi` and
`clip.mkv`). Nothing may be mixed up then, so there is one rule, used by scan, compress, replace
and the layout moves:

1. No finished copy at that path: none of them gets it. The user renames one, or separates the
   folders.
2. A finished copy: the clip it belongs to keeps it. "Belongs" is what the resume check means by
   it: the same modified time and length. The others do not get the path.
3. It fits more than one: then they look like the same clip twice, for example on a backup drive.
   The one whose folder is listed first has it. Without this rule the resume check would call
   both of them compressed, although there is one copy.
4. A clip that was replaced already has nothing left in the output folder, but `restore` will put
   its copy back there. So its path stays taken.

Only folders that are there can be looked at: a clip on an unplugged drive is not seen, and
another one may take its path meanwhile. It is blocked when it comes back; nothing is lost.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from clipdump.core.paths import output_filename, path_key
from clipdump.core.probe import ProbeError, probe
from clipdump.core.sources import Layout, output_names_in
from clipdump.core.verify import check_duration
from clipdump.core.volume import timestamp_tolerance_ns


@dataclass(frozen=True, slots=True)
class Taken:
    """What the quarantine manifests say about output paths (see `quarantine.taken`)."""

    # Path keys of the files that are clipdump's copies, in the place of their originals.
    replacements: frozenset[str] = frozenset()
    # Output path (as a path key) -> the original whose copy a restore would put there.
    kept_for: Mapping[str, Path] = field(default_factory=dict[str, Path])


class Claims:
    """The rule, for one layout. Remembers what it read, so make a new one for every run."""

    def __init__(self, layout: Layout, taken: Taken | None = None) -> None:
        self.layout = layout
        self.taken = taken or Taken()
        self._names: dict[Path, dict[str, list[str]]] = {}  # folder -> videos by output name
        self._folders: dict[str, list[Path]] | None = None  # output name -> the game's folders
        self._places: dict[Path, list[Path]] = {}  # folder -> the same one in all of the game's
        self._owners: dict[Path, list[Path]] = {}  # contested output path -> whose copy it is

    def problem(self, clip: Path) -> str:
        """Why `clip` may not have its output path, or "" if it may. The clip need not be in
        the selection of the run; it only has to be in a game folder with a usable name."""
        place = self.layout.place_of(clip)
        if place is None:
            return ""  # it has no path at all, and its game's name says why
        rivals = self.rivals(clip)
        kept_for = self.kept_for(clip)
        if not rivals and kept_for is None:
            return ""
        if path_key(clip) in self.taken.replacements:
            return ""  # it is a finished copy itself: nothing will be written for it
        if place not in self._owners:
            self._owners[place] = self.owners(place, self._everyone(clip))
        owners = self._owners[place]
        if owners and owners[0] == clip:
            return ""
        if clip in owners:
            return f"it looks like the same clip as {owners[0]}, which has the compressed copy"
        if owners:
            return (
                f"its place has the compressed copy of {owners[0]}; rename this clip, or give its "
                "game folder another name"
            )
        if kept_for is not None:
            return (
                f"its place is kept for {kept_for}, whose original was replaced and can be "
                "restored; rename this clip, or give its game folder another name"
            )
        beside = [r for r in rivals if r.parent == clip.parent]
        if len(beside) == len(rivals):
            return (
                f"its copy would have the same name as the copy of "
                f"{' and '.join(r.name for r in beside)} in the same folder; rename one of them"
            )
        return (
            f"its copy would have the same place as the copy of "
            f"{' and '.join(str(r) for r in rivals)}; rename one of them, or give one of the game "
            "folders another name"
        )

    def rivals(self, clip: Path) -> list[Path]:
        """The other clips that want the output path of `clip` (which need not exist), in the
        order of the list of folders."""
        return [other for other in self._everyone(clip) if other != clip]

    def _everyone(self, clip: Path) -> list[Path]:
        if clip.parent not in self._places:
            self._places[clip.parent] = self._places_of(clip.parent)
        return [
            other
            for place in self._places[clip.parent]
            for other in self.clips_at(place / clip.name)
        ]

    def _places_of(self, folder: Path) -> list[Path]:
        """`Rust/2025` -> the folder 2025 in every folder of that game, in the order of the list."""
        game = self.layout.game_folder(folder)
        if game is None:
            return []
        places = [(one, one / folder.relative_to(game)) for one in self._folders_of(game)]
        # A folder in a game can be listed as a game of its own. Then its clips go elsewhere.
        return [place for one, place in places if self.layout.game_folder(place) == one]

    def kept_for(self, clip: Path) -> Path | None:
        """The replaced original, other than `clip` itself, that needs the path of `clip`."""
        place = self.layout.place_of(clip) if self.taken.kept_for else None
        original = None if place is None else self.taken.kept_for.get(path_key(place))
        return None if original is None or slot(original) == slot(clip) else original

    def clips_at(self, path: Path) -> list[Path]:
        """The videos in the folder of `path` whose copies are called like the copy of `path`."""
        folder = path.parent
        if folder not in self._names:
            # Copies in the output folder are no clips, and neither is what a link leads to.
            none = folder.is_relative_to(self.layout.out_dir) or self.layout.behind_link(folder)
            self._names[folder] = {} if none else output_names_in(folder)
        names = self._names[folder].get(output_filename(path.name).casefold(), [])
        return [folder / name for name in names]

    def owners(self, copy: Path, clips: Iterable[Path]) -> list[Path]:
        """Which of `clips` the finished copy at `copy` can have been made from: those with its
        modified time (compress gives it to every copy) and, if that leaves clips that differ,
        its length. Never one that was replaced: its copy is no longer in the output folder."""
        try:
            stamp, tolerance = copy.stat().st_mtime_ns, timestamp_tolerance_ns(copy)
        except OSError:
            return []
        near: list[Path] = []
        sizes: set[int] = set()
        for clip in clips:
            try:
                stat = clip.stat()
            except OSError:
                continue
            if abs(stat.st_mtime_ns - stamp) > tolerance:
                continue
            if path_key(clip) not in self.taken.replacements:
                near.append(clip)
                sizes.add(stat.st_size)
        if len(near) < 2 or len(sizes) < 2:
            return near  # one clip, or one clip twice: their lengths would say nothing new
        return _of_length(copy, near)

    def _folders_of(self, game: Path) -> list[Path]:
        name = self.layout.name_of(game)
        if name.problem:
            return [game]
        if self._folders is None:
            self._folders = self.layout.folders_by_name()
        return self._folders.get(name.name.casefold(), [game])


def slot(clip: Path) -> str:
    """A clip without the part of its name that its copy does not keep: two clips in one folder
    with the same slot want the same output path."""
    return os.path.normcase(str(clip.with_name(output_filename(clip.name))))


def _of_length(copy: Path, clips: Sequence[Path]) -> list[Path]:
    try:
        length = probe(copy).duration
    except ProbeError:
        return []  # not a video: nobody's finished copy
    found: list[Path] = []
    for clip in clips:
        try:
            if check_duration(probe(clip).duration, length, 0.5).passed:
                found.append(clip)
        except ProbeError:
            continue
    return found
