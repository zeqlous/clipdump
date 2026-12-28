"""Compress page: choose what and how, run it with live progress, and see what came of it.
Every decision (what is done, what is skipped, whether a copy is kept) is made by the core's
`run_batch`, exactly as for the CLI."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QDoubleSpinBox

from clipdump.core.batch import (
    BatchHooks,
    BatchOptions,
    BatchResult,
    FileResult,
    Status,
    check_scope,
    run_batch,
)
from clipdump.core.cancel import CancelToken
from clipdump.core.encoder import AudioMode, EncodeOptions, Progress
from clipdump.core.hwdetect import HardwareReport, detect_encoders, resolve_encoder
from clipdump.core.lock import output_lock
from clipdump.core.overview import FileState, FileStatus, for_preset, work_in
from clipdump.core.presets import Encoder, Preset, get_preset
from clipdump.core.quarantine import MoveResult, PurgeReport, log_to_vault, purge
from clipdump.core.scan import VideoFile
from clipdump.core.units import format_duration, format_size
from clipdump.core.vault import Vault, default_vault_path
from clipdump.core.verify import VerifyOptions
from clipdump.gui import dialogs
from clipdump.gui.clip_actions import ClipActions, Targets, targets_of
from clipdump.gui.controls import (
    Choice,
    ElidedText,
    Segments,
    Tile,
    button,
    card,
    checkbox,
    choose,
    clear_layout,
    column,
    combo,
    exclusive,
    holder,
    labelled,
    notice,
    progress_bar,
    row,
    set_text,
    text,
    tiles,
)
from clipdump.gui.pages.base import ActionBar, NextCard, Page
from clipdump.gui.session import Session
from clipdump.gui.steps import NAMES, Step, following
from clipdump.gui.table import Cell, Column, Row, Table, table_card
from clipdump.gui.tasks import Report
from clipdump.gui.theme import XL, XS, XXL, M, S
from clipdump.gui.words import ENCODERS, RESULTS, is_problem, listing, outcome, plural, size

PURPOSE = "Makes smaller copies in your output folder. Your originals are never changed here."
AUDIO_CHOICES: list[tuple[str, object]] = [("All tracks", "all"), ("First track only", "first")]
QUALITIES = {  # the order they are offered in; keys are the CLI's preset names
    "archive": ("Smallest files", "For clips you rarely watch"),
    "balanced": ("Balanced", "Hard to tell from the original"),
    "quality": ("Best quality", "For clips you want to edit later"),
}
GAME_COLUMNS = [
    Column("Game", stretch=True),
    Column("Clips to do", "number"),
    Column("Their size", "number", drop=1),
    Column("Can save", "number"),
]
RESULT_COLUMNS = [
    Column("Clip", stretch=True),
    Column("Result"),
    Column("Saved", "number"),
    Column("Smaller by", "number", drop=2),
    Column("Time", "number", drop=1),
]


class View(Enum):
    SETUP = "setup"
    RUN = "run"
    DONE = "done"


@dataclass(frozen=True, slots=True)
class Request:
    """Everything one run needs, collected from the page on the UI thread."""

    out_dir: Path
    preset: str
    encoder: str  # "auto" or an Encoder value
    audio: AudioMode
    ssim: float
    retry_larger: bool
    only: tuple[Path, ...]  # game folders and single clips
    dry_run: bool


# --- Background work (no Qt here) -------------------------------------------------------------


def detect(_token: CancelToken, _report: Report) -> HardwareReport:
    return detect_encoders()  # cached for the whole session after the first call


def _log_purge(out_dir: Path, results: list[MoveResult]) -> None:
    vault_path = default_vault_path(out_dir)
    if results and vault_path.is_file():
        with Vault.open(vault_path) as vault:
            log_to_vault(vault, out_dir, "purge", results)


def run_compress(request: Request, token: CancelToken, report: Report) -> BatchResult:
    """What the Start and Preview buttons run. Mirrors `clipdump compress`: check the folders
    before creating anything, run the user's retention purge (real runs only), open the vault,
    run the batch."""
    check_scope(request.out_dir)
    preset = get_preset(request.preset)
    encoder = resolve_encoder(request.encoder, detect_encoders())
    report(("encoder", encoder))
    # Held for the whole run, so nothing else can touch this output folder in between. A
    # preview only reads, so it may run next to anything.
    lock = nullcontext() if request.dry_run else output_lock(request.out_dir, "compress")
    with lock:
        return _run_locked(request, preset, encoder, token, report)


def _run_locked(
    request: Request,
    preset: Preset,
    encoder: Encoder,
    token: CancelToken,
    report: Report,
) -> BatchResult:
    if not request.dry_run:
        purged = purge(request.out_dir)  # invariant 8: purge runs when a command runs
        removed = [r for r in purged.results if r.ok]
        if purged.results:
            report(("purged", purged))
        _log_purge(request.out_dir, removed)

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
        return run_batch(None, request.out_dir, options, hooks, vault=vault, only=request.only)
    finally:
        if vault is not None:
            vault.close()


# --- The page ---------------------------------------------------------------------------------


class CompressPage(Page):
    title = NAMES[Step.COMPRESS]
    step = Step.COMPRESS
    overview_wanted = Signal()
    replace_wanted = Signal()

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self._report: HardwareReport | None = None
        self._detecting = False
        self._view = View.SETUP
        self._dry_run = False
        self._results: list[FileResult] = []
        self._duration = 0.0  # of the clip being encoded, for its progress bar
        self._total = 0
        self._asked: tuple[Path, ...] | None = None  # the selection the table was filled for
        self._filling = False
        # Results can come faster than a table should be rebuilt (clips that were done before).
        self._refill = QTimer(self)
        self._refill.setSingleShot(True)
        self._refill.setInterval(150)
        self._refill.timeout.connect(self._show_results)

        self._build_setup()
        self._build_run()
        self.notices = column(gap=M)
        self.notice_box = holder(self.notices)
        self.notice_box.hide()

        self.preview_button = button("Preview", lambda: self.run(dry_run=True))
        self.preview_button.setToolTip("Shows what would be compressed. Writes nothing.")
        self.start_button = button(
            "Start compressing", lambda: self.run(dry_run=False), kind="primary"
        )
        self.cancel_button = button("Cancel", self._cancel)
        self.more_button = button("Compress more", self.show_setup)
        self.next_button = button("Go to Free up space", self.replace_wanted.emit, kind="primary")
        self.missing_button = button("", self._go_missing, kind="primary")
        self._missing = Step.ADD  # where `missing_button` leads
        self.next_card = NextCard()
        self.ticked = ClipActions(self, Step.COMPRESS)
        self.ticked.changed.connect(self._acted)
        self.bar = ActionBar(
            self.cancel_button,
            self.more_button,
            self.preview_button,
            self.start_button,
            self.next_button,
            self.missing_button,
        )
        self.compose(
            self.title, PURPOSE, self.notice_box, (self.setup_box, 1), (self.run_box, 1),
            self.ticked, self.next_card, bar=self.bar,
        )  # fmt: skip

        session.overview_changed.connect(self._fill)
        session.folders_changed.connect(self._fill)
        session.selection_changed.connect(self._new_selection)
        session.steps_changed.connect(self._show_bar)
        self.busy_changed.connect(lambda _busy: self._show_bar())
        self.busy_changed.connect(self._ended)
        self.show_setup()

    def _build_setup(self) -> None:
        session = self.session
        self.games = Table(
            GAME_COLUMNS, mode="check", sort=(3, True), empty="Nothing left to compress."
        )
        self.games.checked_changed.connect(self._selection_changed)
        self.where = ElidedText("", "strong")
        self.quality = {
            name: Choice(title, text(note, "small", wrap=True), aside=text("", "small", "text"))
            for name, (title, note) in QUALITIES.items()
        }
        exclusive(list(self.quality.values()))
        self.quality[session.preset_name].radio.setChecked(True)
        for name, choice in self.quality.items():
            choice.chosen.connect(lambda n=name: self._quality_chosen(n))

        self.encoder = combo([("Automatic", "auto")], width=250)
        self.encoder_note = text("Testing what works on this PC...", "small", wrap=True)
        self.audio = combo(AUDIO_CHOICES, width=180)
        choose(self.audio, session.choice("audio", "all"))
        self.ssim = QDoubleSpinBox()
        self.ssim.setRange(0.5, 0.999)
        self.ssim.setDecimals(3)
        self.ssim.setSingleStep(0.005)
        self.ssim.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        self.ssim.setFixedWidth(110)
        self.ssim.setValue(get_preset(session.preset_name).ssim_threshold)
        self.retry_larger = checkbox("Try clips again that did not get smaller last time")
        self.retry_larger.toggled.connect(lambda _on: self._fill())
        self.more = card(
            row(labelled("Audio", self.audio), labelled("Minimum similarity", self.ssim), None,
                gap=XL),
            text("A copy less similar to its original than this (1 is identical) is thrown away. "
                 "The default fits the chosen quality.", "small", wrap=True),
            self.retry_larger,
            gap=M,
        )  # fmt: skip
        self.more.hide()
        self.more_link = button("More settings...", self._toggle_more, kind="link")
        left = column(
            row(
                text("What to compress", "section"),
                None,
                button("Choose games...", self.overview_wanted.emit),
            ),
            table_card(self.games),
            text(
                "Only clips that are not compressed yet. Clips that are already small enough, or "
                "did not get smaller last time, are left alone.",
                "small",
                wrap=True,
            ),
            M,
            text("Where the copies go", "section"),
            card(
                row((self.where, 1), button("Open", self._open_output)),
                text("Each game has its own folder there.", "small"),
                gap=XS,
            ),
            gap=M,
        )
        left.addStretch(0)
        right = column(
            text("Quality", "section"),
            *self.quality.values(),
            M,
            text("Encoder", "section"),
            card(row(self.encoder, None), self.encoder_note),
            row(self.more_link, text("audio, minimum similarity, retry", "small"), None),
            self.more,
            None,
            gap=M,
        )
        self.setup_box = holder(row((left, 3), (right, 2), gap=XXL))

    def _build_run(self) -> None:
        self.all_label = text("")
        self.all_bar = progress_bar()
        self.clip_name = ElidedText("", tone="text2")
        self.current = text("")
        self.clip_bar = progress_bar()
        self.progress_card = card(
            row(text("All clips", "strong"), None, self.all_label),
            self.all_bar,
            S,
            row(text("This clip", "strong"), (self.clip_name, 1), self.current),
            self.clip_bar,
        )
        self.saved = Tile("Saved in this run")
        self.kept = Tile("Compressed")
        self.larger = Tile("Not smaller", "original stays as it is")
        self.failed = Tile("Problems", "original stays as it is")
        self.result_filter = Segments([("All", "all"), ("Problems", "problems")])
        self.result_filter.changed.connect(lambda _v: self._show_results())
        self.results = Table(
            RESULT_COLUMNS, mode="check", opens=True, sortable=False, empty="Nothing here."
        )  # fmt: skip
        self.results.opened.connect(self._show_detail)
        self.results.checked_changed.connect(self._show_actions)
        below = column(
            row(self.result_filter, None, text("Newest first", "small")),
            (table_card(self.results), 1),
            gap=M,
        )
        below.addStretch(0)
        self.run_box = holder(
            column(
                self.progress_card,
                tiles(self.saved, self.kept, self.larger, self.failed),
                (below, 1),
                gap=XL,
            )
        )

    # --- What to compress ---

    def refresh(self) -> None:
        if self._report is None and not self._detecting:
            self._detecting = True
            self.lookup(detect, self._detected, on_failed=self._detect_failed)

    def _new_selection(self) -> None:
        self._asked = None
        if not self.busy:
            self.show_setup()

    def _ended(self, busy: bool) -> None:
        if not busy:
            self.session.set_running(Step.COMPRESS, None)

    def show_setup(self) -> None:
        """Back to the choices."""
        if self._view is View.DONE and not self._dry_run and self._asked is not None:
            self.session.selection = ()  # that work is done: start over with an empty choice
            self._asked = None
        self._view = View.SETUP
        self.title_label.setText(self.title)
        self.purpose_label.setText(PURPOSE)
        self._fill()
        self._show_view()

    def _picked(self) -> dict[Path, list[FileStatus]]:
        """The clips behind every row (known by the game's first folder): those chosen on the
        Review library page, or everything."""
        overview = self.session.overview
        if overview is None:
            return {}
        chosen = self.session.selection
        files = overview.pick(chosen) if chosen else list(overview.files)
        first = {folder: game.folder for game in overview.games for folder in game.folders}
        games: dict[Path, list[FileStatus]] = {}
        for status in files:
            games.setdefault(first[status.video.game_folder], []).append(status)
        return games

    def _fill(self) -> None:
        out = self.session.out_dir
        self.where.setText(str(out) if out is not None else "No output folder yet")
        games = self._picked()
        retry = self.retry_larger.isChecked()
        chosen = self.session.selection
        rows = []
        for folder, files in games.items():
            work = work_in(files, retry_larger=retry)
            if not work.clips and not chosen:
                continue
            cells = (
                Cell(
                    files[0].video.game,
                    tip="\n".join(dict.fromkeys(str(f.video.game_folder) for f in files)),
                ),
                Cell(f"{work.clips:,}", work.clips),
                Cell(size(work.size_bytes), work.size_bytes),
                Cell(size(work.saving), work.saving),
            )
            rows.append(Row(folder, cells))
        self._filling = True
        self.games.set_rows(rows)
        if self._asked != chosen and self.session.overview is not None:
            self._asked = chosen
            self.games.set_checked(games if chosen else ())  # nothing is chosen for the user
        self._filling = False
        self._selection_changed()
        self._show_notices()

    def _ticked(self) -> list[FileStatus]:
        games = self._picked()
        return [f for key in self.games.checked() if isinstance(key, Path) for f in games[key]]

    def selection(self) -> tuple[Path, ...]:
        """What a run is limited to: the folders of the ticked games, or only the clips chosen in
        them."""
        chosen = set(self.session.selection)
        return tuple(
            dict.fromkeys(
                f.video.game_folder if not chosen or f.video.game_folder in chosen else f.video.path
                for f in self._ticked()
            )
        )

    def _selection_changed(self) -> None:
        if self._filling:
            return
        files = self._ticked()
        retry = self.retry_larger.isChecked()
        for name, choice in self.quality.items():
            work = work_in(for_preset(files, get_preset(name)), retry_larger=retry)
            aside = choice.aside
            if aside is not None:
                set_text(aside, f"saves about {format_size(work.saving)}" if work.saving else "")
        self._show_bar()

    def _quality_chosen(self, name: str) -> None:
        self.ssim.setValue(get_preset(name).ssim_threshold)
        self.session.set_preset(name)

    def _toggle_more(self) -> None:
        self.more.setVisible(self.more.isHidden())
        self.more_link.setText("Fewer settings" if self.more.isVisible() else "More settings...")

    def _open_output(self) -> None:
        if self.session.out_dir is not None:
            dialogs.open_folder(self.session.out_dir)

    # --- Encoders ---

    def _detected(self, report: object) -> None:
        assert isinstance(report, HardwareReport)
        self._detecting = False
        self._report = report
        working = [e for e in Encoder if e in report.working]
        for encoder in working:
            self.encoder.addItem(_capital(ENCODERS[encoder]), encoder.value)
        if working:
            auto = resolve_encoder("auto", report)
            self.encoder.setItemText(0, f"Automatic ({ENCODERS[auto]})")
            names = listing([ENCODERS[e] for e in working])
            verb = "works" if len(working) == 1 else "work"
            self.encoder_note.setText(f"Tested on this PC: {names} {verb}.")
        else:
            self.encoder_note.setText("No encoder works on this PC. Is FFmpeg installed?")
        choose(self.encoder, self.session.choice("encoder", "auto"))

    def _detect_failed(self, exc: object) -> None:
        self._detecting = False
        self.encoder_note.setText("The encoders could not be tested.")
        self.show_error(exc)

    # --- Running ---

    def _request(self, *, dry_run: bool) -> Request | None:
        out = self.session.out_dir
        if out is None or not self.session.ready:
            dialogs.show_warning(self, "Choose folders", "Add your clip folders first, in step 1.")
            return None
        only = self.selection()
        if not only:
            dialogs.show_warning(self, "Nothing selected", "Tick at least one game.")
            return None
        return Request(
            out_dir=out,
            preset=self.session.preset_name,
            encoder=str(self.encoder.currentData()),
            audio=self.audio.currentData(),
            ssim=self.ssim.value(),
            retry_larger=self.retry_larger.isChecked(),
            only=only,
            dry_run=dry_run,
        )

    def run(self, *, dry_run: bool) -> None:
        request = self._request(dry_run=dry_run)
        if request is None or self.busy:
            return
        self.session.remember("encoder", request.encoder)
        self.session.remember("audio", request.audio)
        self._dry_run = dry_run
        self._results = []
        self._total = 0
        self._view = View.RUN
        games = plural(len(self.games.checked()), "game")
        self.title_label.setText(f"Checking {games}" if dry_run else f"Compressing {games}")
        self.purpose_label.setText(
            "Nothing is written during a preview."
            if dry_run
            else "You can keep using your PC. Cancel keeps every finished copy and removes the "
            "unfinished one."
        )
        clear_layout(self.notices)
        self.notice_box.hide()
        self.result_filter.choose("all")
        self.all_bar.setRange(0, 0)
        self.clip_bar.setValue(0)
        self.all_label.setText("Starting...")
        self.clip_name.setText("")
        self.current.setText("")
        self.saved.caption.setText("Would save (estimate)" if dry_run else "Saved in this run")
        self.kept.caption.setText("Would be compressed" if dry_run else "Compressed")
        self._show_results()
        self._show_view()
        if not dry_run:
            self.session.set_running(Step.COMPRESS, "Starting...")
        self.start(
            lambda token, report: run_compress(request, token, report),
            self._finished,
            on_progress=self._on_update,
            on_failed=self._failed,
        )

    def _cancel(self) -> None:
        self.cancel_task()
        self.cancel_button.setEnabled(False)
        self.current.setText("Cancelling...")

    def go_back(self) -> None:
        if self._view is View.DONE:
            self.show_setup()

    def _show_view(self) -> None:
        setup = self._view is View.SETUP
        self.setup_box.setVisible(setup)
        self.run_box.setVisible(not setup)
        self.progress_card.setVisible(self._view is View.RUN)
        self._show_bar()

    def _show_bar(self) -> None:
        view = self._view
        plan = view is View.DONE and self._dry_run
        blocked = self.session.layout.needs_update or not self.session.ready
        work = work_in(self._ticked(), retry_larger=self.retry_larger.isChecked())
        self.cancel_button.setVisible(view is View.RUN)
        self.cancel_button.setEnabled(self.busy)
        self.preview_button.setVisible(view is View.SETUP)
        self.start_button.setVisible(view is View.SETUP or plan)
        for widget in (self.preview_button, self.start_button):
            widget.setEnabled(bool(work.clips) and not blocked and not self.busy)
        self.more_button.setVisible(view is View.DONE)
        self.more_button.setText("Back" if plan else "Compress more")
        self._show_next()
        self._show_actions()
        self.next_button.setVisible(view is View.DONE and not plan)
        self.next_button.setEnabled(any(r.status is Status.COMPRESSED for r in self._results))
        if view is not View.SETUP:
            self.bar.say("Copies go to your output folder")
        elif not self.games.checked():
            self.bar.say("Nothing selected", "Tick the games you want to compress")
        else:
            games = plural(len(self.games.checked()), "game")
            self.bar.say(
                f"{plural(work.clips, 'clip')} from {games}, {format_size(work.size_bytes)}",
                "Each copy is checked against its original, and kept only if it passes and is "
                "smaller",
            )

    def _show_actions(self) -> None:
        """Undo and "don't compress again" for what is ticked; not while a run is going."""
        overview = self.session.overview
        targets, can_undo, words = Targets(), False, ""
        if self._view is View.SETUP:
            chosen = self.selection()
            if overview is not None:
                targets = targets_of(chosen, overview)
                done = (FileState.COMPRESSED, FileState.REPLACED)
                can_undo = any(f.state in done for f in overview.pick(chosen))
            words = f"{plural(len(self.games.checked()), 'game')} ticked"
        elif self._view is View.DONE:
            ticked = tuple(k for k in self.results.checked() if isinstance(k, Path))
            targets = Targets(files=ticked)
            made = (Status.COMPRESSED, Status.RESUMED)
            can_undo = any(r.video.path in ticked and r.status in made for r in self._results)
            words = f"{plural(len(ticked), 'clip')} ticked"
        self.ticked.show_for(targets, words, can_undo=can_undo)

    def _acted(self) -> None:
        if self._view is View.DONE:
            self.show_setup()  # the results no longer say how things are

    def _show_next(self) -> None:
        """The card once this step is finished, and the button to the step that is missing."""
        session, view = self.session, self._view
        steps, found = session.steps, None
        finished = view is View.SETUP or (view is View.DONE and not self._dry_run)
        if steps is not None and finished:
            found = following(steps.journey, Step.COMPRESS)
        self.next_card.show_card(found)
        missing = None
        if view is View.SETUP and not session.layout.needs_update:
            if not session.ready:
                missing = Step.ADD
            elif session.overview is None:
                missing = Step.REVIEW
            elif found is not None and not self.games.rows:  # nothing left, retries included
                missing = found.step
        self.missing_button.setVisible(missing is not None)
        if missing is not None:
            self._missing = missing
            self.missing_button.setText(f"Go to {NAMES[missing]}")
            self.start_button.setVisible(False)
            self.preview_button.setVisible(False)

    def _go_missing(self) -> None:
        self.step_wanted.emit(self._missing)

    def _show_notices(self) -> None:
        if self._view is not View.SETUP:
            return
        clear_layout(self.notices)
        session = self.session
        why = ""
        if session.layout.needs_update:
            why = "This output folder has to be updated first. Open Manage folders in step 1."
        elif not session.ready:
            why = "No clip folders yet. Add them in step 1."
        elif session.overview is None:
            why = "Nothing is scanned yet. Scan your clips in step 2."
        if why:
            self.notices.addWidget(notice("Not ready to compress", text(why, wrap=True)))
        self.notice_box.setVisible(bool(why))

    def _add_notice(self, title: str, lines: str) -> None:
        self.notices.addWidget(notice(title, text(lines, wrap=True)))
        self.notice_box.show()

    # --- Live updates ---

    def _on_update(self, update: object) -> None:
        match update:
            case ("encoder", Encoder() as encoder):
                self.current.setText(f"Using {ENCODERS[encoder]}")
            case ("purged", PurgeReport() as report):
                self._show_purge(report)
            case ("file", int(index), int(total), VideoFile() as video):
                self._total = total
                if not self._dry_run:
                    words = f"{index - 1:,} of {total:,} done"
                    self.session.set_running(Step.COMPRESS, words)
                self.all_bar.setRange(0, total)
                self.all_bar.setValue(index - 1)
                self.all_label.setText(f"{index - 1:,} of {total:,} done")
                self.clip_bar.setValue(0)
                self.clip_name.setText(video.relative.as_posix())
                self.current.setText("Checking")
            case ("encode", VideoFile(), float(duration)):
                self._duration = duration
                self.current.setText("Encoding")
            case ("progress", Progress() as progress):
                self._show_progress(progress)
            case ("verify", VideoFile()):
                self.clip_bar.setValue(100)
                self.current.setText("Checking the copy against its original")
            case ("result", FileResult() as result):
                self._results.append(result)
                self.all_bar.setValue(len(self._results))
                if not self._refill.isActive():
                    self._refill.start()
            case _:
                pass

    def _show_progress(self, progress: Progress) -> None:
        share = progress.fraction(self._duration)
        self.clip_bar.setValue(int(share * 100))
        words = f"Encoding {share:.0%}"
        if progress.speed:
            left = format_duration(progress.eta(self._duration))
            words += f", {progress.speed:.1f}x speed, {left} left"
        self.current.setText(words)

    def _show_purge(self, report: PurgeReport) -> None:
        done = [r for r in report.results if r.ok]
        kept = [r for r in report.results if not r.ok]
        lines = []
        if done:
            freed = format_size(sum(r.entry.original_bytes for r in done if r.entry))
            lines.append(f"{plural(len(done), 'original')} deleted, {freed} freed.")
        lines += [f"Kept {r.path}: {r.detail}" for r in kept[:5]]
        days = plural(report.retention_days or 0, "day")
        self._add_notice(f"Originals held longer than {days}", "\n".join(lines))

    def _show_results(self) -> None:
        results = self._results
        problems = [r for r in results if is_problem(r)]
        larger = sum(r.status in (Status.LARGER, Status.LARGER_KNOWN) for r in results)
        wanted = Status.PLANNED if self._dry_run else Status.COMPRESSED
        kept = sum(r.status is wanted for r in results)
        before = sum(r.status is Status.RESUMED for r in results)
        skipped = [r for r in results if r.status is Status.SKIPPED]
        excluded = sum(bool(r.video.excluded) for r in skipped)
        small = len(skipped) - excluded
        saved = sum(r.saved_bytes for r in results if r.status is wanted)
        self.saved.show_value(size(saved), "in your output folder")
        rest = [f"{before:,} done before"] if before else []
        rest += [f"{small:,} already small"] if small else []
        rest += [f"{excluded:,} excluded"] if excluded else []
        ready = "not compressed yet" if self._dry_run else "checked and kept"
        self.kept.show_value(f"{kept:,}", ", ".join(rest) or ready)
        self.larger.show_value(f"{larger:,}")
        self.failed.show_value(f"{len(problems):,}", tone="error" if problems else "text")
        self.result_filter.set_label("all", f"All {len(results):,}")
        self.result_filter.set_label("problems", f"Problems {len(problems):,}")
        shown = problems if self.result_filter.value == "problems" else results
        self.results.set_rows(_result_row(r) for r in reversed(shown))

    def _show_detail(self, path: object) -> None:
        result = next((r for r in self._results if r.video.path == path), None)
        if result is not None:
            words = RESULTS[result.status][0]
            detail = f"\n\n{result.detail}" if result.detail else ""
            dialogs.show_info(self, words, f"{result.video.path}{detail}")

    # --- The end of a run ---

    def _finished(self, outcome: object) -> None:
        assert isinstance(outcome, BatchResult)
        self._refill.stop()
        self._results = list(outcome.results)
        self._view = View.DONE
        self.title_label.setText(done_title(outcome))
        self.purpose_label.setText(done_text(outcome))
        self._show_results()
        if outcome.vault_warning:
            self._add_notice("The history was not recorded", f"{outcome.vault_warning}.")
        self._show_view()
        if not outcome.dry_run:
            self.session.library_changed.emit()

    def _failed(self, exc: object) -> None:
        self._refill.stop()
        self._asked = self.session.selection  # the choice stays as it was
        self._view = View.SETUP
        self.title_label.setText(self.title)
        self.purpose_label.setText(PURPOSE)
        self._show_notices()
        self._show_view()
        self.session.read_again()  # it may have recorded names before it failed
        self.show_error(exc)


# --- Text (pure) ------------------------------------------------------------------------------


def _capital(words: str) -> str:
    return words[:1].upper() + words[1:]


def _result_row(result: FileResult) -> Row:
    words, tone = outcome(result)
    worth = result.status in (Status.COMPRESSED, Status.PLANNED)
    saved = result.saved_bytes if worth else 0
    share = saved / result.video.size_bytes if result.video.size_bytes else 0
    about = "~" if saved and result.status is Status.PLANNED else ""
    return Row(
        result.video.path,
        (
            Cell(result.video.relative.as_posix(), tip=str(result.video.path)),
            Cell(words, tone=tone, tip=result.detail),
            Cell(about + size(saved), saved),
            Cell(f"{about}{share:.0%}", share),
            Cell(format_duration(result.elapsed) if result.elapsed else "0:00", result.elapsed),
        ),
    )


def done_title(result: BatchResult) -> str:
    if result.dry_run:
        return f"{plural(result.count(Status.PLANNED), 'clip')} would be compressed"
    done = plural(result.count(Status.COMPRESSED), "clip")
    return f"Cancelled after {done}" if result.interrupted else f"Done: {done} compressed"


def done_text(result: BatchResult) -> str:
    """What came of the run, in one or two sentences."""
    if result.dry_run:
        return (
            f"That would save about {format_size(result.saved_bytes)} of "
            f"{format_size(result.processed_bytes)}. Nothing was written."
        )
    end = "Your originals are untouched."
    if result.interrupted:
        return f"Finished copies are kept, the unfinished one was removed. {end}"
    if result.failures or result.conflicts:
        return f"Some clips need a look: see Problems below. {end}"
    return f"The copies are in your output folder. {end}"
