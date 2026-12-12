"""Clip tools page: preview a clip, mark a range, then trim it, export it under a size cap, or
join several clips. Every output is a new file; the core never overwrites anything and never
touches the source (invariant 9). The page only collects choices and shows plans/results."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from clipdump.core.cancel import CancelToken
from clipdump.core.compile import CompilePlan, CompileResult, compile_clips, plan_compile
from clipdump.core.encoder import EncodeOptions, Progress
from clipdump.core.export import (
    AudioMix,
    Codec,
    ExportPlan,
    ExportResult,
    detect_export_encoders,
    export,
    plan_export,
    source_fps,
)
from clipdump.core.hwdetect import HardwareReport, detect_encoders, resolve_encoder
from clipdump.core.job import JobError, JobHooks, check_range
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.probe import MediaInfo, probe
from clipdump.core.trim import TrimResult, find_keyframe, trim
from clipdump.core.units import (
    format_bitrate,
    format_duration,
    format_size,
    format_time,
    parse_size,
    parse_time,
)
from clipdump.gui import dialogs
from clipdump.gui.pages.base import Page, heading, hint
from clipdump.gui.player import ClipPlayer
from clipdump.gui.session import Session
from clipdump.gui.tasks import Report, Work
from clipdump.gui.widgets import error_color

SIZE_CHOICES: list[tuple[str, str | None]] = [
    ("Discord 10 MB", "10MB"),
    ("8 MB", "8MB"),
    ("25 MB", "25MB"),
    ("Custom", None),
]
AUDIO_MIXES: list[tuple[str, AudioMix]] = [("Mix all tracks", "mix"), ("First track only", "first")]


# --- Background work (no Qt) -------------------------------------------------------------------


def _hooks(token: CancelToken, report: Report) -> JobHooks:
    return JobHooks(
        on_stage=lambda label, seconds: report(("stage", label, seconds)),
        on_progress=lambda progress: report(("progress", progress)),
        cancel=token,
    )


def compress_options(preset: str, encoder: str) -> EncodeOptions:
    """The Compress page's preset and encoder, for precise trims and compile re-encodes."""
    return EncodeOptions(get_preset(preset), resolve_encoder(encoder, detect_encoders()))


def export_encoder(choice: str, codec: Codec) -> Encoder:
    if choice == Encoder.CPU.value:
        return Encoder.CPU  # no hardware test needed
    return resolve_encoder(choice, detect_export_encoders(codec))


@dataclass(frozen=True, slots=True)
class TrimRequest:
    source: Path
    final: Path
    start: float
    end: float
    precise: bool
    preset: str
    encoder: str


def run_trim(request: TrimRequest, token: CancelToken, report: Report) -> TrimResult:
    precise = compress_options(request.preset, request.encoder) if request.precise else None
    return trim(
        request.source,
        request.final,
        request.start,
        request.end,
        precise=precise,
        hooks=_hooks(token, report),
    )


@dataclass(frozen=True, slots=True)
class ExportRequest:
    source: Path
    final: Path
    cap: int
    start: float | None
    end: float | None
    codec: Codec
    encoder: str
    audio: AudioMix


def run_export(request: ExportRequest, token: CancelToken, report: Report) -> ExportResult:
    return export(
        request.source,
        request.final,
        request.cap,
        start=request.start,
        end=request.end,
        codec=request.codec,
        encoder=export_encoder(request.encoder, request.codec),
        audio=request.audio,
        hooks=_hooks(token, report),
        on_plan=lambda plan: report(("plan", plan)),
    )


@dataclass(frozen=True, slots=True)
class CompileRequest:
    clips: tuple[Path, ...]
    final: Path
    cap: int | None
    codec: Codec
    preset: str
    encoder: str


def run_compile(request: CompileRequest, token: CancelToken, report: Report) -> CompileResult:
    plan = plan_compile(request.clips)
    capped_encoder = Encoder.CPU
    if request.cap is not None and request.encoder != "auto":
        capped_encoder = export_encoder(request.encoder, request.codec)
    return compile_clips(
        plan,
        request.final,
        compress_options(request.preset, request.encoder),
        max_size=request.cap,
        codec=request.codec,
        export_encoder=capped_encoder,
        hooks=_hooks(token, report),
    )


# --- Text for plans and results (pure) ---------------------------------------------------------


def describe_info(info: MediaInfo) -> str:
    v = info.video
    tracks = len(info.audio_streams)
    return (
        f"{v.codec_name} {v.width}x{v.height} at {float(source_fps(info)):g} fps, "
        f"{format_duration(info.duration)}, {tracks} audio track(s), "
        f"{format_size(info.path.stat().st_size) if info.path.exists() else '?'}"
    )


def describe_plan(plan: ExportPlan) -> str:
    audio = f"audio {plan.audio_bitrate // 1000} kbps" if plan.audio_bitrate else "no audio"
    text = (
        f"Plan: {plan.width}x{plan.height} at {float(plan.fps):g} fps, video "
        f"{format_bitrate(plan.video_bitrate)}, {audio}, {format_duration(plan.duration)} "
        f"({format_time(plan.start)} - {format_time(plan.start + plan.duration)})"
    )
    if plan.changes:
        text += "\nChanged to fit: " + "; ".join(plan.changes)
    return text


def describe_trim(result: TrimResult) -> str:
    text = (
        f"Saved {result.output} ({format_size(result.size_bytes)}). Range used: "
        f"{format_time(result.start)} - {format_time(result.end)}"
    )
    if result.snapped:
        moved = result.requested_start - result.start
        text += f" (start moved back {moved:.3f} s to a keyframe)"
    return text


def describe_export(result: ExportResult) -> str:
    text = (
        f"Saved {result.output}: {result.size_bytes:,} bytes, "
        f"{result.size_bytes / result.cap_bytes:.1%} of the {result.cap_bytes:,}-byte cap"
    )
    if result.attempts > 1:
        text += f" (after {result.attempts - 1} retry)"
    if result.ssim_scores:
        text += f". SSIM vs source: worst {min(result.ssim_scores):.4f} (for information)"
    return text


def describe_compile(result: CompileResult) -> str:
    how = "joined losslessly" if result.copied else "re-encoded"
    text = f"Saved {result.output} ({format_size(result.size_bytes)}), {how}"
    if result.fell_back:
        text += f"; the lossless join failed its check ({result.copy_failure}), so it re-encoded"
    exported = result.export
    if exported is not None:
        text += (
            f", then exported under the cap: {exported.size_bytes:,} bytes, "
            f"{exported.size_bytes / exported.cap_bytes:.1%} of {exported.cap_bytes:,}"
        )
    return text


def suggest_output(source: Path, tag: str, folder: Path | None = None) -> Path:
    """`<stem>-<tag>.mp4` next to the source (or in `folder`), numbered if taken."""
    base = (folder or source.parent) / f"{source.stem}-{tag}.mp4"
    candidate, number = base, 2
    while candidate.exists():
        candidate = base.with_name(f"{base.stem} ({number}).mp4")
        number += 1
    return candidate


# --- The page ----------------------------------------------------------------------------------


def _size_combo() -> tuple[QComboBox, QLineEdit]:
    combo = QComboBox()
    for text, value in SIZE_CHOICES:
        combo.addItem(text, value)
    custom = QLineEdit()
    custom.setPlaceholderText("e.g. 50MB")
    custom.setMaximumWidth(120)
    custom.setEnabled(False)
    combo.currentIndexChanged.connect(lambda: custom.setEnabled(combo.currentData() is None))
    return combo, custom


def _cap_from(combo: QComboBox, custom: QLineEdit) -> int:
    """Bytes for the chosen size. Raises ValueError for a bad custom size."""
    value = combo.currentData()
    return parse_size(str(value) if value is not None else custom.text())


class ClipToolsPage(Page):
    title = "Edit clips"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.info: MediaInfo | None = None
        self._job_seconds = 0.0
        self._export_reports: dict[Codec, HardwareReport] = {}
        self._testing: set[Codec] = set()  # codecs whose encoders are being tested

        tabs = QTabWidget()
        tabs.addTab(self._build_single(), "Trim and export")
        tabs.addTab(self._build_compile(), "Compile")

        # Shared progress for whichever job runs.
        self.stage = QLabel("Idle.")
        self.job_bar = QProgressBar()
        self.job_bar.setRange(0, 100)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel)
        self.result = QLabel()
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        job = QHBoxLayout()
        job.addWidget(self.stage)
        job.addWidget(self.job_bar, 1)
        job.addWidget(self.cancel_button)

        layout = QVBoxLayout(self)
        layout.addWidget(heading("Clip tools"))
        layout.addWidget(
            hint(
                "Trims, size-capped exports and compilations are always new files: the source "
                "clips are only read, and an existing file is never overwritten."
            )
        )
        layout.addWidget(tabs, 1)
        layout.addLayout(job)
        layout.addWidget(self.result)

        self._plan_timer = QTimer(self)
        self._plan_timer.setSingleShot(True)
        self._plan_timer.setInterval(250)
        self._plan_timer.timeout.connect(self._update_plans)
        self.busy_changed.connect(self._set_busy)
        self._set_busy(False)

    # --- Building the tabs ---

    def _build_single(self) -> QWidget:
        self.open_button = QPushButton("Open clip...")
        self.open_button.clicked.connect(self.choose_clip)
        self.clip_label = QLabel("No clip open.")
        self.clip_label.setWordWrap(True)
        self.player = ClipPlayer()
        self.player.marks_changed.connect(self._marks_changed)

        self.in_edit = QLineEdit()
        self.out_edit = QLineEdit()
        for edit, name in ((self.in_edit, "start"), (self.out_edit, "end")):
            edit.setPlaceholderText(f"{name} (e.g. 1:02.5)")
            edit.setMaximumWidth(140)
            edit.editingFinished.connect(self._times_typed)
        self.range_label = QLabel()

        # Trim
        self.lossless = QRadioButton("Lossless (fast, starts on a keyframe)")
        self.precise = QRadioButton("Precise (re-encode, frame-exact)")
        self.lossless.setChecked(True)
        modes = QButtonGroup(self)
        modes.addButton(self.lossless)
        modes.addButton(self.precise)
        self.lossless.toggled.connect(lambda _on: self._schedule_plans())
        self.trim_plan = QLabel()
        self.trim_plan.setWordWrap(True)
        self.trim_button = QPushButton("Trim...")
        self.trim_button.clicked.connect(self.start_trim)
        trim_box = QGroupBox("Trim")
        trim_layout = QVBoxLayout(trim_box)
        trim_layout.addWidget(self.lossless)
        trim_layout.addWidget(self.precise)
        trim_layout.addWidget(self.trim_plan)
        trim_layout.addWidget(self.trim_button, 0, Qt.AlignmentFlag.AlignLeft)

        # Export
        self.size_combo, self.size_custom = _size_combo()
        self.size_combo.currentIndexChanged.connect(self._schedule_plans)
        self.size_custom.textChanged.connect(self._schedule_plans)
        self.codec = QComboBox()
        self.codec.addItem("H.264 (plays everywhere)", Codec.H264.value)
        self.codec.addItem("HEVC (smaller, newer devices)", Codec.HEVC.value)
        self.codec.currentIndexChanged.connect(self._codec_changed)
        self.export_encoder = QComboBox()
        self.audio_mix = QComboBox()
        for text, value in AUDIO_MIXES:
            self.audio_mix.addItem(text, value)
        self.export_plan = QLabel()
        self.export_plan.setWordWrap(True)
        self.export_button = QPushButton("Export...")
        self.export_button.clicked.connect(self.start_export)
        export_box = QGroupBox("Export under a size cap")
        form = QFormLayout(export_box)
        size_row = QHBoxLayout()
        size_row.addWidget(self.size_combo)
        size_row.addWidget(self.size_custom)
        size_row.addStretch()
        form.addRow("Size:", size_row)
        form.addRow("Codec:", self.codec)
        form.addRow("Encoder:", self.export_encoder)
        form.addRow("Audio:", self.audio_mix)
        form.addRow(self.export_plan)
        form.addRow(self.export_button)
        form.setAlignment(self.export_button, Qt.AlignmentFlag.AlignLeft)
        self._fill_export_encoders(test_hardware=False)  # tested when the page is first shown

        range_box = QGroupBox("Range (marks from the player, or type them)")
        range_form = QFormLayout(range_box)
        range_form.addRow("In:", self.in_edit)
        range_form.addRow("Out:", self.out_edit)
        range_form.addRow(self.range_label)

        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.addWidget(range_box)
        side_layout.addWidget(trim_box)
        side_layout.addWidget(export_box)
        side_layout.addStretch()

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        top = QHBoxLayout()
        top.addWidget(self.open_button)
        top.addWidget(self.clip_label, 1)
        left_layout.addLayout(top)
        left_layout.addWidget(self.player, 1)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(left)
        split.addWidget(side)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setSizes([700, 420])
        return split

    def _build_compile(self) -> QWidget:
        self.clips = QListWidget()
        self.clips.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.clips.model().rowsMoved.connect(self._clips_changed)
        add = QPushButton("Add clips...")
        add.clicked.connect(self.add_clips)
        remove = QPushButton("Remove")
        remove.clicked.connect(self._remove_clip)
        up = QPushButton("Move up")
        up.clicked.connect(lambda: self._move_clip(-1))
        down = QPushButton("Move down")
        down.clicked.connect(lambda: self._move_clip(1))
        self.compile_plan = QLabel("Add at least two clips, in the order they should play.")
        self.compile_plan.setWordWrap(True)
        self.compile_size, self.compile_custom = _size_combo()
        self.compile_size.insertItem(0, "No size limit", "none")
        self.compile_size.setCurrentIndex(0)
        self.compile_codec = QComboBox()
        self.compile_codec.addItem("H.264", Codec.H264.value)
        self.compile_codec.addItem("HEVC", Codec.HEVC.value)
        self.compile_button = QPushButton("Compile...")
        self.compile_button.clicked.connect(self.start_compile)

        buttons = QVBoxLayout()
        for button in (add, remove, up, down):
            buttons.addWidget(button)
        buttons.addStretch()
        lists = QHBoxLayout()
        lists.addWidget(self.clips, 1)
        lists.addLayout(buttons)
        options = QFormLayout()
        size_row = QHBoxLayout()
        size_row.addWidget(self.compile_size)
        size_row.addWidget(self.compile_custom)
        size_row.addStretch()
        options.addRow("Size cap:", size_row)
        options.addRow("Codec (with a size cap):", self.compile_codec)
        self.compile_note = hint("")
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.addLayout(lists, 1)
        layout.addWidget(self.compile_plan)
        layout.addLayout(options)
        layout.addWidget(self.compile_note)
        layout.addWidget(self.compile_button, 0, Qt.AlignmentFlag.AlignLeft)
        return widget

    def refresh(self) -> None:
        preset, encoder = self.session.preset_name, self.session.choice("encoder", "auto")
        note = (
            f"Re-encodes (precise trims, clips that don't match) use the Compress page's "
            f"preset ({preset}) and encoder ({encoder})."
        )
        self.precise.setToolTip(note)
        self.compile_note.setText(note)
        if Codec(self.codec.currentData()) not in self._export_reports:
            self._fill_export_encoders()

    # --- One clip: open, marks, plans ---

    def choose_clip(self) -> None:
        start = self.session.choice("clip_folder", "")
        chosen = dialogs.ask_open_clips(self, Path(start) if start else None, many=False)
        if chosen:
            self.open_clip(chosen[0])

    def open_clip(self, path: Path) -> None:
        self.session.remember("clip_folder", str(path.parent))
        self.info = None
        self.clip_label.setText(f"{path.name}: reading...")
        self.result.setText("")
        self.lookup(lambda _t, _r: probe(path), self._probed, on_failed=self._probe_failed)

    def _probed(self, info: object) -> None:
        assert isinstance(info, MediaInfo)
        self.info = info
        self.clip_label.setText(f"{info.path.name}: {describe_info(info)}")
        self.clip_label.setToolTip(str(info.path))
        self.player.load(info.path, source_fps(info))
        self._schedule_plans()

    def _probe_failed(self, exc: object) -> None:
        self.clip_label.setText("No clip open.")
        self.show_error(exc)

    def marks(self) -> tuple[float | None, float | None]:
        return self.player.mark_in, self.player.mark_out

    def _marks_changed(self) -> None:
        mark_in, mark_out = self.marks()
        self.in_edit.setText("" if mark_in is None else format_time(mark_in))
        self.out_edit.setText("" if mark_out is None else format_time(mark_out))
        self._schedule_plans()

    def _times_typed(self) -> None:
        try:
            mark_in = parse_time(self.in_edit.text()) if self.in_edit.text().strip() else None
            mark_out = parse_time(self.out_edit.text()) if self.out_edit.text().strip() else None
        except ValueError as exc:
            self.range_label.setText(str(exc))
            return
        if (mark_in, mark_out) != self.marks():
            self.player.set_marks(mark_in, mark_out)
            if mark_in is not None:
                self.player.seek(mark_in)

    def _range(self) -> tuple[float, float] | None:
        """(start, end) of the marked range, unmarked ends meaning the clip's start/end."""
        if self.info is None:
            return None
        mark_in, mark_out = self.marks()
        return (mark_in or 0.0, self.info.duration if mark_out is None else mark_out)

    def _schedule_plans(self) -> None:
        self._plan_timer.start()

    def _update_plans(self) -> None:
        """Refresh the range text, the lossless trim's real start, and the export plan."""
        span = self._range()
        if span is None or self.info is None:
            self.range_label.setText("")
            self.trim_plan.setText("Open a clip first.")
            self.export_plan.setText("")
            return
        start, end = span
        info = self.info
        try:
            check_range(start, end, info.duration)
        except JobError as exc:
            self._error_text(self.range_label, str(exc))
            self.trim_plan.setText("")
            self.export_plan.setText("")
            return
        self.range_label.setText(
            f"{format_time(start)} - {format_time(end)} ({format_duration(end - start)})"
        )
        mark_in, mark_out = self.marks()
        if mark_in is None or mark_out is None:
            self.trim_plan.setText("Mark both in and out to trim.")
        elif self.precise.isChecked():
            self.trim_plan.setText(f"Cuts exactly {format_time(start)} - {format_time(end)}.")
        else:
            self.trim_plan.setText("Finding the keyframe the cut will start on...")
            self.lookup(
                lambda _t, _r: (start, find_keyframe(info, start)),
                self._keyframe_found,
                on_failed=lambda exc: self._error_text(self.trim_plan, str(exc)),
            )
        try:
            plan = plan_export(
                info,
                _cap_from(self.size_combo, self.size_custom),
                start,
                end,
                Codec(self.codec.currentData()),
            )
        except (JobError, ValueError) as exc:
            self._error_text(self.export_plan, str(exc))
        else:
            self.export_plan.setStyleSheet("")
            self.export_plan.setText(describe_plan(plan))

    def _keyframe_found(self, found: object) -> None:
        requested, keyframe = found  # type: ignore[misc]
        if self.marks()[0] != requested or self.precise.isChecked():
            return  # the marks changed meanwhile; a newer lookup is on its way
        span = self._range()
        if span is None:
            return
        self.trim_plan.setStyleSheet("")
        text = f"The lossless cut will use {format_time(keyframe)} - {format_time(span[1])}"
        if requested - keyframe > 1e-6:
            text += (
                f": the start moves back {requested - keyframe:.3f} s to the keyframe before it."
            )
        self.trim_plan.setText(text)

    def _error_text(self, label: QLabel, text: str) -> None:
        label.setStyleSheet(f"color: {error_color(self).name()}")
        label.setText(text)

    def _codec_changed(self) -> None:
        self._fill_export_encoders()
        self._schedule_plans()

    def _fill_export_encoders(self, *, test_hardware: bool = True) -> None:
        codec = Codec(self.codec.currentData())
        self.export_encoder.clear()
        self.export_encoder.addItem("cpu (two-pass, most accurate size)", Encoder.CPU.value)
        report = self._export_reports.get(codec)
        if report is None:
            self.export_encoder.addItem("auto (best available)", "auto")
            if not test_hardware or codec in self._testing:
                return
            self._testing.add(codec)
            self.lookup(
                lambda _t, _r: (codec, detect_export_encoders(codec)),
                self._export_encoders_found,
                on_failed=lambda _exc: None,  # CPU still works; nothing to report
            )
            return
        self.export_encoder.addItem("auto (best available)", "auto")
        for encoder in Encoder:
            if encoder is not Encoder.CPU and encoder in report.working:
                name = encoder.value
                self.export_encoder.addItem(f"{name} (faster, size less exact)", name)

    def _export_encoders_found(self, found: object) -> None:
        codec, report = found  # type: ignore[misc]
        self._testing.discard(codec)
        self._export_reports[codec] = report
        if Codec(self.codec.currentData()) == codec:
            chosen = self.export_encoder.currentData()
            self._fill_export_encoders()
            self.export_encoder.setCurrentIndex(max(self.export_encoder.findData(chosen), 0))

    # --- Starting jobs ---

    def _ask_output(self, caption: str, suggestion: Path) -> Path | None:
        return dialogs.ask_save_path(self, caption, suggestion)

    def start_trim(self) -> None:
        mark_in, mark_out = self.marks()
        if self.info is None or mark_in is None or mark_out is None:
            dialogs.show_warning(self, "Mark a range", "Open a clip and mark both in and out.")
            return
        final = self._ask_output("Save the trimmed clip as", suggest_output(self.info.path, "trim"))
        if final is None:
            return
        request = TrimRequest(
            self.info.path,
            final,
            mark_in,
            mark_out,
            self.precise.isChecked(),
            self.session.preset_name,
            self.session.choice("encoder", "auto"),
        )
        self._run(lambda token, report: run_trim(request, token, report), describe_trim)

    def start_export(self) -> None:
        span = self._range()
        if self.info is None or span is None:
            dialogs.show_warning(self, "Open a clip", "Open a clip to export first.")
            return
        try:
            cap = _cap_from(self.size_combo, self.size_custom)
        except ValueError as exc:
            self.show_error(exc)
            return
        tag = format_size(cap).replace(" ", "").replace(".0", "")
        final = self._ask_output("Save the export as", suggest_output(self.info.path, tag))
        if final is None:
            return
        mark_in, mark_out = self.marks()
        request = ExportRequest(
            self.info.path,
            final,
            cap,
            mark_in,
            mark_out,
            Codec(self.codec.currentData()),
            str(self.export_encoder.currentData()),
            self.audio_mix.currentData(),
        )
        self._run(lambda token, report: run_export(request, token, report), describe_export)

    # --- Compile ---

    def add_clips(self) -> None:
        start = self.session.choice("clip_folder", "")
        for path in dialogs.ask_open_clips(self, Path(start) if start else None, many=True):
            self.session.remember("clip_folder", str(path.parent))
            self.add_clip(path)

    def add_clip(self, path: Path) -> None:
        item = QListWidgetItem(path.name)
        item.setData(Qt.ItemDataRole.UserRole, str(path))
        item.setToolTip(str(path))
        self.clips.addItem(item)
        self._clips_changed()

    def compile_list(self) -> list[Path]:
        paths = []
        for i in range(self.clips.count()):
            item = self.clips.item(i)
            if item is not None:
                paths.append(Path(str(item.data(Qt.ItemDataRole.UserRole))))
        return paths

    def _remove_clip(self) -> None:
        for item in self.clips.selectedItems():
            self.clips.takeItem(self.clips.row(item))
        self._clips_changed()

    def _move_clip(self, step: int) -> None:
        row = self.clips.currentRow()
        target = row + step
        if row < 0 or not 0 <= target < self.clips.count():
            return
        item = self.clips.takeItem(row)
        self.clips.insertItem(target, item)
        self.clips.setCurrentRow(target)
        self._clips_changed()

    def _clips_changed(self) -> None:
        paths = tuple(self.compile_list())
        if len(paths) < 2:
            self.compile_plan.setStyleSheet("")
            self.compile_plan.setText("Add at least two clips, in the order they should play.")
            return
        self.compile_plan.setText("Checking the clips...")
        self.lookup(
            lambda _t, _r: (paths, plan_compile(paths)),
            self._compile_planned,
            on_failed=lambda exc: self._error_text(self.compile_plan, str(exc)),
        )

    def _compile_planned(self, found: object) -> None:
        paths, plan = found  # type: ignore[misc]
        if tuple(self.compile_list()) != paths:
            return  # the list changed meanwhile
        self.compile_plan.setStyleSheet("")
        self.compile_plan.setText(describe_compile_plan(plan))

    def start_compile(self) -> None:
        clips = self.compile_list()
        if len(clips) < 2:
            dialogs.show_warning(self, "Add clips", "Add at least two clips to compile.")
            return
        cap = None
        if self.compile_size.currentData() != "none":
            try:
                cap = _cap_from(self.compile_size, self.compile_custom)
            except ValueError as exc:
                self.show_error(exc)
                return
        final = self._ask_output("Save the compilation as", suggest_output(clips[0], "compilation"))
        if final is None:
            return
        request = CompileRequest(
            tuple(clips),
            final,
            cap,
            Codec(self.compile_codec.currentData()),
            self.session.preset_name,
            self.session.choice("encoder", "auto"),
        )
        self._run(lambda token, report: run_compile(request, token, report), describe_compile)

    # --- Running a job ---

    def _run(self, work: Work, describe: Callable[[Any], str]) -> None:
        self.result.setStyleSheet("")
        self.result.setText("")
        self.stage.setText("Starting...")
        self.job_bar.setValue(0)
        self.start(
            work,
            lambda result: self._done(describe(result)),
            on_progress=self._on_update,
            on_cancelled=self._cancelled,
            on_failed=self._failed,
        )

    def _on_update(self, update: object) -> None:
        match update:
            case ("stage", str(label), float(seconds)) | ("stage", str(label), int(seconds)):
                self._job_seconds = float(seconds)
                self.stage.setText(label[:1].upper() + label[1:] + "...")
                self.job_bar.setRange(0, 100 if seconds else 0)
                self.job_bar.setValue(0)
            case ("progress", Progress() as progress):
                if self._job_seconds:
                    self.job_bar.setValue(int(progress.fraction(self._job_seconds) * 100))
            case ("plan", ExportPlan() as plan):
                self.export_plan.setText(describe_plan(plan))
            case _:
                pass

    def _done(self, text: str) -> None:
        self.stage.setText("Done.")
        self.job_bar.setRange(0, 100)
        self.job_bar.setValue(100)
        self.result.setText(text)

    def _cancelled(self) -> None:
        self.stage.setText("Cancelled.")
        self.job_bar.setRange(0, 100)
        self.job_bar.setValue(0)
        self.result.setText("Cancelled: ffmpeg was stopped and the unfinished file removed.")

    def _failed(self, exc: object) -> None:
        self.stage.setText("Failed.")
        self.job_bar.setRange(0, 100)
        self.job_bar.setValue(0)
        if isinstance(exc, BaseException):
            self._error_text(self.result, dialogs.describe(exc)[1])
        self.show_error(exc)

    def _cancel(self) -> None:
        self.cancel_task()
        self.stage.setText("Cancelling...")

    def _set_busy(self, busy: bool) -> None:
        self.cancel_button.setEnabled(busy)
        for button in (self.trim_button, self.export_button, self.compile_button):
            button.setEnabled(not busy)

    def shutdown(self) -> None:
        self.player.unload()
        super().shutdown()


def describe_compile_plan(plan: CompilePlan) -> str:
    total = format_duration(plan.total_duration)
    if plan.can_copy:
        return f"{len(plan.inputs)} clips, {total}: they match, so they will be joined losslessly."
    reasons = "; ".join(plan.mismatches[:3]) + ("; ..." if len(plan.mismatches) > 3 else "")
    return (
        f"{len(plan.inputs)} clips, {total}: they differ ({reasons}), so they will be "
        "re-encoded to match the first clip."
    )
