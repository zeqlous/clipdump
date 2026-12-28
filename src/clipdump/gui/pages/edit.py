"""Clip editing: cut a clip, make it small enough to share, or join several. Every result is a
new file; the core never overwrites anything and never touches the source (invariant 9). The
page only collects choices and shows plans and results.

It is one page with two views (`CUT` and `JOIN`), chosen in the sidebar: they share the running
job and its result. Nothing here needs a library or depends on a choice made for one."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QButtonGroup, QComboBox, QLineEdit, QRadioButton, QWidget

from clipdump.core.cancel import CancelToken
from clipdump.core.compile import (
    CompilePlan,
    CompileResult,
    compile_clips,
    mismatches,
    odd_clips,
    plan_compile,
)
from clipdump.core.encoder import EncodeOptions, Progress
from clipdump.core.export import (
    AudioMix,
    Codec,
    ExportPlan,
    ExportResult,
    Quality,
    QualityHint,
    detect_export_encoders,
    export,
    plan_export,
    quality_hint,
    source_fps,
)
from clipdump.core.hwdetect import HardwareReport, detect_encoders, resolve_encoder
from clipdump.core.job import JobError, JobHooks, check_range
from clipdump.core.presets import DEFAULT_PRESET, PRESETS, Encoder, get_preset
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
from clipdump.gui.controls import (
    ElidedText,
    Segments,
    box,
    button,
    card,
    choose,
    column,
    combo,
    field,
    holder,
    labelled,
    progress_bar,
    row,
    set_text,
    text,
)
from clipdump.gui.pages.base import ActionBar, Page
from clipdump.gui.pages.compress import QUALITIES
from clipdump.gui.player import ClipPlayer
from clipdump.gui.session import LastClip, Session
from clipdump.gui.table import Cell, Column, Row, Table, table_card
from clipdump.gui.tasks import Report, Work
from clipdump.gui.theme import XS, L, M
from clipdump.gui.words import ENCODERS, codec, listing, picture, plural

Marks = tuple[float | None, float | None]  # seconds; None: the clip's own start or end

CUT, JOIN = "cut", "join"  # the views
TITLES = {CUT: "Cut or share", JOIN: "Join clips"}
PURPOSES = {
    CUT: "Cut a clip, or make it small enough to share. Always makes a new file.",
    JOIN: "Put several clips together, one after the other. Always makes a new file.",
}
SIZES: list[tuple[str, object]] = [
    ("10 MB (Discord)", "10MB"),
    ("8 MB", "8MB"),
    ("25 MB", "25MB"),
    ("Other size", None),
]
FORMATS: list[tuple[str, object]] = [
    ("H.264 (plays everywhere)", Codec.H264.value),
    ("HEVC (sharper, newer devices)", Codec.HEVC.value),
]
SOUND: list[tuple[str, object]] = [("Mix all tracks", "mix"), ("First track only", "first")]
JOIN_COLUMNS = [
    Column("Order", "number"),
    Column("Clip", stretch=True),
    Column("Length", "number"),
    Column("Picture", drop=1),
    Column("Codec", drop=2),
    Column("Size", "number"),
]


# --- Background work (no Qt) -------------------------------------------------------------------


def _hooks(token: CancelToken, report: Report) -> JobHooks:
    return JobHooks(
        on_stage=lambda label, seconds: report(("stage", label, seconds)),
        on_progress=lambda progress: report(("progress", progress)),
        cancel=token,
    )


def compress_options(preset: str, encoder: str) -> EncodeOptions:
    """For exact cuts and joins that are encoded again."""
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
    sound = plural(tracks, "sound track") if tracks else "no sound"
    return (
        f"{picture(v.width, v.height, float(source_fps(info)))}, "
        f"{format_duration(info.duration)} long, {codec(v.codec_name)}, {sound}, "
        f"{format_size(info.size_bytes)}"
    )


def describe_plan(plan: ExportPlan, info: MediaInfo) -> tuple[str, str]:
    """(what the small clip will be, how that compares to the original)"""
    rate = float(source_fps(info))
    head = (
        f"{picture(plan.width, plan.height, float(plan.fps))}, {format_bitrate(plan.video_bitrate)}"
    )
    smaller = (plan.width, plan.height) != (info.video.width, info.video.height)
    if smaller or plan.fps != source_fps(info):
        original = picture(info.video.width, info.video.height, rate)
        return head, f"Less sharp than the original ({original}), so that it fits."
    if 0 < info.estimated_video_bitrate <= plan.video_bitrate:
        return head, "About as sharp as the original. It comes out smaller than the limit."
    return head, "Same picture size as the original, with less detail in fast scenes."


QUALITY_TONES = {Quality.GOOD: "good", Quality.FAIR: "warn", Quality.POOR: "error"}
QUALITY_WORDS = {
    Quality.GOOD: "good",
    Quality.FAIR: "fair, some detail is lost",
    Quality.POOR: "poor, expect blur and blocks",
}


def describe_hint(hint: QualityHint, selected: float, cap: int) -> tuple[str, str]:
    """(the selection and how it will look, how long it may be and still look good)"""
    head = f"{format_duration(selected)} selected. Quality: {QUALITY_WORDS[hint.quality]}."
    longest = int(hint.longest_good)  # rounded down: it has to be true
    size = f"{cap / 1_000_000:g} MB"
    if longest < 1:
        return head, f"{size} is too small for a part of this clip to look good."
    return head, f"Looks good up to about {format_duration(longest)} at {size}."


def describe_trim(result: TrimResult) -> str:
    words = (
        f"{format_size(result.size_bytes)}, from {format_time(result.start)} to "
        f"{format_time(result.end)}."
    )
    if result.snapped:
        moved = result.requested_start - result.start
        words += f" It starts {moved:.3f} s earlier than asked, where a lossless cut can start."
    return words


def describe_export(result: ExportResult) -> str:
    words = (
        f"{format_size(result.size_bytes)}, {result.size_bytes / result.cap_bytes:.0%} of the "
        f"{result.cap_bytes / 1_000_000:g} MB limit."
    )
    if result.ssim_scores:
        words += f" Similarity to the original: {min(result.ssim_scores):.3f} at its worst."
    return words


def describe_compile(result: CompileResult) -> str:
    how = "joined without any quality loss" if result.copied else "encoded again to match"
    words = f"{format_size(result.size_bytes)}, {how}."
    if result.fell_back:
        words += f" Joining without loss failed its check ({result.copy_failure})."
    if result.export is not None:
        words += f" That is {result.export.size_bytes / result.export.cap_bytes:.0%} of the limit."
    return words


def describe_join(plan: CompilePlan) -> tuple[str, str]:
    """(how the clips will be joined, a tip)"""
    if plan.can_copy:
        return "The clips match, so they are joined as they are, without any quality loss.", ""
    first = plan.inputs[0]
    target = picture(first.video.width, first.video.height, float(source_fps(first)))
    odd = odd_clips(plan.inputs)
    if len(odd) == 1:
        (clip,) = odd
        what = listing(clip.differences)
        head = (
            f"Clip {clip.number} has a different {what}, so all clips are encoded again to match "
            f"clip 1 ({target})."
        )
        rest = len(plan.inputs) - 1
        tip = f"Remove clip {clip.number} to join the rest without any quality loss."
        return head, tip if rest > 1 else ""
    numbers = listing([str(clip.number) for clip in odd])
    return (
        f"Clips {numbers} differ from clip 1, so all are encoded again to match it ({target}).",
        "",
    )


def usable_marks(marks: Marks, duration: float) -> Marks:
    """Remembered marks, unless the clip is another one by now and they do not fit in it. The
    player rounds a clip's length, so an end just past it is fine."""
    mark_in, mark_out = marks
    start = 0.0 if mark_in is None else mark_in
    end = duration if mark_out is None else mark_out
    return marks if 0 <= start < end <= duration + 0.05 else (None, None)


def suggest_output(source: Path, tag: str, folder: Path | None = None) -> Path:
    """`<stem>-<tag>.mp4` next to the source (or in `folder`), numbered if taken."""
    base = (folder or source.parent) / f"{source.stem}-{tag}.mp4"
    candidate, number = base, 2
    while candidate.exists():
        candidate = base.with_name(f"{base.stem} ({number}).mp4")
        number += 1
    return candidate


# --- The page ----------------------------------------------------------------------------------


class SizeChoice:
    """A drop-down of usual size limits, with a field for any other."""

    def __init__(self, on_change: Callable[[], object], *, unlimited: bool = False) -> None:
        items = [("No limit", "none"), *SIZES] if unlimited else SIZES
        self.combo = combo(items, self._changed)
        self.custom = field("e.g. 50MB")
        self.custom.hide()
        self.custom.textChanged.connect(lambda _t: on_change())
        self._on_change = on_change

    def _changed(self) -> None:
        self.custom.setVisible(self.combo.currentData() is None)
        self._on_change()

    @property
    def limited(self) -> bool:
        return self.combo.currentData() != "none"

    def cap(self) -> int:
        """Bytes for the chosen size. Raises ValueError for a bad size."""
        value = self.combo.currentData()
        return parse_size(str(value) if value is not None else self.custom.text())


@dataclass(frozen=True, slots=True)
class JoinClip:
    key: int  # the same file may be in the list twice
    path: Path


class EncodeChoice:
    """Quality and encoder for clips that are encoded again. They are Clip editing's own: the
    choices on the Compress page are about the library."""

    def __init__(self, session: Session, on_change: Callable[[], object]) -> None:
        self._session = session
        self._on_change = on_change
        self.quality = combo([(title, name) for name, (title, _note) in QUALITIES.items()])
        self.encoder = combo([])
        self.fill(None)
        self.quality.activated.connect(lambda _i: self._chosen("clip_quality", self.quality))
        self.encoder.activated.connect(lambda _i: self._chosen("clip_encoder", self.encoder))
        self.widget = holder(
            row(
                (labelled("Quality", self.quality), 1),
                (labelled("Encoder", self.encoder), 1),
                gap=M,
            )
        )

    def fill(self, report: HardwareReport | None) -> None:
        """Offer what works on this PC. Until that is tested (None), an encoder chosen earlier
        stays chosen, so a quick start does not swap it for another one (invariant 4). If the
        test says it does not work here, the box goes back to Automatic, as on Compress."""
        earlier = self._session.choice("clip_encoder", "auto")
        self.encoder.clear()
        self.encoder.addItem("Automatic", "auto")
        for encoder in Encoder:
            works = encoder in report.working if report is not None else encoder.value == earlier
            if works or encoder is Encoder.CPU:
                name = ENCODERS[encoder]
                self.encoder.addItem(name[:1].upper() + name[1:], encoder.value)
        self.show_chosen()

    def show_chosen(self) -> None:
        quality = self._session.choice("clip_quality", DEFAULT_PRESET)
        choose(self.quality, quality if quality in PRESETS else DEFAULT_PRESET)
        choose(self.encoder, self._session.choice("clip_encoder", "auto"))

    def _chosen(self, key: str, box: QComboBox) -> None:
        self._session.remember(key, str(box.currentData()))
        self._on_change()

    @property
    def preset(self) -> str:
        return str(self.quality.currentData())

    @property
    def encoder_name(self) -> str:
        return str(self.encoder.currentData())


class EditPage(Page):
    title = "Clip editing"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.view = CUT
        self.info: MediaInfo | None = None
        self._opening: Path | None = None  # the clip that was asked for last
        self.saved: Path | None = None
        self._job_seconds = 0.0
        self._job_words = ""
        self._encoders_tested = False
        self._export_reports: dict[Codec, HardwareReport] = {}
        self._testing: set[Codec] = set()  # codecs whose encoders are being tested
        self._joining: list[JoinClip] = []
        self._infos: dict[Path, MediaInfo] = {}
        self._next_key = 0
        self._ready = False  # the current choices can be saved

        self._plan_timer = QTimer(self)
        self._plan_timer.setSingleShot(True)
        self._plan_timer.setInterval(200)
        self._plan_timer.timeout.connect(self._update_plans)

        self.cut_encode = EncodeChoice(session, self._encode_chosen)
        self.join_encode = EncodeChoice(session, self._encode_chosen)
        self.cut_box = self._build_cut()
        self.join_box = self._build_join()

        # What a running or finished job says.
        self.stage = text("", "strong")
        self.job_bar = progress_bar()
        self.result_name = ElidedText("", "strong")
        self.result = text("", tone="text2", wrap=True)
        self.open_result = button("Open", self._open_saved)
        self.show_result = button("Show in folder", self._show_saved)
        self.progress_card = card(self.stage, self.job_bar)
        self.progress_card.hide()
        self.result_card = card(
            row(
                (column(self.result_name, self.result, gap=XS), 1),
                self.open_result,
                self.show_result,
            )
        )
        self.result_card.hide()

        self.cancel_button = button("Cancel", self._cancel)
        self.save_button = button("Save new clip...", self.save, kind="primary")
        self.bar = ActionBar(self.cancel_button, self.save_button)
        self.compose(
            TITLES[CUT],
            PURPOSES[CUT],
            self.progress_card,
            self.result_card,
            (self.cut_box, 1),
            (self.join_box, 1),
            bar=self.bar,
            gap=L,
        )
        self.busy_changed.connect(self._busy_changed)
        self._fill_export_encoders(test_hardware=False)  # tested when the page is first shown
        self._show_view()
        self._update_plans()

    # --- Building ---

    def _build_cut(self) -> QWidget:
        self.open_button = button("Open a clip...", self.choose_clip)
        self.clip_label = ElidedText("No clip open", "strong")
        self.clip_info = text(
            "Open a recording or a copy clipdump made, or drop one on this window.",
            "small",
            wrap=True,
        )
        self.player = ClipPlayer()
        self.player.marks_changed.connect(self._marks_changed)

        self.in_edit = QLineEdit()
        self.out_edit = QLineEdit()
        self.length_edit = QLineEdit()
        self.length_edit.setReadOnly(True)
        self.length_edit.setEnabled(False)
        for edit in (self.in_edit, self.out_edit):
            edit.editingFinished.connect(self._times_typed)
        self.range_problem = text("", "small", "error", wrap=True)
        part = card(
            text("Part to keep", "section"),
            row(
                (labelled("Start", self.in_edit), 1),
                (labelled("End", self.out_edit), 1),
                (labelled("Length", self.length_edit), 1),
                gap=M,
            ),
            self.range_problem,
        )

        self.make = Segments([("Same quality", "same"), ("Small enough to share", "share")])
        self.make.changed.connect(lambda _v: self._show_make())
        self.lossless = QRadioButton("Fast, nothing is encoded again")
        self.precise = QRadioButton("Exact to the frame, encoded again")
        self.lossless.setChecked(True)
        modes = QButtonGroup(self)
        modes.addButton(self.lossless)
        modes.addButton(self.precise)
        self.lossless.toggled.connect(self._show_exact)
        self.cut_encode.widget.hide()
        self.same_box = holder(column(self.lossless, self.precise, self.cut_encode.widget, gap=XS))

        self.limit = SizeChoice(self._schedule_plans)
        self.sound = combo(SOUND)
        self.format = combo(FORMATS, self._format_changed)
        self.export_encoder = combo([])
        self.encoder_box = holder(labelled("Encoder", self.export_encoder))
        self.encoder_box.hide()
        self.more_link = button("More settings...", self._toggle_more, kind="link")
        self.share_box = holder(
            column(
                row(
                    (column(labelled("Largest file size", self.limit.combo), self.limit.custom), 1),
                    (labelled("Sound", self.sound), 1),
                    gap=M,
                ),
                labelled("Format", self.format),
                gap=M,
            )
        )
        self.plan_head = text("", "strong", wrap=True)
        self.plan_note = text("", "small", wrap=True)
        self.quality_head = text("", "strong", wrap=True)
        self.quality_note = text("", "small", wrap=True)
        self.quality_box = holder(column(self.quality_head, self.quality_note, gap=XS))
        self.quality_box.hide()
        self.plan_box = box(
            "well", self.plan_head, self.plan_note, self.quality_box, gap=XS, margin=M
        )
        self.more_row = holder(row(self.more_link, text("encoder", "small"), None))
        what = card(
            text("What to make", "section"),
            row(self.make, None),
            self.same_box,
            self.share_box,
            self.plan_box,
            self.more_row,
            self.encoder_box,
            gap=M,
        )
        left = column(
            row((self.clip_label, 1), self.open_button),
            self.clip_info,
            (self.player, 1),
        )
        side = holder(column(part, what, None, gap=L), width=344)
        return holder(row((left, 1), side, gap=L))

    def _build_join(self) -> QWidget:
        self.clips = Table(
            JOIN_COLUMNS,
            mode="one",
            sortable=False,
            reorder=True,
            empty="Add at least two clips, in the order they should play.",
        )
        self.clips.moved.connect(self._drag_clip)
        self.clips.current_changed.connect(self._show_join_buttons)
        self.up_button = button("Move up", lambda: self._move_clip(-1))
        self.down_button = button("Move down", lambda: self._move_clip(1))
        self.remove_button = button("Remove", self._remove_clip)
        self.join_head = text("", wrap=True)
        self.join_tip = text("", tone="text2", wrap=True)
        self.join_size = SizeChoice(self._join_size_changed, unlimited=True)
        self.join_format = combo(FORMATS)
        self.join_format_box = holder(labelled("Format", self.join_format))
        self.join_format_box.hide()
        how = card(text("How they will be joined", "section"), self.join_head, self.join_tip,
                   self.join_encode.widget, None)  # fmt: skip
        limit = card(
            text("Largest file size", "section"),
            row((self.join_size.combo, 1), (self.join_size.custom, 1)),
            self.join_format_box,
            text(
                "With a limit, the joined clip is made as good as fits in it.", "small", wrap=True
            ),
            None,
        )
        layout = column(
            row(
                text("Clips, in the order they play", "section"),
                None,
                self.up_button,
                self.down_button,
                self.remove_button,
                button("Add clips...", self.add_clips),
            ),
            (table_card(self.clips), 1),
            text("You can also drag rows to change the order.", "small"),
            M,
            row((how, 1), (limit, 1), gap=L),
            gap=M,
        )
        layout.addStretch(0)
        return holder(layout)

    # --- Views ---

    def refresh(self) -> None:
        if Codec(self.format.currentData()) not in self._export_reports:
            self._fill_export_encoders()
        if not self._encoders_tested:
            self._encoders_tested = True
            self.lookup(
                lambda _t, _r: detect_encoders(),  # quick after the first time
                self._encoders_found,
                on_failed=lambda _exc: None,  # automatic and the processor stay on offer
            )
        self._schedule_plans()

    def take_focus(self) -> bool:
        """An open clip can be played and marked with the keys at once."""
        if self.view != CUT or self.info is None:
            return False
        self.player.setFocus()
        return True

    def show_view(self, view: str) -> None:
        """`CUT` or `JOIN`."""
        if view == self.view:
            return
        self.view = view
        self.title_label.setText(TITLES[view])
        self.purpose_label.setText(PURPOSES[view])
        self.result_card.hide()  # it was about the other view
        self.player.player.pause()  # not on screen any more
        self._show_view()

    def _show_view(self) -> None:
        cut = self.view == CUT
        self.cut_box.setVisible(cut)
        self.join_box.setVisible(not cut)
        self._show_make()
        self._show_join()

    def _show_make(self) -> None:
        share = self.make.value == "share"
        self.share_box.setVisible(share)
        self.more_row.setVisible(share)
        self.encoder_box.setVisible(share and self.more_link.text() != "More settings...")
        self.same_box.setVisible(not share)
        self._schedule_plans()

    def _show_exact(self) -> None:
        self.cut_encode.widget.setVisible(self.precise.isChecked())
        self._schedule_plans()

    def _encoders_found(self, report: object) -> None:
        assert isinstance(report, HardwareReport)
        self.cut_encode.fill(report)
        self.join_encode.fill(report)

    def _encode_chosen(self) -> None:
        """Cutting and joining share the choice."""
        self.cut_encode.show_chosen()
        self.join_encode.show_chosen()

    def _toggle_more(self) -> None:
        closed = self.more_link.text() == "More settings..."
        self.more_link.setText("Fewer settings" if closed else "More settings...")
        self.encoder_box.setVisible(closed)

    def _busy_changed(self, busy: bool) -> None:
        if not busy:
            self.session.set_clip_job("")
        self._show_bar()

    def _show_bar(self) -> None:
        cut = self.view == CUT
        self.cancel_button.setVisible(self.busy)
        self.cancel_button.setEnabled(self.busy)
        self.progress_card.setVisible(self.busy)
        self.save_button.setText("Save new clip..." if cut else "Save joined clip...")
        ready = self._ready if cut else self._plan() is not None
        self.save_button.setEnabled(ready and not self.busy)
        if cut:
            self.bar.say("", "The original clip is not changed")
        else:
            known = [self._infos[c.path] for c in self._joining if c.path in self._infos]
            total = format_duration(sum(i.duration for i in known))
            self.bar.say(
                f"{plural(len(self._joining), 'clip')}, {total} long",
                "The original clips are not changed",
            )

    # --- One clip: open, marks, plans ---

    def choose_clip(self) -> bool:
        """Ask for a clip and open it. False: none was chosen."""
        start = self.session.choice("clip_folder", "")
        chosen = dialogs.ask_open_clips(self, Path(start) if start else None, many=False)
        if chosen:
            self.open_clip(chosen[0])
        return bool(chosen)

    def continue_last(self) -> None:
        """The clip of last time with its marks, unless it is still open."""
        last = self.session.last_clip
        if last is not None and (self.info is None or self.info.path != last.path):
            self.open_clip(last.path, (last.mark_in, last.mark_out))

    def open_clip(self, path: Path, marks: Marks = (None, None)) -> None:
        self.session.remember("clip_folder", str(path.parent))
        self.info = None
        self._opening = path
        self.clip_label.setText(path.name)
        self.clip_info.setText("Reading...")
        self.result_card.hide()
        self.lookup(
            lambda _t, _r: probe(path),
            lambda info: self._probed(path, info, marks),
            on_failed=lambda exc: self._probe_failed(path, exc),
        )

    def _probed(self, path: Path, info: object, marks: Marks) -> None:
        assert isinstance(info, MediaInfo)
        if path != self._opening:
            return  # another clip was opened meanwhile
        self.info = info
        self.clip_info.setText(describe_info(info))
        self.open_button.setText("Open another clip...")
        mark_in, mark_out = usable_marks(marks, info.duration)
        self.player.load(info.path, source_fps(info), mark_in or 0.0)
        self.player.set_marks(mark_in, mark_out)
        self._remember_clip()
        if self.isVisible():
            self.take_focus()
        self._schedule_plans()

    def _remember_clip(self) -> None:
        """For "Continue" on Home."""
        if self.info is not None:
            self.session.set_last_clip(LastClip(self.info.path, *self.marks()))

    def _probe_failed(self, path: Path, exc: object) -> None:
        if path != self._opening:
            return
        self.clip_label.setText("No clip open")
        self.clip_info.setText("That file could not be read.")
        self.player.unload()
        self._schedule_plans()
        self.show_error(exc)

    def marks(self) -> Marks:
        return self.player.mark_in, self.player.mark_out

    def _marks_changed(self) -> None:
        self._schedule_plans()
        self._show_times()

    def _show_times(self) -> None:
        span = self._range()
        start, end = span if span is not None else (0.0, 0.0)
        self.in_edit.setText(format_time(start))
        self.out_edit.setText(format_time(end))
        self.length_edit.setText(format_time(max(end - start, 0.0)))

    def _times_typed(self) -> None:
        if self.info is None:
            return
        try:
            start, end = parse_time(self.in_edit.text()), parse_time(self.out_edit.text())
        except ValueError as exc:
            self.range_problem.setText(str(exc))
            self.range_problem.show()
            return
        # The clip's own start and end mean "no mark", to the precision the fields show.
        mark_in = start if start > 0 else None
        mark_out = end if format_time(end) != format_time(self.info.duration) else None
        if (mark_in, mark_out) != self.marks():
            self.player.set_marks(mark_in, mark_out)
            self.player.seek(start)

    def _range(self) -> tuple[float, float] | None:
        """(start, end) of the marked part, unmarked ends meaning the clip's start/end."""
        if self.info is None:
            return None
        mark_in, mark_out = self.marks()
        return (mark_in or 0.0, self.info.duration if mark_out is None else mark_out)

    def _schedule_plans(self) -> None:
        self._plan_timer.start()

    def _say(
        self, head: str, note: str = "", *, problem: bool = False, ready: bool = False
    ) -> None:
        """Fill the box that tells what will be saved. `ready`: it can be saved now."""
        self.quality_box.hide()  # `_plan_share` shows it again
        set_text(self.plan_head, head, "error" if problem else "text")
        self.plan_note.setText(note)
        self.plan_note.setVisible(bool(note))
        self._ready = ready
        self._show_bar()

    def _update_plans(self) -> None:
        """Show what saving would make, before anything is made."""
        self._remember_clip()
        self._show_times()
        self.range_problem.hide()
        span, info = self._range(), self.info
        if span is None or info is None:
            self._say("Open a clip first")
            return
        start, end = span
        try:
            check_range(start, end, info.duration)
        except JobError as exc:
            self.range_problem.setText(str(exc))
            self.range_problem.show()
            self._say("Choose a part inside the clip", problem=True)
            return
        if self.make.value == "share":
            self._plan_share(info, start, end)
        elif self.marks() == (None, None):
            self._say(
                "Choose a start or an end first",
                "Drag an end of the timeline, or use Start here and End here.",
            )
        elif self.precise.isChecked():
            self._say(
                f"From {format_time(start)} to {format_time(end)}, exactly",
                "The part is encoded again, so the original's quality is not fully kept.",
                ready=True,
            )
        else:
            self._say("Looking for the closest place to cut...")
            self.lookup(
                lambda _t, _r: (start, find_keyframe(info, start).time),
                self._keyframe_found,
                on_failed=lambda exc: self._say(str(exc), problem=True),
            )

    def _plan_share(self, info: MediaInfo, start: float, end: float) -> None:
        codec = Codec(self.format.currentData())
        try:
            cap = self.limit.cap()
            plan = plan_export(info, cap, start, end, codec)
        except (JobError, ValueError) as exc:
            self._say("This does not work yet", str(exc), problem=True)
        else:
            self._say(*describe_plan(plan, info), ready=True)
            hint = quality_hint(info, plan, cap, codec)
            head, note = describe_hint(hint, end - start, cap)
            set_text(self.quality_head, head, QUALITY_TONES[hint.quality])
            self.quality_note.setText(note)
            self.quality_box.show()

    def _keyframe_found(self, found: object) -> None:
        requested, keyframe = found  # type: ignore[misc]
        span = self._range()
        same = self.make.value == "same" and self.lossless.isChecked()
        if span is None or span[0] != requested or not same or self.marks() == (None, None):
            return  # something changed meanwhile; a newer lookup is on its way
        note = "The picture and sound are copied as they are."
        if requested - keyframe > 1e-6:
            note = (
                f"The start moves back {requested - keyframe:.3f} s, to the closest place where a "
                "clip can be cut without encoding it again."
            )
        self._say(f"From {format_time(keyframe)} to {format_time(span[1])}", note, ready=True)

    # --- Encoders for sharing ---

    def _format_changed(self) -> None:
        self._fill_export_encoders()
        self._schedule_plans()

    def _fill_export_encoders(self, *, test_hardware: bool = True) -> None:
        codec = Codec(self.format.currentData())
        encoders = self.export_encoder
        encoders.clear()
        encoders.addItem("Processor (most exact size)", Encoder.CPU.value)
        encoders.addItem("Automatic", "auto")
        report = self._export_reports.get(codec)
        if report is None:
            if not test_hardware or codec in self._testing:
                return
            self._testing.add(codec)
            self.lookup(
                lambda _t, _r: (codec, detect_export_encoders(codec)),
                self._export_encoders_found,
                on_failed=lambda _exc: None,  # the processor still works; nothing to report
            )
            return
        for encoder in Encoder:
            if encoder is not Encoder.CPU and encoder in report.working:
                encoders.addItem(f"{ENCODERS[encoder]} (faster)", encoder.value)

    def _export_encoders_found(self, found: object) -> None:
        codec, report = found  # type: ignore[misc]
        self._testing.discard(codec)
        self._export_reports[codec] = report
        if Codec(self.format.currentData()) == codec:
            chosen = self.export_encoder.currentData()
            self._fill_export_encoders()
            self.export_encoder.setCurrentIndex(max(self.export_encoder.findData(chosen), 0))

    # --- Saving ---

    def save(self) -> None:
        """The page's one button."""
        if self.view == JOIN:
            self.start_compile()
        elif self.make.value == "share":
            self.start_export()
        else:
            self.start_trim()

    def _ask_output(self, caption: str, suggestion: Path) -> Path | None:
        return dialogs.ask_save_path(self, caption, suggestion)

    def start_trim(self) -> None:
        span = self._range()
        if self.info is None or span is None or self.marks() == (None, None):
            dialogs.show_warning(self, "Choose a part", "Open a clip and set a start or an end.")
            return
        final = self._ask_output("Save the new clip as", suggest_output(self.info.path, "cut"))
        if final is None:
            return
        request = TrimRequest(
            self.info.path,
            final,
            span[0],
            span[1],
            self.precise.isChecked(),
            self.cut_encode.preset,
            self.cut_encode.encoder_name,
        )
        self._run(lambda token, report: run_trim(request, token, report), describe_trim)

    def start_export(self) -> None:
        if self.info is None:
            dialogs.show_warning(self, "Open a clip", "Open a clip to share first.")
            return
        try:
            cap = self.limit.cap()
        except ValueError as exc:
            self.show_error(exc)
            return
        tag = f"{cap / 1_000_000:g}MB"
        final = self._ask_output("Save the new clip as", suggest_output(self.info.path, tag))
        if final is None:
            return
        mark_in, mark_out = self.marks()
        request = ExportRequest(
            self.info.path,
            final,
            cap,
            mark_in,
            mark_out,
            Codec(self.format.currentData()),
            str(self.export_encoder.currentData()),
            self.sound.currentData(),
        )
        self._run(lambda token, report: run_export(request, token, report), describe_export)

    # --- Joining ---

    def add_clips(self) -> None:
        start = self.session.choice("clip_folder", "")
        for path in dialogs.ask_open_clips(self, Path(start) if start else None, many=True):
            self.session.remember("clip_folder", str(path.parent))
            self.add_clip(path)

    def add_clip(self, path: Path) -> None:
        self._joining.append(JoinClip(self._next_key, path))
        self._next_key += 1
        if path not in self._infos:
            self.lookup(
                lambda _t, _r: probe(path),
                lambda info: self._clip_read(path, info),
                on_failed=lambda exc: self._clip_unreadable(path, exc),
            )
        self._show_join()

    def _clip_read(self, path: Path, info: object) -> None:
        assert isinstance(info, MediaInfo)
        self._infos[path] = info
        self._show_join()

    def _clip_unreadable(self, path: Path, exc: object) -> None:
        self._joining = [c for c in self._joining if c.path != path]
        self._show_join()
        self.show_error(exc)

    def compile_list(self) -> list[Path]:
        return [clip.path for clip in self._joining]

    def _place(self) -> int:
        """Where the selected clip is in the order, or -1."""
        key = self.clips.current_key()
        return next((i for i, c in enumerate(self._joining) if c.key == key), -1)

    def _remove_clip(self) -> None:
        place = self._place()
        if place >= 0:
            del self._joining[place]
            self._show_join()
            if self._joining:
                self.clips.set_current(self._joining[min(place, len(self._joining) - 1)].key)
            self._show_join_buttons()

    def _move_clip(self, step: int) -> None:
        self._drag_clip(self._place(), self._place() + step)

    def _drag_clip(self, source: int, target: int) -> None:
        if source >= 0 and 0 <= target < len(self._joining):
            clip = self._joining.pop(source)
            self._joining.insert(target, clip)
            self._show_join()

    def _plan(self) -> CompilePlan | None:
        """How the clips would be joined, once there are two and all have been read."""
        infos = [self._infos.get(clip.path) for clip in self._joining]
        known = tuple(i for i in infos if i is not None)
        if len(known) < 2 or len(known) < len(infos):
            return None
        return CompilePlan(known, mismatches(known))

    def _show_join(self) -> None:
        self.clips.set_rows(
            _join_row(clip.key, number, clip.path, self._infos.get(clip.path))
            for number, clip in enumerate(self._joining, start=1)
        )
        plan = self._plan()
        if plan is not None:
            head, tip = describe_join(plan)
        elif len(self._joining) < 2:
            head, tip = "Add at least two clips, in the order they should play.", ""
        else:
            head, tip = "Reading the clips...", ""
        self.join_head.setText(head)
        self.join_tip.setText(tip)
        self.join_tip.setVisible(bool(tip))
        self._show_join_encode()
        self._show_join_buttons()
        self._show_bar()

    def _show_join_buttons(self) -> None:
        place = self._place()
        self.up_button.setEnabled(place > 0)
        self.down_button.setEnabled(0 <= place < len(self._joining) - 1)
        self.remove_button.setEnabled(place >= 0)

    def _join_size_changed(self) -> None:
        self.join_format_box.setVisible(self.join_size.limited)
        self._show_join_encode()

    def _show_join_encode(self) -> None:
        """Clips that match are copied: then there is nothing to choose, unless they also have to
        fit a size."""
        plan = self._plan()
        needed = plan is not None and (not plan.can_copy or self.join_size.limited)
        self.join_encode.widget.setVisible(needed)

    def start_compile(self) -> None:
        clips = self.compile_list()
        if len(clips) < 2:
            dialogs.show_warning(self, "Add clips", "Add at least two clips to join.")
            return
        cap = None
        if self.join_size.limited:
            try:
                cap = self.join_size.cap()
            except ValueError as exc:
                self.show_error(exc)
                return
        final = self._ask_output("Save the joined clip as", suggest_output(clips[0], "joined"))
        if final is None:
            return
        request = CompileRequest(
            tuple(clips),
            final,
            cap,
            Codec(self.join_format.currentData()),
            self.join_encode.preset,
            self.join_encode.encoder_name,
        )
        self._run(lambda token, report: run_compile(request, token, report), describe_compile)

    # --- Running a job ---

    def _run(self, work: Work, describe: Callable[[Any], str]) -> None:
        self.saved = None
        self.result_card.hide()
        self.stage.setText("Starting...")
        self._job_words = "starting"
        self.session.set_clip_job(self._job_words)
        self.job_bar.setRange(0, 0)
        self.player.player.pause()
        self.start(
            work,
            lambda result: self._done(result, describe(result)),
            on_progress=self._on_update,
            on_cancelled=self._cancelled,
            on_failed=self._failed,
        )

    def _on_update(self, update: object) -> None:
        match update:
            case ("stage", str(label), float(seconds)) | ("stage", str(label), int(seconds)):
                self._job_seconds = float(seconds)
                self.stage.setText(label[:1].upper() + label[1:] + "...")
                self._job_words = label
                self.session.set_clip_job(label)
                self.job_bar.setRange(0, 100 if seconds else 0)
                self.job_bar.setValue(0)
            case ("progress", Progress() as progress):
                if self._job_seconds:
                    percent = int(progress.fraction(self._job_seconds) * 100)
                    self.job_bar.setValue(percent)
                    self.session.set_clip_job(f"{self._job_words}, {percent}%")
            case _:
                pass

    def _show_result(self, head: str, words: str, tone: str = "text") -> None:
        set_text(self.result_name, head, tone)
        self.result.setText(words)
        self.open_result.setVisible(self.saved is not None)
        self.show_result.setVisible(self.saved is not None)
        self.result_card.show()

    def _done(self, result: object, words: str) -> None:
        assert isinstance(result, TrimResult | ExportResult | CompileResult)
        self.saved = result.output
        self._show_result(f"Saved {result.output.name}", words)

    def _cancelled(self) -> None:
        self._show_result("Cancelled", "Nothing was saved. The unfinished file was removed.")

    def _failed(self, exc: object) -> None:
        if isinstance(exc, BaseException):
            self._show_result("That did not work", dialogs.describe(exc)[1], "error")
        self.show_error(exc)

    def _cancel(self) -> None:
        self.cancel_task()
        self.cancel_button.setEnabled(False)
        self.stage.setText("Cancelling...")

    def _open_saved(self) -> None:
        if self.saved is not None:
            dialogs.open_file(self.saved)

    def _show_saved(self) -> None:
        if self.saved is not None:
            dialogs.open_folder(self.saved)

    def shutdown(self) -> None:
        self._remember_clip()
        self.player.unload()
        super().shutdown()


def _join_row(key: int, number: int, path: Path, info: MediaInfo | None) -> Row:
    name = Cell(path.name, tip=str(path))
    if info is None:
        waiting = Cell("...", tone="text2")
        return Row(key, (Cell(str(number)), name, waiting, waiting, waiting, waiting))
    v = info.video
    return Row(
        key,
        (
            Cell(str(number)),
            name,
            Cell(format_duration(info.duration)),
            Cell(picture(v.width, v.height, float(source_fps(info)))),
            Cell(codec(v.codec_name)),
            Cell(format_size(info.size_bytes)),
        ),
    )
