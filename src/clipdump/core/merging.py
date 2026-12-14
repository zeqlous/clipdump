"""What merging some games would do, worked out before the user says yes, and remembering that
two games are to stay apart. The moves themselves are `migrate.plan_edit` and `apply`.

Read-only except `keep_apart`, which writes `sources.json`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from clipdump.core.cancel import CancelToken, check
from clipdump.core.claims import Claims
from clipdump.core.lock import output_lock
from clipdump.core.migrate import Move, plan_edit
from clipdump.core.quarantine import replacements, taken
from clipdump.core.scan import scan_layout
from clipdump.core.sources import UPDATE_FIRST, Layout, SourcesError, load_layout, save_layout


@dataclass(frozen=True, slots=True)
class Merge:
    """These game folders become one game with this name."""

    folders: tuple[Path, ...]
    name: str


@dataclass(frozen=True, slots=True)
class CopiesMoved:
    """So many copies go from one folder of the output folder to another."""

    source: str
    target: str
    count: int


@dataclass(frozen=True, slots=True)
class MergePreview:
    merge: Merge
    copies: tuple[CopiesMoved, ...]
    stay: int  # files in the output folder that would not move
    # Clips that would be left alone because another one wants the same place: (clip, why).
    shared: tuple[tuple[Path, str], ...]


def merged_layout(layout: Layout, merges: Iterable[Merge]) -> Layout:
    """All of these merges at once. Raises SourcesError."""
    for merge in merges:
        layout = layout.merged(merge.folders, merge.name)
    return layout


def copies_moved(out_dir: Path, moves: Iterable[Move]) -> tuple[CopiesMoved, ...]:
    """The moves, added up by the game folder of the output folder they leave and reach."""
    found = Counter(
        (move.old.relative_to(out_dir).parts[0], move.new.relative_to(out_dir).parts[0])
        for move in moves
    )
    return tuple(CopiesMoved(old, new, count) for (old, new), count in sorted(found.items()))


def preview_merge(
    layout: Layout, merge: Merge, *, cancel: CancelToken | None = None
) -> MergePreview:
    """Changes nothing. Raises SourcesError or MigrationError."""
    new = layout.merged(merge.folders, merge.name)
    plan = plan_edit(new, cancel=cancel)
    folders = set(new.folders_called(merge.name))
    claims = Claims(new, taken(new, replacements(new.quarantine_homes()).values()))
    shared: list[tuple[Path, str]] = []
    for video in scan_layout(new):
        check(cancel)
        if video.game_folder in folders and claims.rivals(video.path):
            why = claims.problem(video.path)
            if why:
                shared.append((video.path, why))
    return MergePreview(merge, copies_moved(new.out_dir, plan.moves), len(plan.left), tuple(shared))


def keep_apart(out_dir: Path | str, folders: Iterable[Path]) -> None:
    """Remember that these game folders are not to be suggested as one game. Folders that are one
    game already stay one. Raises SourcesError or LockError."""
    with output_lock(out_dir, "keep separate"):
        layout = load_layout(out_dir)
        if layout.needs_update:
            raise SourcesError(UPDATE_FIRST)
        named = [(f, layout.name_of(f).name.casefold()) for f in folders]
        pairs = [
            (a, b)
            for i, (a, one) in enumerate(named)
            for b, other in named[i + 1 :]
            if one != other
        ]
        save_layout(layout.with_kept_apart(pairs))
