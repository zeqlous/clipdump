"""Storage statistics from the vault's snapshots: by game, and over time. Backs `stats`.

UI-free and read-only. The aggregation functions are pure (snapshots in, figures out);
`build_report` is the thin layer that reads them from a vault.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from clipdump.core.vault import GameSnapshot, Snapshot, Vault


class StatsError(Exception):
    """The request cannot be answered (for example, an unknown game)."""


@dataclass(frozen=True, slots=True)
class HistoryPoint:
    """One snapshot, summed over the selected games."""

    taken_at: datetime
    totals: GameSnapshot
    library_change: int | None  # source bytes vs the previous snapshot; None for the oldest


@dataclass(frozen=True, slots=True)
class StatsReport:
    source_root: str
    other_roots: tuple[str, ...]  # other libraries this vault has snapshots for
    taken_at: datetime  # of the latest snapshot
    games: tuple[GameSnapshot, ...]  # from the latest snapshot, filtered
    totals: GameSnapshot
    history: tuple[HistoryPoint, ...]  # newest first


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
    )


def select_games(games: Iterable[GameSnapshot], game: str | None) -> list[GameSnapshot]:
    """All games, or just the one named `game` (case-insensitive)."""
    if game is None:
        return list(games)
    wanted = game.casefold()
    return [g for g in games if g.game.casefold() == wanted]


def history(snapshots: Sequence[Snapshot], game: str | None = None) -> list[HistoryPoint]:
    """One point per snapshot (newest first), with the change in library size since the one
    before it. With `game`, snapshots in which that game does not appear are left out."""
    selected = [(s, select_games(s.games, game)) for s in snapshots]
    selected = [(s, games) for s, games in selected if games]
    points: list[HistoryPoint] = []
    for index, (snapshot, games) in enumerate(selected):
        totals = total(games)
        older = selected[index + 1][1] if index + 1 < len(selected) else None
        change = None if older is None else totals.source_bytes - total(older).source_bytes
        points.append(HistoryPoint(snapshot.taken_at, totals, change))
    return points


def build_report(
    vault: Vault, *, game: str | None = None, history_limit: int = 10
) -> StatsReport | None:
    """Stats for the library of the most recent snapshot. None if there are no snapshots.

    If that run covered only a subfolder of a library that also has snapshots, the outermost
    such library is reported, so one game's run is not shown as the whole collection.

    Raises StatsError if `game` is not in the latest snapshot.
    """
    roots = vault.source_roots()  # most recent first
    if not roots:
        return None
    containing = [r for r in roots if Path(roots[0]).is_relative_to(r)]  # includes itself
    root = min(containing, key=lambda r: len(Path(r).parts))
    # One extra snapshot so the oldest listed row still gets a "change since" figure.
    snapshots = vault.snapshots(root, limit=max(history_limit, 1) + 1)
    latest = snapshots[0]
    games = select_games(latest.games, game)
    if game is not None and not games:
        known = ", ".join(g.game for g in latest.games)
        raise StatsError(f"no game named {game!r} in the latest snapshot (games: {known})")
    return StatsReport(
        source_root=root,
        other_roots=tuple(r for r in roots if r != root),
        taken_at=latest.taken_at,
        games=tuple(games),
        totals=total(games),
        history=tuple(history(snapshots, game)[:history_limit]),
    )
