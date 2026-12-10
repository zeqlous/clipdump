"""Stats page: storage by game and over time, from the vault's snapshots (like `clipdump
stats`). Read-only: the vault is opened read-only and never created here."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from clipdump.core.cancel import CancelToken
from clipdump.core.stats import StatsReport, build_report
from clipdump.core.units import format_size
from clipdump.core.vault import Vault, default_vault_path
from clipdump.gui.history_chart import HistoryChart, Line
from clipdump.gui.pages.base import Page, heading, hint
from clipdump.gui.session import Session
from clipdump.gui.tasks import Report
from clipdump.gui.widgets import (
    Cell,
    accent,
    count_cell,
    fill_table,
    make_table,
    second_series,
    size_cell,
)

GAME_HEADERS = [
    "Game",
    "Files",
    "Size",
    "Compressed",
    "Output size",
    "Potential saving",
    "Skipped",
    "Larger",
    "Failed",
]
HISTORY_HEADERS = ["Snapshot", "Files", "Library size", "Compressed", "Potential saving", "Change"]
HISTORY_LIMIT = 100  # snapshots read for the chart


@dataclass(frozen=True, slots=True)
class StatsView:
    vault: Path
    report: StatsReport | None  # None: the vault has no snapshots yet
    all_games: tuple[str, ...]  # of the latest snapshot, for the filter


def read_stats(out_dir: Path, game: str | None, _token: CancelToken, _r: Report) -> StatsView:
    path = default_vault_path(out_dir)
    vault = Vault.open_readonly(path)
    if vault is None:
        raise ValueError(f"no vault at {path} yet: compress into this output folder first")
    with vault:
        everything = build_report(vault, history_limit=HISTORY_LIMIT)
        names = tuple(g.game for g in everything.games) if everything else ()
        report = everything
        if game is not None and game in names:
            report = build_report(vault, game=game, history_limit=HISTORY_LIMIT)
    return StatsView(path, report, names)


def _change(value: int | None) -> Cell:
    if value is None:
        return Cell("")
    sign = "+" if value > 0 else "-" if value < 0 else ""
    return Cell(f"{sign}{format_size(abs(value))}", value, numeric=True)


class StatsPage(Page):
    title = "Stats"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.view: StatsView | None = None

        self.game = QComboBox()
        self.game.addItem("All games", None)
        self.game.setMinimumWidth(180)
        self.game.activated.connect(lambda _i: self.refresh())
        self.reload = QPushButton("Reload")
        self.reload.clicked.connect(self.refresh)
        self.where = QLabel()
        self.where.setWordWrap(True)
        self.where.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        self.games = make_table(GAME_HEADERS, stretch=0)
        self.totals = QLabel()
        self.chart = HistoryChart()
        self.chart.empty_text = "No snapshots yet: one is taken after each complete compress run."
        self.history = make_table(HISTORY_HEADERS)

        top = QHBoxLayout()
        top.addWidget(QLabel("Show:"))
        top.addWidget(self.game)
        top.addWidget(self.reload)
        top.addStretch()

        upper = QWidget()
        upper_layout = QVBoxLayout(upper)
        upper_layout.setContentsMargins(0, 0, 0, 0)
        upper_layout.addWidget(self.games, 1)
        upper_layout.addWidget(self.totals)
        lower = QSplitter(Qt.Orientation.Horizontal)
        lower.addWidget(self.chart)
        lower.addWidget(self.history)
        lower.setSizes([540, 580])
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(upper)
        split.addWidget(lower)
        split.setSizes([240, 440])

        layout = QVBoxLayout(self)
        layout.addWidget(heading("Stats"))
        layout.addWidget(
            hint(
                "From the vault's snapshots, taken at the end of each complete compress run. "
                "Potential saving: what replacing the compressed originals would free "
                "(originals are kept until you replace them)."
            )
        )
        layout.addLayout(top)
        layout.addWidget(self.where)
        layout.addWidget(split, 1)

        self.busy_changed.connect(lambda busy: self.reload.setEnabled(not busy))
        session.folders_changed.connect(self._folders_changed)
        session.library_changed.connect(self.refresh)

    def _folders_changed(self) -> None:
        self.game.clear()
        self.game.addItem("All games", None)
        self.refresh()

    def refresh(self) -> None:
        out = self.session.out_dir
        if out is None:
            self._show_message("Choose an output folder on the Library page first.")
            return
        if self.busy:
            return
        game = self.game.currentData()
        self.start(lambda t, r: read_stats(out, game, t, r), self._show, on_failed=self._failed)

    def _show_message(self, text: str) -> None:
        self.view = None
        self.where.setText(text)
        fill_table(self.games, [])
        fill_table(self.history, [])
        self.totals.setText("")
        self.chart.set_data([], [])

    def _failed(self, exc: object) -> None:
        if isinstance(exc, ValueError):
            text = str(exc)
            self._show_message(text[:1].upper() + text[1:] + ".")
            return
        self._show_message("The vault could not be read.")
        self.show_error(exc)

    def _fill_filter(self, names: tuple[str, ...]) -> None:
        chosen = self.game.currentData()
        self.game.blockSignals(True)
        self.game.clear()
        self.game.addItem("All games", None)
        for name in names:
            self.game.addItem(name, name)
        self.game.setCurrentIndex(max(self.game.findData(chosen), 0) if chosen else 0)
        self.game.blockSignals(False)

    def _show(self, view: object) -> None:
        assert isinstance(view, StatsView)
        self.view = view
        self._fill_filter(view.all_games)
        report = view.report
        if report is None:
            self._show_message(
                f"Vault: {view.vault}\nNo snapshots yet: one is taken after each complete "
                "compress run."
            )
            return
        taken = report.taken_at.astimezone().strftime("%Y-%m-%d %H:%M")
        text = f"Library: {report.source_root}    Latest snapshot: {taken}"
        if report.other_roots:
            text += (
                f"\nThis vault also has snapshots for {len(report.other_roots)} other "
                "folder(s); showing the most recent one."
            )
        self.where.setText(text)

        fill_table(
            self.games,
            [
                [
                    Cell(g.game),
                    count_cell(g.files),
                    size_cell(g.source_bytes),
                    count_cell(g.compressed_files),
                    size_cell(g.output_bytes),
                    size_cell(g.saved_bytes),
                    count_cell(g.skipped),
                    count_cell(g.larger),
                    count_cell(g.failed),
                ]
                for g in report.games
            ],
        )
        t = report.totals
        share = t.compressed_source_bytes / t.source_bytes if t.source_bytes else 0.0
        self.totals.setText(
            f"Total: {t.files} file(s), {format_size(t.source_bytes)}; {t.compressed_files} "
            f"compressed ({share:.0%} of the size), potential saving "
            f"{format_size(t.saved_bytes)}."
        )

        points = list(reversed(report.history))  # oldest first for the chart
        self.chart.set_data(
            [p.taken_at for p in points],
            [
                Line("Library size", tuple(p.totals.source_bytes for p in points), accent),
                Line(
                    "Potential saving",
                    tuple(p.totals.saved_bytes for p in points),
                    second_series,
                ),
            ],
        )
        fill_table(
            self.history,
            [
                [
                    Cell(p.taken_at.astimezone().strftime("%Y-%m-%d %H:%M"), p.taken_at),
                    count_cell(p.totals.files),
                    size_cell(p.totals.source_bytes),
                    count_cell(p.totals.compressed_files),
                    size_cell(p.totals.saved_bytes),
                    _change(p.library_change),
                ]
                for p in report.history
            ],
        )
