"""The four steps of a library (add clips, review, compress, free up space): what state each one
is in, and which comes next. Backs the Start page and the step badges.

It works from the list of folders, the last scan and the quarantine records. It never scans, opens
no clip and writes nothing; it only asks whether folders are there. The numbers are as old as the
scan, so they are for display: compress and replace check the files themselves.

What is running right now (a scan, a compress) is the caller's to show.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from clipdump.core.overview import FileState, FileStatus, LibraryOverview
from clipdump.core.paths import path_key
from clipdump.core.quarantine import Entry, State
from clipdump.core.setup import on_other_drive
from clipdump.core.sources import Layout
from clipdump.core.suggest import suggestions


class StepState(StrEnum):
    NOT_STARTED = "not started"
    IN_PROGRESS = "in progress"
    DONE = "done"
    NEEDS_YOU = "needs you"


class Next(StrEnum):
    ADD_CLIPS = "add clips"
    LIBRARY_MISSING = "library missing"  # the drive of the output folder is not there
    UPDATE = "update"  # a move was interrupted, or the output folder is from 0.4
    REVIEW = "review"
    COMPRESS = "compress"
    FREE_UP = "free up space"
    ALL_DONE = "all done"


@dataclass(frozen=True, slots=True)
class AddStep:
    state: StepState
    games: int = 0
    folders: int = 0  # listed source folders
    missing: tuple[Path, ...] = ()  # listed, but not there


@dataclass(frozen=True, slots=True)
class ReviewStep:
    state: StepState
    scanned_at: datetime | None = None
    outdated: bool = False  # the folders changed since the last scan
    similar: int = 0  # games that are probably one (only the likely suggestions)
    blocked: int = 0  # clips that may not have their output path
    unreadable: int = 0
    unnamed: int = 0  # games that need another name, and no suggestion would give them one

    @property
    def checks(self) -> int:
        return self.similar + self.blocked + self.unreadable + self.unnamed


@dataclass(frozen=True, slots=True)
class CompressStep:
    state: StepState
    to_do: int = 0
    failed: int = 0  # failed last time


@dataclass(frozen=True, slots=True)
class FreeStep:
    """Optional: a user may want to keep the originals."""

    state: StepState
    ready: int = 0  # compressed clips whose originals could be replaced
    ready_bytes: int = 0  # what replacing those and deleting the originals would free
    replaced: int = 0  # originals replaced from this output folder, held or deleted
    held_bytes: int = 0  # size of the originals held in quarantine: not free yet
    freed_bytes: int = 0  # deleted originals minus their copies
    deletes_itself: bool = False  # a number of days is set
    apart_bytes: int = 0  # what compressed clips on other drives would free: not possible yet
    apart: tuple[Path, ...] = ()  # their game folders


@dataclass(frozen=True, slots=True)
class Journey:
    add: AddStep
    review: ReviewStep
    compress: CompressStep
    free: FreeStep
    next: Next


def journey(
    layout: Layout,
    overview: LibraryOverview | None,
    entries: Iterable[Entry] = (),
    *,
    scanned_before: bool = False,
) -> Journey:
    """`overview` is the last scan, if one is shown; `entries` come from
    `quarantine.load_entries`. `scanned_before`: a scan was saved but could not be shown, so the
    folders changed since."""
    outdated = overview is None and scanned_before
    if overview is not None and _changed(overview, layout):
        overview, outdated = None, True
    if overview is not None:
        overview = overview.with_exclusions(layout)
    add = _add(layout)
    review = _review(layout, overview, outdated)
    compress = _compress(overview)
    free = _free(layout, overview, entries)
    return Journey(add, review, compress, free, _next(layout, overview, compress, free))


def _changed(overview: LibraryOverview, layout: Layout) -> bool:
    """Would the scan show clips in the wrong places? Names merely put on record (every compress
    does that) change nothing."""
    before = overview.layout
    if (before.out_dir, before.sources) != (layout.out_dir, layout.sources):
        return True
    folders = {f.video.game_folder for f in overview.files}
    return any(before.name_of(f) != layout.name_of(f) for f in folders)


def _add(layout: Layout) -> AddStep:
    if not layout.sources:
        return AddStep(StepState.NOT_STARTED)
    games: set[str] = set()
    for folder in layout.game_folders():
        found = layout.name_of(folder)
        games.add(path_key(folder) if found.problem else found.name.casefold())
    missing = tuple(s.path for s in layout.sources if not s.path.is_dir())
    state = StepState.NEEDS_YOU if missing else StepState.DONE
    return AddStep(state, len(games), len(layout.sources), missing)


def _review(layout: Layout, overview: LibraryOverview | None, outdated: bool) -> ReviewStep:
    if overview is None:
        return ReviewStep(StepState.NOT_STARTED, outdated=outdated)
    unnamed = {folder for g in overview.games if g.name_problem for folder in g.folders}
    likely = [s for s in suggestions(layout) if s.likely]
    suggested = {folder for s in likely for folder in s.folders}
    step = ReviewStep(
        StepState.DONE,
        scanned_at=overview.scanned_at,
        similar=len(likely),
        # The clips of an unnamed game are blocked too, but that is one thing to answer.
        blocked=sum(
            1
            for f in overview.files
            if f.state is FileState.CONFLICT and f.video.game_folder not in unnamed
        ),
        unreadable=sum(1 for f in overview.files if f.state is FileState.UNREADABLE),
        unnamed=sum(
            1 for g in overview.games if g.name_problem and not suggested >= set(g.folders)
        ),
    )
    return replace(step, state=StepState.NEEDS_YOU) if step.checks else step


def _compress(overview: LibraryOverview | None) -> CompressStep:
    if overview is None:
        return CompressStep(StepState.NOT_STARTED)
    to_do = sum(1 for f in overview.files if f.state is FileState.TO_DO)
    failed = sum(1 for f in overview.files if f.state is FileState.FAILED)
    state = StepState.NOT_STARTED if to_do else StepState.DONE
    if failed:
        state = StepState.NEEDS_YOU
    return CompressStep(state, to_do, failed)


def _free(layout: Layout, overview: LibraryOverview | None, entries: Iterable[Entry]) -> FreeStep:
    out = path_key(layout.out_dir)
    held_bytes = freed_bytes = replaced = held = 0
    for entry in entries:
        # Originals replaced from another output folder are not this library's (invariant 8).
        if not Path(path_key(entry.output)).is_relative_to(out):
            continue
        if entry.state == State.REPLACED:
            held += 1
            held_bytes += entry.original_bytes
        elif entry.state == State.PURGED:
            freed_bytes += entry.original_bytes - entry.replacement_bytes
        else:
            continue
        replaced += 1

    compressed: list[FileStatus] = []
    if overview is not None:
        compressed = [f for f in overview.files if f.state is FileState.COMPRESSED]
    folders = {f.video.game_folder for f in compressed}
    apart = {folder for folder in folders if on_other_drive(folder, layout.out_dir)}
    ready = [f for f in compressed if f.video.game_folder not in apart]

    if held and layout.retention_days is None:
        state = StepState.NEEDS_YOU
    elif ready:
        state = StepState.IN_PROGRESS if replaced else StepState.NOT_STARTED
    else:
        state = StepState.DONE if replaced else StepState.NOT_STARTED
    return FreeStep(
        state,
        ready=len(ready),
        ready_bytes=sum(f.saved_bytes for f in ready),
        replaced=replaced,
        held_bytes=held_bytes,
        freed_bytes=freed_bytes,
        deletes_itself=layout.retention_days is not None,
        apart_bytes=sum(f.saved_bytes for f in compressed if f.video.game_folder in apart),
        apart=tuple(sorted(apart)),
    )


def _next(
    layout: Layout,
    overview: LibraryOverview | None,
    compress: CompressStep,
    free: FreeStep,
) -> Next:
    # First: with its drive missing, an output folder reads as one with nothing in it.
    if not Path(layout.out_dir.anchor).exists():
        return Next.LIBRARY_MISSING
    if not layout.sources:
        return Next.ADD_CLIPS
    if layout.needs_update:
        return Next.UPDATE
    if overview is None:
        return Next.REVIEW
    if compress.to_do:
        return Next.COMPRESS
    if free.ready:
        return Next.FREE_UP
    # Clips that failed get another try, but never hold up the next step.
    return Next.COMPRESS if compress.failed else Next.ALL_DONE
