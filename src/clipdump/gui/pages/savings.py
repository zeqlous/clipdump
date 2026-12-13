"""Savings page: what compressing has saved, per game and over time.

The numbers about files come from the last scan of the Overview page; before the first scan,
from the last recorded run. Time, runs and the chart come from the vault, opened read-only and
never created here. Nothing on this page decides what counts as done.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtWidgets import QComboBox

from clipdump.core.cancel import CancelToken
from clipdump.core.overview import LibraryOverview, games_of
from clipdump.core.presets import Encoder
from clipdump.core.quarantine import Entry, load_entries
from clipdump.core.sources import Layout
from clipdump.core.stats import (
    STATUS_GROUPS,
    GameSavings,
    Savings,
    StatsError,
    StatsReport,
    build_report,
    count_by_status,
    savings_by_game,
    savings_by_game_of_report,
    total_savings,
)
from clipdump.core.vault import RunRecord, Vault, default_vault_path
from clipdump.gui.charts import HistoryChart, Line, ShareBar
from clipdump.gui.controls import (
    Segments,
    Tile,
    card,
    column,
    combo,
    legend,
    notice,
    row,
    text,
    tiles,
)
from clipdump.gui.pages.base import Page
from clipdump.gui.session import Session
from clipdump.gui.table import Cell, Column, Row, Table, table_card
from clipdump.gui.tasks import Report
from clipdump.gui.theme import XL, XS, L, M, S
from clipdump.gui.words import ENCODERS, moment, plural, size, span

PURPOSE = "What compressing has saved, per game and over time."
UNKNOWN = "not recorded"
HISTORY_LIMIT = 200  # points in the chart
GAME_COLUMNS = [
    Column("Game", stretch=True),
    Column("Clips", "number", drop=2),
    Column("Compressed", "number"),
    Column("Saved", "number"),
    Column("Smaller by", "number"),
    Column("Can still save", "number"),
    Column("Not smaller", "number", drop=1),
    Column("Failed", "number"),
]
RUN_COLUMNS = [
    Column("Started"),
    Column("Games", stretch=True),
    Column("Compressed", "number"),
    Column("Saved", "number"),
    Column("Time", "number"),
    Column("Quality", drop=2),
    Column("Encoder", drop=1),
    Column("Result"),
]


@dataclass(frozen=True, slots=True)
class Records:
    """What the vault knows, for the chosen folder and game."""

    exists: bool  # there is a vault
    report: StatsReport | None  # None: nothing recorded (for this choice)
    games: tuple[GameSavings, ...]  # as of the last runs


def read_records(
    layout: Layout, source: Path | None, game: str | None, _token: CancelToken, _report: Report
) -> Records:
    vault = Vault.open_readonly(default_vault_path(layout.out_dir))
    if vault is None:
        return Records(False, None, ())
    with vault:
        try:
            report = build_report(
                vault, layout, game=game, source=source, history_limit=HISTORY_LIMIT
            )
        except StatsError:  # no run has seen this game yet
            report = None
    if report is None:
        return Records(True, None, ())
    return Records(True, report, tuple(savings_by_game_of_report(report, _entries(layout))))


def _entries(layout: Layout) -> list[Entry]:
    try:
        return load_entries(layout.out_dir)
    except Exception:  # a damaged manifest is the Quarantine page's to report
        return []


class SavingsPage(Page):
    title = "Savings"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.records: Records | None = None
        self._stale = True

        self.folder = combo([("All folders", "")], self._folder_chosen, width=180)
        self.game = combo([("All games", "")], self._chosen, width=260)
        self.problem_text = text("", wrap=True)
        self.problem = notice("Past runs are missing", self.problem_text)
        self.problem.hide()

        self.saved = Tile("Saved so far", "copies compared with originals")
        self.freed = Tile("Already free on your disk", "originals replaced and deleted")
        self.waiting = Tile("Waiting for you", "free once originals are deleted")
        self.can_save = Tile("Can still save (estimate)")
        self.reduction = Tile("Average size reduction")
        self.compressed = Tile("Clips compressed")
        self.time = Tile("Time spent compressing", "encoding and checking")
        self.runs_tile = Tile("Compress runs")

        self.chart = HistoryChart()
        chart_card = card(
            row(
                text("Over time", "strong"),
                None,
                legend(("second", "Size on disk"), ("done", "Saved so far")),
            ),
            (self.chart, 1),
        )
        self.counts = {label: text("0", "strong") for label in STATUS_GROUPS}
        self.bars = {label: ShareBar() for label in STATUS_GROUPS}
        self.status_note = text("Counted once the Overview has scanned your clips.", "small")
        status_card = card(
            text("Clips by status", "strong"),
            *(
                column(row(text(label), None, self.counts[label]), self.bars[label], gap=XS)
                for label in STATUS_GROUPS
            ),
            self.status_note,
            None,
            gap=M,
        )

        self.view = Segments([("Per game", "games"), ("Runs", "runs")])
        self.view.changed.connect(lambda _v: self._show_view())
        self.games = Table(GAME_COLUMNS, sort=(3, True), full=True, empty="No clips yet.")
        self.runs = Table(
            RUN_COLUMNS, sort=(0, True), full=True, empty="No compress run is recorded yet."
        )
        self.games_card = table_card(self.games)
        self.runs_card = table_card(self.runs)

        self.compose(
            self.title,
            PURPOSE,
            self.problem,
            column(
                tiles(self.saved, self.freed, self.waiting, self.can_save),
                tiles(self.reduction, self.compressed, self.time, self.runs_tile),
                gap=L,
            ),
            row((chart_card, 3), (status_card, 2), gap=L),
            column(row(self.view, None), self.games_card, self.runs_card, gap=M),
            right=(self.folder, S, self.game),
            gap=XL,
        )
        session.overview_changed.connect(self._outdated)
        session.library_changed.connect(self._outdated)
        session.folders_changed.connect(self._outdated)
        self._show_view()
        self._show()

    # --- Reading ---

    def _outdated(self) -> None:
        self._stale = True
        if self.isVisible():
            self.refresh()

    def refresh(self) -> None:
        if self._stale:
            self._read()

    def _read(self) -> None:
        if not self.session.ready:
            self._stale = False
            self.records = None
            self._say("Choose your folders first, on the Folders page.")
            self._show()
            return
        if self.busy:
            self.when_idle(self._read)
            return
        self._stale = False
        self._fill_filters()
        layout, source, game = self.session.layout, self._source(), self._game_name()
        self.start(
            lambda t, r: read_records(layout, source, game, t, r),
            self._read_done,
            on_failed=self._read_failed,
        )

    def _read_done(self, records: object) -> None:
        assert isinstance(records, Records)
        self.records = records
        self._say(
            ""
            if records.exists
            else "clipdump's log of past runs is not in the output folder, or nothing was "
            "compressed yet. The numbers about your clips are still right."
        )
        self._fill_filters()
        self._show()

    def _read_failed(self, exc: object) -> None:
        self.records = None
        self._say(f"The log of past runs could not be read: {exc}")
        self._show()

    def _say(self, why: str) -> None:
        self.problem_text.setText(why)
        self.problem.setVisible(bool(why))

    # --- Filters ---

    def _source(self) -> Path | None:
        value = str(self.folder.currentData() or "")
        return Path(value) if value else None

    def _game_name(self) -> str | None:
        return self.game.currentText() if self.game.currentData() else None

    def _folder_chosen(self) -> None:
        self.game.blockSignals(True)
        self.game.setCurrentIndex(0)
        self.game.blockSignals(False)
        self._chosen()

    def _chosen(self) -> None:
        self._read()

    def _fill_filters(self) -> None:
        layout, source = self.session.layout, self._source()
        _fill(self.folder, "All folders", [(s.path.name or str(s.path), str(s.path))
                                           for s in layout.sources])  # fmt: skip
        self.folder.setVisible(len(layout.sources) > 1)
        overview = self.session.overview
        if overview is not None:
            games = [(g.game, str(g.folder)) for g in overview.games
                     if any(self._inside(f, source) for f in g.folders)]  # fmt: skip
        elif self.records is not None and self._game_name() is None:
            games = [(g.game, g.folder) for g in self.records.games
                     if any(self._inside(Path(f), source) for f in g.folders)]  # fmt: skip
        else:
            return
        _fill(self.game, "All games", sorted(games, key=lambda g: g[0].casefold()))

    def _inside(self, folder: Path, source: Path | None) -> bool:
        if source is None:
            return True
        owner = self.session.layout.owner(folder)
        return owner is not None and owner.path == source

    # --- Showing ---

    def _rows(self, overview: LibraryOverview | None) -> list[GameSavings]:
        chosen, source = str(self.game.currentData() or ""), self._source()
        if overview is None:
            found = list(self.records.games) if self.records is not None else []
            name = self._game_name()
            return [
                g
                for g in found
                if (name is None or g.game == name)
                and any(self._inside(Path(f), source) for f in g.folders)
            ]
        # Counted again from the clips: only those in the chosen source folder, and a game can
        # have clips in others.
        files = [f for f in overview.files if self._inside(f.video.game_folder, source)]
        if chosen:
            game = overview.game_with(Path(chosen))
            files = [f for f in files if game is not None and f.video.game_folder in game.folders]
        return savings_by_game(games_of(files, overview.layout), files)

    def _show(self) -> None:
        overview = self.session.overview if self.session.ready else None
        games = self._rows(overview)
        everything = total_savings(g.savings for g in games)
        when = overview.scanned_at if overview is not None else None
        self.purpose_label.setText(
            PURPOSE if when is None else f"{PURPOSE} Scanned {moment(when)}."
        )
        self._show_tiles(everything, len(games), overview is not None)
        self._show_status(overview, {folder for g in games for folder in g.folders})
        self._show_games(games, everything, overview is not None)
        self._show_runs()

    def _show_tiles(self, all_games: Savings, games: int, scanned: bool) -> None:
        self.saved.show_value(size(all_games.saved))
        self.freed.show_value(size(all_games.freed))
        self.waiting.show_value(size(all_games.waiting))
        todo = plural(all_games.to_do, "clip") + " not compressed yet"
        self.can_save.show_value(
            size(all_games.can_save) if scanned else "...",
            todo if scanned else "known after a scan",
        )
        self.reduction.show_value(
            f"{all_games.reduction:.0%}",
            f"{size(all_games.original_bytes)} became {size(all_games.copy_bytes)}",
        )
        self.compressed.show_value(
            f"{all_games.compressed:,}", f"of {all_games.clips:,} in {plural(games, 'game')}"
        )
        records = self.records
        report = records.report if records is not None else None
        if records is None or not records.exists:
            self.time.show_value(UNKNOWN)
            self.runs_tile.show_value(UNKNOWN, "")
            return
        runs = report.runs if report is not None else ()
        self.time.show_value(span(sum(r.elapsed for r in runs)))
        last = f"last one on {_day(runs[0])}" if runs else "none so far"
        self.runs_tile.show_value(f"{len(runs):,}", last)

    def _show_status(self, overview: LibraryOverview | None, folders: set[str]) -> None:
        files = overview.files if overview is not None else ()
        counts = count_by_status(f for f in files if str(f.video.game_folder) in folders)
        most = max(counts.values(), default=0)
        for label, count in counts.items():
            self.counts[label].setText(f"{count:,}")
            self.bars[label].set_share(count / most if most else 0)
        self.status_note.setVisible(overview is None)

    def _show_games(self, games: Sequence[GameSavings], total: Savings, scanned: bool) -> None:
        rows = [_game_row(g, scanned) for g in games]
        if len(games) > 1:
            everything = GameSavings(
                (), "All games", total, sum(g.larger for g in games), sum(g.failed for g in games)
            )
            rows.insert(0, _game_row(everything, scanned, pinned=True))
        self.games.set_rows(rows)

    def _show_runs(self) -> None:
        report = self.records.report if self.records is not None else None
        self.runs.set_rows(_run_row(run) for run in (report.runs if report is not None else ()))
        points = list(reversed(report.history)) if report is not None else []
        if len(points) < 3:
            self.chart.set_data([], [])
            so_far = f" So far there {'is' if len(points) == 1 else 'are'} {len(points)}."
            self.chart.empty_text = "The chart starts after three compress runs." + so_far
            return
        self.chart.set_data(
            [p.taken_at for p in points],
            [
                Line("Size on disk", tuple(p.totals.source_bytes for p in points), "second"),
                Line("Saved so far", tuple(p.totals.saved_bytes for p in points), "done"),
            ],
        )

    def _show_view(self) -> None:
        self.games_card.setVisible(self.view.value == "games")
        self.runs_card.setVisible(self.view.value == "runs")


# --- Rows and words (pure) ---------------------------------------------------------------------


def _day(run: RunRecord) -> str:
    return run.started_at.astimezone().strftime("%Y-%m-%d")


def _game_row(g: GameSavings, scanned: bool, *, pinned: bool = False) -> Row:
    s = g.savings
    return Row(
        g.folder or "all",
        (
            Cell(g.game, tip="\n".join(g.folders)),
            Cell(f"{s.clips:,}", s.clips),
            Cell(f"{s.compressed:,}", s.compressed),
            Cell(size(s.saved), s.saved),
            Cell(f"{s.reduction:.0%}", s.reduction),
            Cell(size(s.can_save) if scanned else "...", s.can_save),
            Cell(f"{g.larger:,}", g.larger),
            Cell(f"{g.failed:,}", g.failed, tone="error" if g.failed else "text"),
        ),
        pinned=pinned,
    )


def _run_row(run: RunRecord) -> Row:
    names = [name for name, _folder in run.games]
    games = names[0] if names else "no clips"
    if len(names) > 1:
        games += f" and {len(names) - 1:,} more"
    if not run.finished:
        result = Cell("Stopped", tone="warn")
    elif run.interrupted:
        result = Cell("Cancelled", tone="warn")
    else:
        result = Cell("Finished", tone="good")
    known = run.encoder in {e.value for e in Encoder}
    encoder = ENCODERS[Encoder(run.encoder)] if known else run.encoder
    return Row(
        run.run_id,
        (
            Cell(run.started_at.astimezone().strftime("%Y-%m-%d %H:%M"), run.started_at),
            Cell(games, tip=", ".join(names)),
            Cell(f"{run.compressed:,}", run.compressed),
            Cell(size(run.saved_bytes), run.saved_bytes),
            Cell(span(run.elapsed), run.elapsed),
            Cell(run.preset.capitalize()),
            Cell(encoder[:1].upper() + encoder[1:]),
            result,
        ),
    )


def _fill(box: QComboBox, first: str, items: Sequence[tuple[str, str]]) -> None:
    """Fill a filter, keeping the choice if it is still there."""
    wanted = [(first, ""), *items]
    if [(box.itemText(i), box.itemData(i)) for i in range(box.count())] == wanted:
        return
    chosen = box.currentData()
    box.blockSignals(True)
    box.clear()
    for label, value in wanted:
        box.addItem(label, value)
    box.setCurrentIndex(max(box.findData(chosen), 0))
    box.blockSignals(False)
