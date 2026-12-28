"""What compressing has saved: by game, over time, and per run. Backs `stats` and the Savings
page.

UI-free and read-only. The aggregation functions are pure (snapshots in, figures out);
`build_report` is the thin layer that reads them from a vault, and `savings_of` works on a
scan (`overview.py`), which sees the files as they are now.

Snapshots are kept per game folder, and added up under the name each folder has today. So old
numbers follow when games are merged or separated.

A snapshot holds only the games a run looked at completely, so one snapshot is not the size of
everything. The history therefore keeps every game's last known numbers and adds them up at
each point in time.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from clipdump.core.overview import FileState, FileStatus, GameOverview
from clipdump.core.quarantine import Entry, State
from clipdump.core.sources import Layout
from clipdump.core.vault import GameSnapshot, RunRecord, Snapshot, Vault


class StatsError(Exception):
    """The request cannot be answered (for example, an unknown game)."""


@dataclass(frozen=True, slots=True)
class HistoryPoint:
    """Where everything stood after one run, summed over the selected games."""

    taken_at: datetime
    totals: GameSnapshot
    library_change: int | None  # source bytes vs the point before; None for the oldest


@dataclass(frozen=True, slots=True)
class StatsReport:
    taken_at: datetime  # of the latest snapshot
    parts: tuple[tuple[GameSnapshot, ...], ...]  # per selected game, the last of each folder
    totals: GameSnapshot
    history: tuple[HistoryPoint, ...]  # newest first
    runs: tuple[RunRecord, ...]  # compress runs, newest first, that worked on these games

    @property
    def games(self) -> tuple[GameSnapshot, ...]:
        """One row per game: its folders added up. `folder` is the first of them."""
        return tuple(map(add_up, self.parts))

    @property
    def elapsed(self) -> float:
        """Seconds spent encoding and checking, over all runs."""
        return sum(run.elapsed for run in self.runs)


def total(games: Iterable[GameSnapshot], name: str = "Total") -> GameSnapshot:
    """Sum per-game rows into one row."""
    rows = list(games)
    return GameSnapshot(
        game=name,
        files=sum(g.files for g in rows),
        source_bytes=sum(g.source_bytes for g in rows),
        compressed_files=sum(g.compressed_files for g in rows),
        compressed_source_bytes=sum(g.compressed_source_bytes for g in rows),
        output_bytes=sum(g.output_bytes for g in rows),
        skipped=sum(g.skipped for g in rows),
        larger=sum(g.larger for g in rows),
        failed=sum(g.failed for g in rows),
        replaced_files=sum(g.replaced_files for g in rows),
        replaced_source_bytes=sum(g.replaced_source_bytes for g in rows),
        replaced_bytes=sum(g.replaced_bytes for g in rows),
    )


def add_up(folders: Sequence[GameSnapshot]) -> GameSnapshot:
    """The folders of one game as one row."""
    return replace(total(folders, folders[0].game), folder=folders[0].folder)


def by_game(rows: Iterable[GameSnapshot], layout: Layout | None) -> list[tuple[GameSnapshot, ...]]:
    """Rows of game folders, put together by game. Without a layout the names are those of
    long ago, which say nothing about today's games, so every row stays alone."""
    found: dict[str, list[GameSnapshot]] = {}
    for index, row in enumerate(rows):
        alone = layout is None or not row.folder or layout.name_of(Path(row.folder)).problem
        found.setdefault(f"/{index}" if alone else row.game.casefold(), []).append(row)
    return [tuple(group) for group in found.values()]


def _is_called(name: str, game: str | None) -> bool:
    return game is not None and name.casefold() == game.casefold()


def select_games(games: Iterable[GameSnapshot], game: str | None) -> list[GameSnapshot]:
    """All games, or just the one named `game` (case-insensitive)."""
    if game is None:
        return list(games)
    return [g for g in games if _is_called(g.game, game)]


def _key(game: GameSnapshot, root: str) -> str:
    """What tells two games apart: their folder. Snapshots by clipdump 0.4 only have a name
    within a library root, where clips lying loose in the root carried the root's own name."""
    if game.folder or not root:
        return game.folder or game.game
    return root if game.game == Path(root).name else str(Path(root) / game.game)


def place(snapshots: Iterable[Snapshot], layout: Layout) -> list[Snapshot]:
    """The snapshots with every row under the game folder and name it has today.

    Games that are no longer in the source folders are left out. In a library root that was
    really one game, clipdump 0.4 counted each subfolder as a game; those rows are added up.
    """
    names: dict[str, str | None] = {}

    def name_of(folder: Path) -> str | None:
        key = str(folder)
        if key not in names:
            owner = layout.owner(folder)
            # Deleted while its source folder is there: gone. A missing source folder may just
            # be an unplugged drive, so its games keep their last numbers.
            gone = owner is None or (owner.path.exists() and not folder.exists())
            names[key] = None if gone else layout.name_of(folder).name
        return names[key]

    placed: list[Snapshot] = []
    for snapshot in snapshots:
        rows: dict[str, list[GameSnapshot]] = {}
        for row in snapshot.games:
            folder = layout.game_folder(Path(_key(row, snapshot.source_root)))
            if folder is not None and name_of(folder) is not None:
                rows.setdefault(str(folder), []).append(row)
        games = tuple(
            replace(total(group, names[folder] or ""), folder=folder)
            for folder, group in rows.items()
        )
        placed.append(replace(snapshot, games=games))
    return placed


def _states(snapshots: Sequence[Snapshot]) -> list[tuple[Snapshot, dict[str, GameSnapshot]]]:
    """Each snapshot (newest first) with every game's last known numbers at that time."""
    known: dict[str, tuple[str, GameSnapshot]] = {}
    states: list[tuple[Snapshot, dict[str, GameSnapshot]]] = []
    for snapshot in reversed(snapshots):
        root = snapshot.source_root
        if root:  # clipdump 0.4 always saw a whole library root: what is missing had gone
            known = {key: kept for key, kept in known.items() if kept[0] != root}
        known |= {_key(game, root): (root, game) for game in snapshot.games}
        states.append((snapshot, {key: game for key, (_, game) in known.items()}))
    return states[::-1]


def history(snapshots: Sequence[Snapshot], game: str | None = None) -> list[HistoryPoint]:
    """One point per snapshot (newest first), with the change in size since the one before it.
    With `game`, only the snapshots in which that game appears."""
    selected = [
        (snapshot, select_games(state.values(), game))
        for snapshot, state in _states(snapshots)
        if game is None or select_games(snapshot.games, game)
    ]
    points: list[HistoryPoint] = []
    for index, (snapshot, games) in enumerate(selected):
        totals = total(games)
        older = selected[index + 1][1] if index + 1 < len(selected) else None
        change = None if older is None else totals.source_bytes - total(older).source_bytes
        points.append(HistoryPoint(snapshot.taken_at, totals, change))
    return points


def _within(folder: str, source: Path | None) -> bool:
    return source is None or (bool(folder) and Path(folder).is_relative_to(source))


def build_report(
    vault: Vault,
    layout: Layout | None = None,
    *,
    game: str | None = None,
    source: Path | None = None,
    history_limit: int | None = 10,
) -> StatsReport | None:
    """Stats over all source folders, or only over `game` (its name) or the games inside
    `source` (a folder). None if there are no snapshots.

    `layout` gives games their current names and leaves out those no longer listed; without it
    (only a vault file at hand) everything recorded counts. Raises StatsError for an unknown
    `game`.
    """
    snapshots = vault.snapshots()
    if layout is not None:
        snapshots = place(snapshots, layout)
    if source is not None:
        snapshots = [
            replace(s, games=tuple(g for g in s.games if _within(_key(g, s.source_root), source)))
            for s in snapshots
        ]
    snapshots = [s for s in snapshots if s.games]
    if not snapshots:
        return None
    everything = list(_states(snapshots)[0][1].values())
    selected = select_games(everything, game)
    if game is not None and not selected:
        known = ", ".join(sorted({g.game for g in everything}, key=str.casefold))
        raise StatsError(f"no game named {game!r} in the snapshots (games: {known})")
    folders = {g.folder for g in selected if g.folder}
    parts = [
        tuple(sorted(group, key=lambda g: g.folder.casefold()))
        for group in by_game(selected, layout)
    ]
    parts.sort(key=lambda group: (-total(group).source_bytes, group[0].game.casefold()))
    runs = [
        run
        for run in vault.compress_runs()
        if (game is None and source is None)
        or any(
            folder in folders or (not folder and _is_called(name, game))
            for name, folder in run.games
        )
    ]
    return StatsReport(
        taken_at=snapshots[0].taken_at,
        parts=tuple(parts),
        totals=total(selected),
        history=tuple(history(snapshots, game)[:history_limit]),
        runs=tuple(runs),
    )


# --- The numbers on the Savings page ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Savings:
    """`saved` is always `freed` plus `waiting`."""

    clips: int
    compressed: int
    original_bytes: int  # of the compressed clips
    copy_bytes: int  # of their copies
    freed: int  # the part whose originals are replaced and deleted
    can_save: int = 0  # estimate, for the clips not compressed yet
    to_do: int = 0  # how many clips that is

    @property
    def saved(self) -> int:
        return self.original_bytes - self.copy_bytes

    @property
    def waiting(self) -> int:
        return self.saved - self.freed

    @property
    def reduction(self) -> float:
        """Average size reduction, 0 to 1."""
        return self.saved / self.original_bytes if self.original_bytes else 0.0


def savings_of(files: Iterable[FileStatus]) -> Savings:
    """From a scan: the files as they are now."""
    items = list(files)
    copies = [f for f in items if f.state is FileState.COMPRESSED]
    swapped = [f for f in items if f.state is FileState.REPLACED]
    return Savings(
        clips=len(items),
        compressed=len(copies) + len(swapped),
        original_bytes=sum(f.video.size_bytes for f in copies)
        + sum(f.original_bytes or 0 for f in swapped),
        copy_bytes=sum(f.output_bytes or 0 for f in copies)
        + sum(f.video.size_bytes for f in swapped),
        freed=sum(f.saved_bytes for f in swapped if f.original_deleted),
        can_save=sum(f.estimated_saving for f in items),
        to_do=sum(f.state is FileState.TO_DO for f in items),
    )


def total_savings(parts: Iterable[Savings]) -> Savings:
    rows = list(parts)
    return Savings(
        clips=sum(s.clips for s in rows),
        compressed=sum(s.compressed for s in rows),
        original_bytes=sum(s.original_bytes for s in rows),
        copy_bytes=sum(s.copy_bytes for s in rows),
        freed=sum(s.freed for s in rows),
        can_save=sum(s.can_save for s in rows),
        to_do=sum(s.to_do for s in rows),
    )


def savings_of_report(report: StatsReport, entries: Iterable[Entry]) -> Savings:
    """From the last snapshots plus the quarantine manifests, without scanning."""
    t = report.totals
    folders = {g.folder for part in report.parts for g in part}
    saved = t.saved_bytes
    freed = sum(
        e.original_bytes - e.replacement_bytes
        for e in entries
        if e.state == State.PURGED
        and any(f and Path(e.original).is_relative_to(f) for f in folders)
        and Path(e.replacement).exists()
    )
    return Savings(
        clips=t.files,
        compressed=t.compressed_files + t.replaced_files,
        original_bytes=t.compressed_source_bytes + t.replaced_source_bytes,
        copy_bytes=t.output_bytes + t.replaced_bytes,
        freed=min(freed, saved),
    )


# The groups every clip falls into, for "Clips by status".
STATUS_GROUPS: Mapping[str, tuple[FileState, ...]] = {
    "Not compressed yet": (FileState.TO_DO,),
    "Compressed, original still there": (FileState.COMPRESSED,),
    "Compressed, original replaced": (FileState.REPLACED,),
    "Already small enough": (FileState.SKIPPED,),
    "Excluded": (FileState.EXCLUDED,),
    "Did not get smaller": (FileState.LARGER,),
    "Failed or blocked": (FileState.FAILED, FileState.CONFLICT, FileState.UNREADABLE),
}


def count_by_status(files: Iterable[FileStatus]) -> dict[str, int]:
    states = [f.state for f in files]
    return {label: sum(1 for s in states if s in group) for label, group in STATUS_GROUPS.items()}


@dataclass(frozen=True, slots=True)
class GameSavings:
    """One game on the Savings page."""

    folders: tuple[str, ...]
    game: str
    savings: Savings
    larger: int
    failed: int

    @property
    def folder(self) -> str:
        """Its first folder: what a list can know the game by."""
        return next(iter(self.folders), "")


def savings_by_game(
    games: Iterable[GameOverview], files: Iterable[FileStatus]
) -> list[GameSavings]:
    """Per game, from a scan."""
    by_folder: dict[Path, list[FileStatus]] = {}
    for status in files:
        by_folder.setdefault(status.video.game_folder, []).append(status)
    return [
        GameSavings(
            tuple(map(str, g.folders)),
            g.game,
            savings_of(f for folder in g.folders for f in by_folder.get(folder, [])),
            g.larger,
            g.failed,
        )
        for g in games
    ]


def savings_by_game_of_report(report: StatsReport, entries: Iterable[Entry]) -> list[GameSavings]:
    """Per game, from the last snapshots, without scanning."""
    held = list(entries)
    return [
        GameSavings(
            tuple(g.folder for g in part),
            part[0].game,
            savings_of_report(replace(report, parts=(part,), totals=total(part)), held),
            sum(g.larger for g in part),
            sum(g.failed for g in part),
        )
        for part in report.parts
    ]
