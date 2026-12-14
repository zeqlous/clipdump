"""'Don't compress this again', per clip and per game, kept in `sources.json` (never in the vault).

It only stops `compress` (and the scan says why). Copies that exist stay, originals are not
touched, and it can be taken back.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from clipdump.core.lock import output_lock
from clipdump.core.paths import is_video, path_key
from clipdump.core.sources import UPDATE_FIRST, Layout, SourcesError, load_layout, save_layout


@dataclass(frozen=True, slots=True)
class ExclusionChange:
    layout: Layout
    changed: tuple[str, ...]  # what was added or taken off, in words
    unchanged: tuple[str, ...]  # what did not need it, with why


def set_excluded(
    out_dir: Path | str,
    files: Sequence[Path] = (),
    games: Sequence[str] = (),
    *,
    excluded: bool,
) -> ExclusionChange:
    """Exclude these clips and games (by output name), or take that back. Saves only if all of
    them make sense. Raises SourcesError or LockError."""
    with output_lock(out_dir, "exclude" if excluded else "include"):
        layout = load_layout(out_dir)
        if layout.needs_update:
            raise SourcesError(UPDATE_FIRST)
        changed: list[str] = []
        unchanged: list[str] = []
        new = layout
        for name in games:
            folders = layout.folders_called(name)
            if not folders:
                raise SourcesError(f"no game is called {name!r}")
            was = any(layout.game_excluded(f) for f in folders)
            if was == excluded:
                unchanged.append(f"{name}: already {'excluded' if excluded else 'included'}")
                continue
            kept = tuple(g for g in new.excluded_games if not _of_game(layout, g, name))
            new = replace(new, excluded_games=(*kept, *(folders if excluded else ())))
            changed.append(f"the game {name}")
        for file in files:
            clip = Path(file).resolve()
            keys = {path_key(c) for c in new.excluded_clips}
            listed = path_key(clip) in keys
            if excluded:
                inside = layout.game_folder(clip.parent) is not None
                if not (inside and clip.is_file() and is_video(clip.name)):
                    raise SourcesError(f"{clip} is not a clip in your source folders")
                if listed:
                    unchanged.append(f"{clip}: already excluded")
                    continue
                new = replace(new, excluded_clips=(*new.excluded_clips, clip))
            elif listed:
                left = tuple(c for c in new.excluded_clips if path_key(c) != path_key(clip))
                new = replace(new, excluded_clips=left)
            else:
                folder = layout.game_folder(clip.parent)
                why = "it is not excluded"
                if folder is not None and new.game_excluded(folder):
                    why = "its whole game is excluded; include the game"
                unchanged.append(f"{clip}: {why}")
                continue
            changed.append(str(clip))
        if changed:
            save_layout(new)
        return ExclusionChange(new, tuple(changed), tuple(unchanged))


def _of_game(layout: Layout, folder: Path, name: str) -> bool:
    found = layout.name_of(folder)
    return not found.problem and found.name.casefold() == name.casefold()
