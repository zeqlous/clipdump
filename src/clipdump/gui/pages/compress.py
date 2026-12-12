"""Compress page: choose settings and what to compress, preview the plan, run it with live
progress, cancel it, and see the summary. Every decision (what is done, what is skipped,
whether an output is kept) is made by the core's `run_batch`, exactly as for the CLI."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from clipdump.core.batch import (
    BatchHooks,
    BatchOptions,
    BatchResult,
    FileResult,
    Status,
    check_paths,
    run_batch,
)
from clipdump.core.cancel import CancelToken
from clipdump.core.encoder import AudioMode, EncodeOptions, Progress
from clipdump.core.hwdetect import HardwareReport, detect_encoders, resolve_encoder
from clipdump.core.lock import output_lock
from clipdump.core.overview import FileState
from clipdump.core.presets import PRESETS, Encoder, Preset, get_preset
from clipdump.core.quarantine import MoveResult, log_to_vault, purge
from clipdump.core.scan import VideoFile
from clipdump.core.units import format_duration, format_saving, format_size
from clipdump.core.vault import Vault, default_vault_path
from clipdump.core.verify import VerifyOptions
from clipdump.gui import dialogs
from clipdump.gui.pages.base import Page, heading, hint
from clipdump.gui.session import Session
from clipdump.gui.tasks import Report
from clipdump.gui.widgets import Cell, error_color, fill_table, make_table, warning_color

RESULT_HEADERS = ["File", "Status", "Saved", "Time", "Detail"]
AUDIO_CHOICES: list[tuple[str, AudioMode]] = [
    ("All tracks", "all"),
    ("First track only", "first"),
]


@dataclass(frozen=True, slots=True)
class Request:
    """Everything one run needs, collected from the page on the UI thread."""

    library: Path
    out_dir: Path
    preset: str
    encoder: str  # "auto" or an Encoder value
    audio: AudioMode
    ssim: float
    retry_larger: bool
    only: tuple[Path, ...] | None  # None: the whole library
    dry_run: bool


# --- Background work (no Qt here) -------------------------------------------------------------


def detect(_token: CancelToken, _report: Report) -> HardwareReport:
    return detect_encoders()  # cached for the whole session after the first call


def _log_purge(out_dir: Path, root: Path, results: list[MoveResult]) -> None:
    vault_path = default_vault_path(out_dir)
    if results and vault_path.is_file():
        with Vault.open(vault_path) as vault:
            log_to_vault(vault, root, "purge", results)


def run_compress(request: Request, token: CancelToken, report: Report) -> BatchResult:
    """What the Start and Preview buttons run. Mirrors `clipdump compress`: check the folders
    before creating anything, run the user's retention purge (real runs only), open the vault,
    run the batch."""
    library = check_paths(request.library, request.out_dir)
    preset = get_preset(request.preset)
    encoder = resolve_encoder(request.encoder, detect_encoders())
    report(("encoder", encoder))
    # Held for the whole run, so nothing else can touch this output folder in between. A
    # preview only reads, so it may run next to anything.
    lock = nullcontext() if request.dry_run else output_lock(request.out_dir, "compress")
    with lock:
        return _run_locked(request, library.path, preset, encoder, token, report)


def _run_locked(
    request: Request,
    root: Path,
    preset: Preset,
    encoder: Encoder,
    token: CancelToken,
    report: Report,
) -> BatchResult:
    if not request.dry_run:
        purged = purge(root)  # invariant 8: purge runs when a command runs
        removed = [r for r in purged.results if r.ok]
        if purged.results:
            report(("purged", purged))
        _log_purge(request.out_dir, root, removed)

    options = BatchOptions(
        encode=EncodeOptions(preset, encoder, request.audio),
        verify=VerifyOptions(ssim_threshold=request.ssim),
        dry_run=request.dry_run,
        retry_larger=request.retry_larger,
    )
    hooks = BatchHooks(
        on_file=lambda i, total, video: report(("file", i, total, video)),
        on_encode=lambda video, info: report(("encode", video, info.duration)),
        on_progress=lambda progress: report(("progress", progress)),
        on_verify=lambda video: report(("verify", video)),
        on_result=lambda result: report(("result", result)),
        cancel=token,
    )
    vault_path = default_vault_path(request.out_dir)
    vault = Vault.open_readonly(vault_path) if request.dry_run else Vault.open(vault_path)
    try:
        return run_batch(
            request.library, request.out_dir, options, hooks, vault=vault, only=request.only
        )
    finally:
        if vault is not None:
            vault.close()


# --- The page ---------------------------------------------------------------------------------


def _label(video: VideoFile) -> str:
    return video.relative.as_posix()


class CompressPage(Page):
    title = "Compress"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self._report: HardwareReport | None = None
        self._detecting = False  # the encoder test runs as this page's task
        self._results: list[FileResult] = []
        self._duration = 0.0  # of the file being encoded, for its progress bar
        self._index = 0
        self._total = 0
        self._dry_run = False

        # Options
        self.preset = QComboBox()
        for name, preset in PRESETS.items():
            self.preset.addItem(name, name)
            self.preset.setItemData(
                self.preset.count() - 1, preset.description, Qt.ItemDataRole.ToolTipRole
            )
        self.preset.setCurrentIndex(self.preset.findData(session.preset_name))
        self.preset.currentIndexChanged.connect(self._preset_changed)
        self.encoder = QComboBox()
        self.encoder.addItem("auto (best available)", "auto")
        self.encoder_note = QLabel("Testing which hardware encoders work here...")
        self.audio = QComboBox()
        for text, value in AUDIO_CHOICES:
            self.audio.addItem(text, value)
        self.audio.setCurrentIndex(max(self.audio.findData(session.choice("audio", "all")), 0))
        self.ssim = QDoubleSpinBox()
        self.ssim.setRange(0.5, 0.999)
        self.ssim.setDecimals(3)
        self.ssim.setSingleStep(0.005)
        self.ssim.setToolTip("Minimum SSIM an output must reach to be kept (worst of 3 samples).")
        self.retry_larger = QCheckBox("Retry files whose output was not smaller last time")
        self._preset_changed()

        options = QGroupBox("Settings")
        form = QFormLayout(options)
        form.addRow("Preset:", self.preset)
        encoder_row = QHBoxLayout()
        encoder_row.addWidget(self.encoder)
        encoder_row.addWidget(self.encoder_note, 1)
        form.addRow("Encoder:", encoder_row)
        form.addRow("Audio:", self.audio)
        form.addRow("Minimum SSIM:", self.ssim)
        form.addRow("", self.retry_larger)

        # Selection
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Game / file", "Size", "Status"])
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.itemChanged.connect(self._selection_changed)
        self.selection_note = QLabel()
        all_button = QPushButton("Select all")
        all_button.clicked.connect(lambda: self._check_all(True))
        none_button = QPushButton("Select none")
        none_button.clicked.connect(lambda: self._check_all(False))
        todo_button = QPushButton("Select not compressed")
        todo_button.setToolTip("Only files that are not compressed yet")
        todo_button.clicked.connect(self._check_to_do)
        selection = QGroupBox("What to compress")
        sel_layout = QVBoxLayout(selection)
        sel_buttons = QHBoxLayout()
        for button in (all_button, none_button, todo_button):
            sel_buttons.addWidget(button)
        sel_buttons.addStretch()
        sel_layout.addLayout(sel_buttons)
        sel_layout.addWidget(self.tree, 1)
        sel_layout.addWidget(self.selection_note)

        # Actions and progress
        self.preview_button = QPushButton("Preview")
        self.preview_button.setToolTip("Show what would be compressed; writes nothing")
        self.preview_button.clicked.connect(lambda: self.run(dry_run=True))
        self.start_button = QPushButton("Start")
        self.start_button.clicked.connect(lambda: self.run(dry_run=False))
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel)
        self.current = QLabel("Idle.")
        self.current.setWordWrap(True)
        self.file_bar = QProgressBar()
        self.file_bar.setFormat("This file: %p%")
        self.speed = QLabel()
        self.overall_bar = QProgressBar()
        self.overall_bar.setFormat("Overall: %v of %m")
        self.results = make_table(RESULT_HEADERS, stretch=0)
        self.results.setSortingEnabled(False)  # keep the order files were processed in
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.failures = QPlainTextEdit()
        self.failures.setReadOnly(True)
        self.failures.setPlaceholderText("Failure details appear here.")
        self.failures.setMaximumHeight(110)

        run_box = QGroupBox("Run")
        run_layout = QVBoxLayout(run_box)
        buttons = QHBoxLayout()
        for button in (self.preview_button, self.start_button, self.cancel_button):
            buttons.addWidget(button)
        buttons.addStretch()
        run_layout.addLayout(buttons)
        run_layout.addWidget(self.current)
        bars = QHBoxLayout()
        bars.addWidget(self.file_bar, 1)
        bars.addWidget(self.speed)
        run_layout.addLayout(bars)
        run_layout.addWidget(self.overall_bar)
        run_layout.addWidget(self.results, 1)
        run_layout.addWidget(self.summary)
        run_layout.addWidget(self.failures)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(options)
        left_layout.addWidget(selection, 1)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(left)
        split.addWidget(run_box)
        split.setSizes([480, 620])

        layout = QVBoxLayout(self)
        layout.addWidget(heading("Compress"))
        layout.addWidget(
            hint(
                "Compressed copies go to the output folder; your originals are never changed. "
                "Each copy is verified (length, audio, full decode, frame count, SSIM) and only "
                "kept if it passes and is smaller."
            )
        )
        layout.addWidget(split, 1)

        self.busy_changed.connect(self._set_busy)
        session.overview_changed.connect(self._fill_tree)
        session.folders_changed.connect(self._fill_tree)
        self._fill_tree()
        self._set_busy(False)

    # --- Settings ---

    def refresh(self) -> None:
        if self._report is None and not self._detecting and not self.busy:
            self._detecting = True
            self.start(detect, self._detected, on_failed=self._detect_failed)

    def _detected(self, report: object) -> None:
        assert isinstance(report, HardwareReport)
        self._detecting = False
        self._report = report
        remembered = self.session.choice("encoder", "auto")
        for encoder in Encoder:
            if encoder in report.working:
                self.encoder.addItem(f"{encoder.value} ({encoder.ffmpeg_name})", encoder.value)
        self.encoder.setCurrentIndex(max(self.encoder.findData(remembered), 0))
        working = [e.value for e in Encoder if e in report.working]
        self.encoder_note.setText("Works here: " + ", ".join(working) if working else "")

    def _detect_failed(self, exc: object) -> None:
        self._detecting = False
        self.encoder_note.setText("Could not test the encoders.")
        self.show_error(exc)

    def _preset_changed(self) -> None:
        preset = get_preset(str(self.preset.currentData()))
        self.ssim.setValue(preset.ssim_threshold)
        self.preset.setToolTip(preset.description)

    # --- Selection ---

    def _fill_tree(self) -> None:
        self.tree.blockSignals(True)
        self.tree.clear()
        overview = self.session.overview
        if overview is None:
            self.tree.blockSignals(False)
            self.selection_note.setText(
                "Scan the library on the Library page first, then choose games or files here."
            )
            return
        for game in overview.games:
            parent = QTreeWidgetItem(
                [game.game, format_size(game.size_bytes), f"{game.compressed}/{game.files} done"]
            )
            parent.setFlags(
                parent.flags() | Qt.ItemFlag.ItemIsAutoTristate | Qt.ItemFlag.ItemIsUserCheckable
            )
            for status in overview.files_of(game.game):
                child = QTreeWidgetItem(
                    [status.video.path.name, format_size(status.video.size_bytes), status.state]
                )
                child.setFlags(child.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                child.setCheckState(0, Qt.CheckState.Checked)
                child.setData(0, Qt.ItemDataRole.UserRole, str(status.video.path))
                child.setData(1, Qt.ItemDataRole.UserRole, status.state.value)
                child.setToolTip(0, str(status.video.path))
                parent.addChild(child)
            self.tree.addTopLevelItem(parent)
        self.tree.blockSignals(False)
        self._selection_changed()

    def _files(self) -> list[QTreeWidgetItem]:
        found = []
        for i in range(self.tree.topLevelItemCount()):
            game = self.tree.topLevelItem(i)
            if game is not None:
                found += [game.child(j) for j in range(game.childCount())]
        return [f for f in found if f is not None]

    def _check_all(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for item in self._files():
            item.setCheckState(0, state)

    def _check_to_do(self) -> None:
        wanted = (FileState.TO_DO.value, FileState.FAILED.value)
        for item in self._files():
            todo = item.data(1, Qt.ItemDataRole.UserRole) in wanted
            item.setCheckState(0, Qt.CheckState.Checked if todo else Qt.CheckState.Unchecked)

    def selection(self) -> tuple[Path, ...] | None:
        """The checked files, or None when every file is checked (the whole library)."""
        files = self._files()
        checked = [f for f in files if f.checkState(0) == Qt.CheckState.Checked]
        if files and len(checked) == len(files):
            return None
        return tuple(Path(str(f.data(0, Qt.ItemDataRole.UserRole))) for f in checked)

    def _selection_changed(self) -> None:
        if self.session.overview is None:
            return
        only = self.selection()
        if only is None:
            self.selection_note.setText("The whole library is selected.")
        else:
            self.selection_note.setText(f"{len(only)} file(s) selected.")

    # --- Running ---

    def _request(self, *, dry_run: bool) -> Request | None:
        library, out = self.session.library, self.session.out_dir
        if library is None or out is None:
            dialogs.show_warning(
                self, "Choose folders", "Choose the library and output folders on the Library page."
            )
            return None
        only = self.selection() if self.session.overview is not None else None
        if only is not None and not only:
            dialogs.show_warning(self, "Nothing selected", "Select at least one file.")
            return None
        return Request(
            library=library,
            out_dir=out,
            preset=str(self.preset.currentData()),
            encoder=str(self.encoder.currentData()),
            audio=self.audio.currentData(),
            ssim=self.ssim.value(),
            retry_larger=self.retry_larger.isChecked(),
            only=only,
            dry_run=dry_run,
        )

    def run(self, *, dry_run: bool) -> None:
        request = self._request(dry_run=dry_run)
        if request is None:
            return
        self.session.remember("preset", request.preset)
        self.session.remember("encoder", request.encoder)
        self.session.remember("audio", request.audio)
        self._dry_run = dry_run
        self._results = []
        fill_table(self.results, [])
        self.summary.setText("")
        self.failures.setPlainText("")
        self.file_bar.setValue(0)
        self.overall_bar.setRange(0, 0)
        self.speed.setText("")
        self.current.setText("Previewing..." if dry_run else "Starting...")
        self.start(
            lambda token, report: run_compress(request, token, report),
            self._finished,
            on_progress=self._on_update,
            on_failed=self._failed,
        )

    def _cancel(self) -> None:
        self.cancel_task()
        self.current.setText("Cancelling: stopping ffmpeg and removing the unfinished file...")

    def _set_busy(self, busy: bool) -> None:
        running = busy and not self._detecting
        self.preview_button.setEnabled(not busy)
        self.start_button.setEnabled(not busy)
        self.cancel_button.setEnabled(running)
        for widget in (self.preset, self.encoder, self.audio, self.ssim, self.retry_larger):
            widget.setEnabled(not busy)

    def _on_update(self, update: object) -> None:
        match update:
            case ("encoder", Encoder() as encoder):
                self.current.setText(f"Encoder: {encoder.value} ({encoder.ffmpeg_name})")
            case ("purged", report):
                lines = [f"{r.path}: {r.detail}" for r in report.results]
                self.failures.appendPlainText(
                    f"Quarantine purge (retention {report.retention_days} day(s)):\n"
                    + "\n".join(lines)
                )
            case ("file", int(index), int(total), VideoFile() as video):
                self._index, self._total = index, total
                self.overall_bar.setRange(0, total)
                self.overall_bar.setValue(index - 1)
                self.file_bar.setValue(0)
                self.speed.setText("")
                self.current.setText(f"Checking {index} of {total}: {_label(video)}")
            case ("encode", VideoFile() as video, float(duration)):
                self._duration = duration
                self.current.setText(f"Encoding {self._index} of {self._total}: {_label(video)}")
            case ("progress", Progress() as progress):
                self._show_progress(progress)
            case ("verify", VideoFile() as video):
                self.file_bar.setValue(100)
                self.speed.setText("")
                self.current.setText(f"Verifying {self._index} of {self._total}: {_label(video)}")
            case ("result", FileResult() as result):
                self._results.append(result)
                self.overall_bar.setValue(len(self._results))
                self._add_result(result)
            case _:
                pass

    def _show_progress(self, progress: Progress) -> None:
        duration = self._duration
        self.file_bar.setValue(int(progress.fraction(duration) * 100))
        speed = f"{progress.speed:.1f}x" if progress.speed else "--"
        self.speed.setText(f"{speed}   ETA {format_duration(progress.eta(duration))}")

    def _result_cells(self, result: FileResult) -> list[Cell]:
        status = result.status
        color = None
        if status in (Status.FAILED, Status.CONFLICT):
            color = error_color(self)
        elif status in (Status.LARGER, Status.LARGER_KNOWN):
            color = warning_color(self)
        saved = result.saved_bytes
        prefix = "~" if status is Status.PLANNED else ""
        saved_text = prefix + format_saving(saved, result.video.size_bytes) if saved > 0 else "-"
        elapsed = format_duration(result.elapsed) if result.elapsed else "-"
        return [
            Cell(_label(result.video), tooltip=str(result.video.path)),
            Cell(status.value, color=color),
            Cell(saved_text, saved, numeric=True),
            Cell(elapsed, result.elapsed, numeric=True),
            Cell(result.detail, tooltip=result.detail),
        ]

    def _add_result(self, result: FileResult) -> None:
        fill_table(self.results, [self._result_cells(r) for r in self._results])
        self.results.scrollToBottom()

    def _finished(self, outcome: object) -> None:
        assert isinstance(outcome, BatchResult)
        self._results = list(outcome.results)
        fill_table(self.results, [self._result_cells(r) for r in self._results])
        self.file_bar.setValue(0)
        self.speed.setText("")
        self.overall_bar.setRange(0, max(len(outcome.results), 1))
        self.overall_bar.setValue(len(outcome.results))
        self.summary.setText(summary_text(outcome))
        problems = outcome.failures + outcome.conflicts
        if problems:
            self.failures.appendPlainText(
                "\n".join(f"{r.status.value}: {_label(r.video)}: {r.detail}" for r in problems)
            )
        if outcome.vault_warning:
            self.failures.appendPlainText(f"Vault: {outcome.vault_warning}")
        if outcome.interrupted:
            self.current.setText(
                "Cancelled. The file in progress was discarded (no partial file is left); "
                "finished files are kept."
            )
        else:
            self.current.setText("Preview finished." if outcome.dry_run else "Finished.")
        if not outcome.dry_run:
            self.session.library_changed.emit()

    def _failed(self, exc: object) -> None:
        self.current.setText("The run could not start or stopped with an error.")
        self.overall_bar.setRange(0, 1)
        self.overall_bar.setValue(0)
        self.show_error(exc)


def summary_text(result: BatchResult) -> str:
    """The end-of-run summary in words (or the plan, for a preview)."""
    if result.dry_run:
        planned = result.count(Status.PLANNED)
        return (
            f"Plan: {planned} file(s) to compress, {format_size(result.processed_bytes)}; "
            f"estimated saving {format_size(result.saved_bytes)}. "
            f"Skipped {result.count(Status.SKIPPED)}, already done "
            f"{result.count(Status.RESUMED)}, larger last time "
            f"{result.count(Status.LARGER_KNOWN)}, conflicts {len(result.conflicts)}, "
            f"failed {len(result.failures)}. Nothing was written."
        )
    larger = result.count(Status.LARGER) + result.count(Status.LARGER_KNOWN)
    head = "Cancelled after" if result.interrupted else "Done:"
    return (
        f"{head} {result.count(Status.COMPRESSED)} compressed, "
        f"{result.count(Status.RESUMED)} already done, {result.count(Status.SKIPPED)} skipped, "
        f"{larger} larger (kept the original), {len(result.conflicts)} conflict(s), "
        f"{len(result.failures)} failed. Space saved: {format_size(result.saved_bytes)} "
        "(in the output folder; originals are untouched)."
    )
