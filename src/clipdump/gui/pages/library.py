"""Library page: choose the library and output folders, scan, and see where every game and
file stands. Reads only: scanning never writes anything (see core/overview.py)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from clipdump.core.cancel import CancelToken
from clipdump.core.overview import FileState, FileStatus, LibraryOverview, build_overview
from clipdump.core.presets import get_preset
from clipdump.core.sources import resolve_scope
from clipdump.core.units import format_bitrate, format_size
from clipdump.core.vault import Vault, default_vault_path
from clipdump.gui import dialogs
from clipdump.gui.pages.base import Page, heading, hint
from clipdump.gui.session import Session
from clipdump.gui.tasks import Report
from clipdump.gui.widgets import (
    Bar,
    Cell,
    PathPicker,
    SizeBars,
    count_cell,
    error_color,
    fill_table,
    make_table,
    size_cell,
    warning_color,
)

GAME_HEADERS = [
    "Game",
    "Files",
    "Size",
    "Est. saving",
    "Compressed",
    "Larger",
    "Failed",
    "Skipped",
]
FILE_HEADERS = ["File", "Codec", "Bitrate", "Size", "Status", "Detail"]


def scan_library(
    library: Path, out_dir: Path, preset_name: str, token: CancelToken, report: Report
) -> LibraryOverview:
    """The background work: build the overview, with the vault opened read-only for history.
    A vault that can't be opened only costs the history (the overview says so)."""
    vault = None
    warning = None
    try:
        vault = Vault.open_readonly(default_vault_path(out_dir))
    except Exception as exc:  # a broken vault must not stop the scan
        warning = f"could not open the vault ({exc}); past results are not shown"
    try:
        overview = build_overview(
            out_dir,
            get_preset(preset_name),
            layout=resolve_scope(out_dir, library).layout,
            vault=vault,
            on_file=lambda i, total, video: report((i, total, video.relative.as_posix())),
            cancel=token,
        )
    finally:
        if vault is not None:
            vault.close()
    if warning is not None and overview.vault_warning is None:
        overview = replace(overview, vault_warning=warning)
    return overview


class LibraryPage(Page):
    title = "Overview"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.library_picker = PathPicker(
            "Choose the library folder", placeholder="The folder your clips are in"
        )
        self.out_picker = PathPicker(
            "Choose the output folder", placeholder="Where compressed copies go (never the same)"
        )
        self.library_picker.set_path(session.library)
        self.out_picker.set_path(session.out_dir)
        self.library_picker.changed.connect(self._folders_edited)
        self.out_picker.changed.connect(self._folders_edited)

        self.scan_button = QPushButton("Scan")
        self.scan_button.setDefault(True)
        self.scan_button.clicked.connect(self.scan)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel_task)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.status = QLabel()
        self.status.setWordWrap(True)

        self.games = make_table(GAME_HEADERS)
        self.games.doubleClicked.connect(self._game_double_clicked)
        self.chart = SizeBars()
        self.chart.activated.connect(self.show_game)
        chart_scroll = QScrollArea()
        chart_scroll.setWidgetResizable(True)
        chart_scroll.setWidget(self.chart)
        chart_scroll.setFrameShape(QScrollArea.Shape.NoFrame)

        self.files_title = QLabel("Double-click a game to list its files.")
        self.files = make_table(FILE_HEADERS)

        folders = QGroupBox("Folders")
        form = QFormLayout(folders)
        form.addRow("Library folder:", self.library_picker)
        form.addRow("Output folder:", self.out_picker)
        buttons = QHBoxLayout()
        buttons.addWidget(self.scan_button)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.progress, 1)
        buttons.addStretch()
        form.addRow(buttons)

        top = QSplitter(Qt.Orientation.Horizontal)
        top.addWidget(self.games)
        top.addWidget(chart_scroll)
        top.setStretchFactor(0, 3)
        top.setStretchFactor(1, 2)
        top.setSizes([640, 420])
        files_box = QWidget()
        files_layout = QVBoxLayout(files_box)
        files_layout.setContentsMargins(0, 0, 0, 0)
        files_layout.addWidget(self.files_title)
        files_layout.addWidget(self.files)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(top)
        split.addWidget(files_box)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)

        layout = QVBoxLayout(self)
        layout.addWidget(heading("Library"))
        layout.addWidget(
            hint(
                "Scanning reads your clips and the output folder; it never changes anything. "
                "Estimates use the preset chosen on the Compress page."
            )
        )
        layout.addWidget(folders)
        layout.addWidget(self.status)
        layout.addWidget(split, 1)

        self.busy_changed.connect(self._set_busy)
        session.overview_changed.connect(self._show_overview)
        session.library_changed.connect(self._library_changed)
        self._selected_game: str | None = None
        self._show_overview()

    # --- Folders and scanning ---

    def _folders_edited(self) -> None:
        self.session.set_folders(self.library_picker.path, self.out_picker.path)

    def scan(self) -> None:
        self._folders_edited()
        library, out = self.session.library, self.session.out_dir
        if library is None or out is None:
            dialogs.show_warning(
                self, "Choose folders", "Choose both a library folder and an output folder."
            )
            return
        preset = self.session.preset_name
        self.progress.setRange(0, 0)
        self.status.setText("Scanning...")
        self.start(
            lambda token, report: scan_library(library, out, preset, token, report),
            self._scanned,
            on_progress=self._scan_progress,
            on_cancelled=lambda: self.status.setText("Scan cancelled. Nothing was changed."),
            on_failed=self._scan_failed,
        )

    def _scan_progress(self, update: object) -> None:
        index, total, name = update  # type: ignore[misc]
        self.progress.setRange(0, total)
        self.progress.setValue(index)
        self.status.setText(f"Reading {index} of {total}: {name}")

    def _scan_failed(self, exc: object) -> None:
        self.status.setText("The scan did not finish.")
        self.show_error(exc)

    def _scanned(self, overview: object) -> None:
        assert isinstance(overview, LibraryOverview)
        self.session.set_overview(overview)

    def _library_changed(self) -> None:
        """Files changed elsewhere (compress, replace): the last scan is out of date."""
        if self.session.overview is not None and not self.busy:
            self.status.setText("Files changed since the last scan: scan again to update.")

    def _set_busy(self, busy: bool) -> None:
        self.scan_button.setEnabled(not busy)
        self.cancel_button.setEnabled(busy)
        self.progress.setVisible(busy)
        self.library_picker.setEnabled(not busy)
        self.out_picker.setEnabled(not busy)

    # --- Showing the result ---

    def _show_overview(self) -> None:
        overview = self.session.overview
        if overview is None:
            fill_table(self.games, [])
            fill_table(self.files, [])
            self.chart.set_bars([])
            self.files_title.setText("Double-click a game to list its files.")
            if not self.busy:
                self.status.setText("Choose the folders and press Scan.")
            return
        rows, bars = [], []
        for g in overview.games:
            rows.append(
                [
                    Cell(g.game),
                    count_cell(g.files),
                    size_cell(g.size_bytes),
                    size_cell(g.estimated_saving if g.estimated_saving else None),
                    count_cell(g.compressed),
                    count_cell(g.larger),
                    Cell(
                        str(g.failed) if g.failed else "-",
                        g.failed,
                        numeric=True,
                        color=error_color(self) if g.failed else None,
                    ),
                    count_cell(g.skipped),
                ]
            )
            bars.append(
                Bar(
                    g.game,
                    g.size_bytes,
                    g.compressed_bytes,
                    f"{g.game}\n{g.files} file(s), {format_size(g.size_bytes)}\n"
                    f"Compressed: {g.compressed} file(s), {format_size(g.compressed_bytes)} "
                    f"({g.compressed_share:.0%})\n"
                    f"Not compressed yet: {g.to_do}; estimated saving "
                    f"{format_size(g.estimated_saving)}",
                )
            )
        fill_table(self.games, rows, data=[g.game for g in overview.games])
        self.games.sortItems(2, Qt.SortOrder.DescendingOrder)
        self.chart.set_bars(bars)

        files = len(overview.files)
        size = sum(g.size_bytes for g in overview.games)
        saving = sum(g.estimated_saving for g in overview.games)
        done = sum(g.compressed for g in overview.games)
        text = (
            f"{files} clip(s) in {len(overview.games)} game(s), {format_size(size)}. "
            f"Compressed: {done}. Estimated saving from the rest: {format_size(saving)}. "
            f"Source folders: {', '.join(str(s.path) for s in overview.layout.sources)}"
        )
        if overview.vault_warning:
            text += f"\nVault: {overview.vault_warning}"
        self.status.setText(text)
        if self._selected_game is not None:
            self.show_game(self._selected_game)

    def _game_double_clicked(self) -> None:
        row = self.games.currentRow()
        item = self.games.item(row, 0)
        if item is not None:
            self.show_game(str(item.data(Qt.ItemDataRole.UserRole)))

    def show_game(self, game: str) -> None:
        overview = self.session.overview
        if overview is None:
            return
        self._selected_game = game
        folders = [g.folder for g in overview.games if g.game == game]
        statuses = [s for folder in folders for s in overview.files_of(folder)]
        self.files_title.setText(f"Files in {game} ({len(statuses)})")
        fill_table(self.files, [self._file_row(s) for s in statuses], data=statuses)

    def _file_row(self, status: FileStatus) -> list[Cell]:
        video = status.video
        name = video.inside.as_posix()
        color = None
        if status.state in (FileState.FAILED, FileState.CONFLICT, FileState.UNREADABLE):
            color = error_color(self)
        elif status.state is FileState.LARGER:
            color = warning_color(self)
        bitrate = status.bitrate
        return [
            Cell(name, tooltip=str(video.path)),
            Cell(status.codec or "-"),
            Cell(format_bitrate(bitrate) if bitrate else "-", bitrate or 0, numeric=True),
            size_cell(video.size_bytes),
            Cell(status.state.value, color=color),
            Cell(status.detail, tooltip=status.detail),
        ]
