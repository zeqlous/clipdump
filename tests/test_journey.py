"""core/journey.py: the state of the four steps, and which comes next."""

from __future__ import annotations

import string
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import pytest

from clipdump.core import journey as journey_module
from clipdump.core.analyze import FileAnalysis
from clipdump.core.journey import Journey, Next, StepState, journey
from clipdump.core.overview import FileState, FileStatus, LibraryOverview, games_of
from clipdump.core.quarantine import Entry, State
from clipdump.core.scan import VideoFile
from clipdump.core.sources import Game, Kind, Layout, Source

NOT_STARTED, IN_PROGRESS = StepState.NOT_STARTED, StepState.IN_PROGRESS
DONE, NEEDS_YOU = StepState.DONE, StepState.NEEDS_YOU


def library(tmp_path: Path, *games: str) -> Layout:
    """A collection with one (empty) clip per game."""
    root = (tmp_path / "Captures").resolve()
    for game in games or ("Anno", "Halo"):
        (root / game).mkdir(parents=True, exist_ok=True)
        (root / game / "a.mp4").write_bytes(b"x")
    return Layout((tmp_path / "out").resolve(), (Source(root, Kind.COLLECTION),))


def scanned(layout: Layout, *states: FileState, game: str = "Anno") -> LibraryOverview:
    """A scan result: one clip of `game` per state, 100 bytes each, copies of 60."""
    folder = layout.sources[0].path / game
    files: list[FileStatus] = []
    for index, state in enumerate(states):
        video = VideoFile(folder / f"{index}.mp4", folder, 100, index)
        copy = 60 if state is FileState.COMPRESSED else None
        files.append(FileStatus(FileAnalysis(video), state, output_bytes=copy))
    return LibraryOverview(
        layout,
        layout.out_dir,
        tuple(files),
        games_of(files, layout),
        scanned_at=datetime.now().astimezone(),
    )


def entry(layout: Layout, state: State, *, out: Path | None = None) -> Entry:
    """An original of 100 bytes, replaced by a copy of 60 from `out`."""
    out = out or layout.out_dir
    here = str(layout.sources[0].path / "Anno" / "r.mp4")
    output = str(out / "Anno" / "r.mp4")
    return Entry("1", here, here, here, output, 100, 60, 0, "2026-12-01T00:00:00+00:00", state)


def states(found: Journey) -> tuple[StepState, StepState, StepState, StepState]:
    return found.add.state, found.review.state, found.compress.state, found.free.state


C, R, T, F = FileState.COMPRESSED, FileState.REPLACED, FileState.TO_DO, FileState.FAILED
S, X, U = FileState.SKIPPED, FileState.CONFLICT, FileState.UNREADABLE

# clips of the scan (None: no scan), entries, days -> states of the four steps, next
TABLE: list[
    tuple[str, Sequence[FileState] | None, Sequence[State], int | None, tuple[StepState, ...], Next]
] = [
    ("not scanned", None, [], None, (DONE, NOT_STARTED, NOT_STARTED, NOT_STARTED), Next.REVIEW),
    ("to do", [T, C], [], None, (DONE, DONE, NOT_STARTED, NOT_STARTED), Next.COMPRESS),
    ("compressed", [C, S], [], None, (DONE, DONE, DONE, NOT_STARTED), Next.FREE_UP),
    ("some replaced", [C, R], [State.REPLACED], 30, (DONE, DONE, DONE, IN_PROGRESS), Next.FREE_UP),
    ("held, no days", [C, R], [State.REPLACED], None, (DONE, DONE, DONE, NEEDS_YOU), Next.FREE_UP),
    ("held, days set", [R], [State.REPLACED], 30, (DONE, DONE, DONE, DONE), Next.ALL_DONE),
    ("deleted", [R], [State.PURGED], None, (DONE, DONE, DONE, DONE), Next.ALL_DONE),
    ("restored", [S], [State.RESTORED], None, (DONE, DONE, DONE, NOT_STARTED), Next.ALL_DONE),
    ("failed only", [F, S], [], None, (DONE, DONE, NEEDS_YOU, NOT_STARTED), Next.COMPRESS),
    ("failed, ready", [F, C], [], None, (DONE, DONE, NEEDS_YOU, NOT_STARTED), Next.FREE_UP),
    ("blocked", [X, T], [], None, (DONE, NEEDS_YOU, NOT_STARTED, NOT_STARTED), Next.COMPRESS),
    ("unreadable", [U], [], None, (DONE, NEEDS_YOU, DONE, NOT_STARTED), Next.ALL_DONE),
]


@pytest.mark.parametrize(
    ("clips", "held", "days", "expected", "nxt"),
    [row[1:] for row in TABLE],
    ids=[row[0] for row in TABLE],
)
def test_states_and_next_step(
    tmp_path: Path,
    clips: Sequence[FileState] | None,
    held: Sequence[State],
    days: int | None,
    expected: tuple[StepState, ...],
    nxt: Next,
) -> None:
    layout = library(tmp_path)
    layout = Layout(layout.out_dir, layout.sources, retention_days=days)
    overview = None if clips is None else scanned(layout, *clips)
    found = journey(layout, overview, [entry(layout, s) for s in held])
    assert (states(found), found.next) == (expected, nxt)


def test_the_numbers(tmp_path: Path) -> None:
    layout = library(tmp_path)
    overview = scanned(layout, C, C, T, F, X, U)
    held = [entry(layout, State.REPLACED), entry(layout, State.PURGED)]
    elsewhere = entry(layout, State.REPLACED, out=tmp_path / "other library")
    found = journey(layout, overview, [*held, elsewhere])
    assert (found.add.games, found.add.folders) == (2, 1)
    assert (found.review.blocked, found.review.unreadable, found.review.checks) == (1, 1, 2)
    assert (found.compress.to_do, found.compress.failed) == (1, 1)
    free = found.free
    assert (free.ready, free.ready_bytes, free.replaced) == (2, 80, 2)
    assert (free.held_bytes, free.freed_bytes) == (100, 40)
    assert found.review.scanned_at == overview.scanned_at


def test_clips_on_another_drive_are_not_counted_as_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = library(tmp_path)
    monkeypatch.setattr(journey_module, "on_other_drive", lambda folder, out: True)
    found = journey(layout, scanned(layout, C))
    assert (found.free.ready, found.free.ready_bytes, found.free.apart_bytes) == (0, 0, 40)
    assert found.free.apart == (layout.sources[0].path / "Anno",)
    assert found.next is Next.ALL_DONE


def test_similar_names_and_names_windows_cannot_use_need_an_answer(tmp_path: Path) -> None:
    layout = library(tmp_path, "Half-Life", "HalfLife")
    found = journey(layout, scanned(layout, T, game="HalfLife"))
    assert (found.review.similar, found.review.state) == (1, NEEDS_YOU)


def test_a_game_that_needs_a_name_is_one_thing_to_answer(tmp_path: Path) -> None:
    """Its clips are blocked for that reason, and a suggestion to merge it would name it."""
    base = library(tmp_path, "Anno", "Halo")
    root = base.sources[0].path
    # `Anno` was given the name `Halo`, so the folder `Halo` needs another one.
    layout = Layout(base.out_dir, base.sources, (Game(root / "Anno", "Halo"),))
    step = journey(layout, scanned(layout, X, game="Halo")).review
    assert (step.blocked, step.similar + step.unnamed, step.state) == (0, 1, NEEDS_YOU)
    apart = layout.with_kept_apart([(root / "Anno", root / "Halo")])
    step = journey(apart, scanned(apart, X, game="Halo")).review
    assert (step.blocked, step.similar, step.unnamed) == (0, 0, 1)


def test_nothing_listed_and_a_missing_folder(tmp_path: Path) -> None:
    empty = Layout((tmp_path / "out").resolve())
    found = journey(empty, None)
    assert (found.add.state, found.next) == (NOT_STARTED, Next.ADD_CLIPS)

    layout = library(tmp_path)
    gone = Source(tmp_path / "gone", Kind.GAME)
    found = journey(Layout(layout.out_dir, (*layout.sources, gone)), None)
    assert (found.add.state, found.add.missing) == (NEEDS_YOU, (gone.path,))


def test_a_library_on_a_missing_drive_is_not_an_empty_one() -> None:
    letter = next(x for x in reversed(string.ascii_uppercase) if not Path(f"{x}:/").exists())
    found = journey(Layout(Path(f"{letter}:/clipdump")), None)
    assert found.next is Next.LIBRARY_MISSING


@pytest.mark.parametrize("flag", ["interrupted", "legacy"])
def test_an_unfinished_update_comes_before_anything_else(tmp_path: Path, flag: str) -> None:
    base = library(tmp_path)
    layout = Layout(
        base.out_dir,
        base.sources,
        interrupted=flag == "interrupted",
        legacy_root=base.sources[0].path if flag == "legacy" else None,
    )
    assert journey(layout, scanned(layout, T)).next is Next.UPDATE


def test_a_scan_of_other_folders_is_out_of_date(tmp_path: Path) -> None:
    layout = library(tmp_path)
    overview = scanned(layout, T)
    assert journey(layout, overview).review.outdated is False

    recorded = layout.with_recorded([layout.sources[0].path / "Anno"])  # every compress does this
    assert recorded != layout and journey(recorded, overview).next is Next.COMPRESS

    renamed = layout.with_name(layout.sources[0].path / "Anno", "Anno 1800")
    added = Layout(layout.out_dir, (*layout.sources, Source(tmp_path / "x", Kind.GAME)))
    for changed in (renamed, added):
        found = journey(changed, overview)
        assert (found.review.outdated, found.review.state) == (True, NOT_STARTED)
        assert (found.compress.to_do, found.next) == (0, Next.REVIEW)

    # A saved scan that cannot be shown any more: the caller says there was one.
    assert journey(layout, None, scanned_before=True).review.outdated is True
    assert journey(layout, None).review.outdated is False
