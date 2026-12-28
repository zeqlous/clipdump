"""Quarantine page: replace originals with their compressed copies, see the originals that are
held, get them back, and choose when they are deleted.

This is the only page that moves or deletes originals, so it adds no rules of its own: every
move goes through `core.quarantine`. Replacing, and the purge right after setting a retention
period, ask through the core's confirmation callback, which here shows the typed-word dialog
(`confirm.py`) on every run (invariant 7).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from PySide6.QtWidgets import QAbstractSpinBox, QSpinBox, QWidget

from clipdump.core.cancel import CancelToken
from clipdump.core.lock import output_lock
from clipdump.core.quarantine import (
    Candidate,
    Confirm,
    ConfirmRequest,
    Entry,
    MoveResult,
    PurgeRefused,
    PurgeReport,
    ReplacePlan,
    State,
    confirm_and_replace,
    confirm_and_set_retention,
    deletion_time,
    load_entries,
    load_retention,
    plan_replace,
    purge,
    restore,
    retention_preview,
)
from clipdump.core.sources import Layout
from clipdump.core.units import format_size
from clipdump.core.vault import Vault, default_vault_path
from clipdump.gui import confirm, dialogs
from clipdump.gui.clip_actions import ClipActions, Targets, log_moves
from clipdump.gui.controls import (
    Segments,
    Tile,
    button,
    card,
    checkbox,
    column,
    holder,
    notice,
    progress_bar,
    row,
    set_text,
    text,
    tiles,
)
from clipdump.gui.pages.base import ActionBar, Page
from clipdump.gui.session import Session
from clipdump.gui.steps import NAMES, Step
from clipdump.gui.table import ROW_IN_DIALOG, Cell, Column, Row, Table, table_card
from clipdump.gui.tasks import ConfirmBridge, Report, Task
from clipdump.gui.theme import XS, L, M
from clipdump.gui.words import listing, plural

PURPOSE = (
    "Optional: swap originals for their compressed copies. You can get them back until they are "
    "deleted."
)
READY_COLUMNS = [
    Column("Game", stretch=True),
    Column("Originals", "number"),
    Column("Their size", "number"),
    Column("Compressed size", "number", drop=1),
    Column("Space you get back", "number"),
]
CLIP_COLUMNS = [Column("Original", stretch=True), *READY_COLUMNS[2:]]
HELD_COLUMNS = [
    Column("Original", stretch=True),
    Column("Game"),
    Column("Size", "number"),
    Column("Replaced on", drop=1),
    Column("Deleted after"),
]


@dataclass(frozen=True, slots=True)
class QuarantineState:
    """What the page shows, read in the background."""

    entries: tuple[Entry, ...]
    retention_days: int | None
    due: PurgeReport  # a dry run: what the next purge would delete now


# --- Background work (no Qt) -------------------------------------------------------------------


def read_state(out_dir: Path, _token: CancelToken, _report: Report) -> QuarantineState:
    return QuarantineState(
        entries=tuple(load_entries(out_dir)),
        retention_days=load_retention(out_dir),
        due=purge(out_dir, dry_run=True),
    )


def find_candidates(out_dir: Path, token: CancelToken, report: Report) -> ReplacePlan | None:
    """What could be replaced now. None: there is no record of finished copies."""
    vault_path = default_vault_path(out_dir)
    if not vault_path.is_file():
        return None
    with Vault.open(vault_path) as vault:
        records = vault.compressed_outputs()
    return plan_replace(
        out_dir, records, on_record=lambda done, total: report((done, total)), cancel=token
    )


@dataclass(frozen=True, slots=True)
class ReplaceOutcome:
    purged: PurgeReport
    results: tuple[MoveResult, ...]
    log_warning: str | None


def run_replace(
    out_dir: Path, plan: ReplacePlan, ask: Confirm, _token: CancelToken, report: Report
) -> ReplaceOutcome:
    """Like `clipdump replace`: the retention purge first (invariant 8), then the confirmed
    replace. `ask` is the confirmation callback; the core refuses without the typed word."""
    with output_lock(out_dir, "replace"):
        purged = purge(out_dir)
        log_moves(out_dir, "purge", [r for r in purged.results if r.ok])
        results = confirm_and_replace(plan, confirm=ask, on_result=lambda r: report(("moved", r)))
        warning = log_moves(out_dir, "replace", results)
    return ReplaceOutcome(purged, tuple(results), warning)


def run_restore(
    out_dir: Path, targets: list[Path] | None, _token: CancelToken, _report: Report
) -> list[MoveResult]:
    with output_lock(out_dir, "restore"):
        results = restore(out_dir, targets)
        log_moves(out_dir, "restore", [r for r in results if r.entry is not None])
    return results


def run_purge(out_dir: Path, _t: CancelToken, _r: Report) -> PurgeReport:
    """The ordinary purge of everything due (`clipdump purge`)."""
    with output_lock(out_dir, "purge"):
        result = purge(out_dir)
        log_moves(out_dir, "purge", [r for r in result.results if r.ok])
    return result


def run_set_retention(
    out_dir: Path, days: int | None, ask: Confirm, _t: CancelToken, _r: Report
) -> PurgeReport:
    """Like `clipdump quarantine --retention-days`: if the new period makes originals due at
    once, it is saved (and they are purged) only once the user typed `purge`. Cancelled:
    PurgeRefused, and the previous period stays. Nothing due: saved without asking."""
    with output_lock(out_dir, "quarantine settings"):
        preview = retention_preview(out_dir, days)
        result = confirm_and_set_retention(out_dir, days, preview, confirm=ask)
        log_moves(out_dir, "purge", [r for r in result.results if r.ok])
    return result


# --- The page ----------------------------------------------------------------------------------


class QuarantinePage(Page):
    title = NAMES[Step.FREE]
    step = Step.FREE

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.state: QuarantineState | None = None
        self.plan: ReplacePlan | None = None
        self.game: str | None = None  # the game whose clips are listed; None: the list of games
        self.bridge = ConfirmBridge(self._ask)
        self._stale = True  # the plan has to be worked out again
        self._looking: Task | None = None
        self._moved_count = 0

        self.view = Segments([("Ready to replace", "ready"), ("Held originals", "held")])
        self.view.changed.connect(lambda _v: self._show_view())
        self.back = button(
            "\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK} All games", self.go_back, kind="link"
        )
        self.back.hide()
        self.check_button = button("Check again", self._check_again)

        # What has to be done first, what went wrong, what was done.
        self.problem_text = text("", wrap=True)
        self.problem_button = button("", self._go_missing)
        self.problem_button.hide()
        self._missing = Step.ADD  # where `problem_button` leads
        self.problem = notice("Look at this first", self.problem_text,
                              holder(row(self.problem_button, None)))  # fmt: skip
        self.apart = text("", "small", "warn", wrap=True)
        self.apart.hide()
        self.waiting_button = button("", self._go_missing)
        self.waiting_text = text("", wrap=True)
        self.waiting = notice("Nothing to free up yet", self.waiting_text,
                              holder(row(self.waiting_button, None)))  # fmt: skip
        self.waiting.hide()
        self.problem.hide()
        self.status = text("", wrap=True)
        self.progress = progress_bar()
        self.status_card = card(self.status, self.progress, margin=(L, M, L, M))
        self.status_card.hide()

        self.ready_box = self._build_ready()
        self.held_box = self._build_held()

        self.replace_button = button("Replace...", self.replace, kind="primary")
        self.restore_all_button = button("Restore all", self.restore_all)
        self.restore_button = button("Restore", self.restore_selected, kind="primary")
        self.bar = ActionBar(self.restore_all_button, self.restore_button, self.replace_button)
        self.ticked = ClipActions(self, Step.FREE)
        self.compose(
            self.title,
            PURPOSE,
            row(self.view, None),
            self.problem,
            self.status_card,
            self.apart,
            self.waiting,
            (self.ready_box, 1),
            (self.held_box, 1),
            self.ticked,
            right=(self.check_button,),
            crumb=holder(row(self.back, None)),
            bar=self.bar,
            gap=L,
        )
        self.busy_changed.connect(lambda _busy: self._show_actions())
        self.busy_changed.connect(self._ended)
        session.library_changed.connect(self._outdated)
        session.folders_changed.connect(self._outdated)
        session.steps_changed.connect(self._show_steps)
        self._show_view()

    def _ended(self, busy: bool) -> None:
        if not busy:
            self.session.set_running(Step.FREE, None)

    def _build_ready(self) -> QWidget:
        steps = [
            (
                "1. Originals are set aside",
                text(
                    "Each one moves to a quarantine folder inside its own game folder.",
                    "small",
                    wrap=True,
                ),
            ),
            (
                "2. Copies take their place",
                text(
                    "Same name, same date. You can restore an original until it is deleted.",
                    "small",
                    wrap=True,
                ),
            ),
            ("3. Space is freed later", text("", "small", wrap=True)),
        ]
        self.step_three = steps[2][1]
        self.steps = holder(
            row(
                *(
                    (card(text(title, "strong"), words, None, gap=XS, margin=(L, M, L, M)), 1)
                    for title, words in steps
                ),
                gap=L,
            )
        )
        self.games = Table(
            READY_COLUMNS, mode="check", opens=True, sort=(2, True),
            empty="No compressed copies to swap right now.",
        )  # fmt: skip
        self.games.opened.connect(self._open_game)
        self.games.checked_changed.connect(self._show_actions)
        self.games_card = table_card(self.games)
        self.clips = Table(CLIP_COLUMNS, mode="one", sort=(1, True))
        self.clips.current_changed.connect(self._show_actions)
        self.clips_card = table_card(self.clips)
        self.skipped_text = text("", "small")
        self.skipped_link = button("See which", self.show_skipped, kind="link")
        self.skipped_row = holder(row(self.skipped_text, self.skipped_link, None))
        layout = column(
            self.steps, XS, (self.games_card, 1), (self.clips_card, 1), self.skipped_row, gap=M
        )
        layout.addStretch(0)
        return holder(layout)

    def _build_held(self) -> QWidget:
        self.held_tile = Tile("Held now")
        self.restored_tile = Tile("Restored so far", "back in their place")
        self.deleted_tile = Tile("Deleted so far")
        self.retention_on = checkbox("Delete held originals after")
        self.retention_days = QSpinBox()
        self.retention_days.setRange(1, 3650)
        self.retention_days.setValue(30)
        self.retention_days.setSuffix(" days")
        self.retention_days.setFixedWidth(112)
        self.retention_days.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.retention_on.toggled.connect(lambda _on: self._show_actions())
        self.retention_days.valueChanged.connect(self._days_changed)
        self.apply_button = button("Save", self.apply_retention)
        self.due_label = text("", "small")
        self.purge_button = button("Delete now...", self.purge_now)
        setting = card(
            row(
                self.retention_on,
                self.retention_days,
                self.apply_button,
                None,
                self.due_label,
                self.purge_button,
            ),
            text(
                "They are deleted the next time you compress or replace after that day, and only "
                "if the compressed copy is still good. Turn this off to keep them until you "
                "restore them.",
                "small",
                wrap=True,
            ),
        )
        self.held = Table(
            HELD_COLUMNS, mode="check", sort=(3, True), empty="No originals are held."
        )
        self.held.checked_changed.connect(self._show_actions)
        layout = column(
            tiles(self.held_tile, self.restored_tile, self.deleted_tile),
            setting,
            (table_card(self.held), 1),
            gap=L,
        )
        layout.addStretch(0)
        return holder(layout)

    # --- Reading ---

    def refresh(self) -> None:
        """Read the manifests again (cheap), and the plan if files changed since."""
        out = self.session.out_dir
        if out is None or not self.session.ready:
            self._nothing_to_show("Add your clip folders first, in step 1.")
            self._offer(Step.ADD)
            return
        if self.session.layout_error is not None:
            self._nothing_to_show(str(self.session.layout_error))
            return
        if self.busy:
            return
        self.start(
            lambda t, r: read_state(out, t, r), self._show_state, on_failed=self._read_failed
        )

    def _check_again(self) -> None:
        self._stale = True
        self.refresh()

    def _outdated(self) -> None:
        """Files moved, or the folders changed."""
        self._stale = True
        self._forget_plan()
        self._show_actions()
        if self.isVisible() and not self.busy:
            self.refresh()

    def _forget_plan(self) -> None:
        if self._looking is not None:
            self._looking.cancel()
            self._looking = None
        self.plan = None

    def _nothing_to_show(self, why: str) -> None:
        self.state = None
        self._forget_plan()
        self.games.set_rows([])
        self._say_problem(why)
        self._show_ready()
        self._show_held()
        self._show_view()

    def _offer(self, step: Step) -> None:
        """One button to the step that is missing."""
        self._missing = step
        self.problem_button.setText(f"Go to {NAMES[step]}")
        self.problem_button.show()

    def _go_missing(self) -> None:
        self.step_wanted.emit(self._missing)

    def _show_steps(self) -> None:
        """What the steps know: nothing to do yet (and which step is missing), or copies whose
        originals are on another drive."""
        steps = self.session.steps
        free = steps.journey.free if steps is not None else None
        nothing = (
            free is not None
            and self.session.ready
            and not (free.ready or free.replaced or free.apart_bytes)
        )
        self.waiting.setVisible(nothing)
        if nothing:
            scanned = self.session.overview is not None
            self._missing = Step.COMPRESS if scanned else Step.REVIEW
            self.waiting_text.setText(
                "No clip has a checked copy yet." if scanned else "Nothing is scanned yet."
            )
            self.waiting_button.setText(f"Go to {NAMES[self._missing]}")
        self.apart.setVisible(free is not None and free.apart_bytes > 0)
        if free is not None and free.apart_bytes > 0:
            drives = listing(sorted({p.drive or p.anchor for p in free.apart}))
            self.apart.setText(
                f"{format_size(free.apart_bytes)} on {drives} cannot be freed yet: those clips "
                "are on another drive than your library."
            )

    def _say_problem(self, why: str) -> None:
        self.problem_button.hide()
        self.problem_text.setText(why)
        self.problem.setVisible(bool(why))

    def _read_failed(self, exc: object) -> None:
        self._nothing_to_show("The quarantine could not be read.")
        self.show_error(exc)

    def _show_state(self, state: object) -> None:
        assert isinstance(state, QuarantineState)
        self.state = state
        days = state.retention_days
        self.retention_on.setChecked(days is not None)
        if days is not None:
            self.retention_days.setValue(days)
        pending = sum(e.state == State.PENDING for e in state.entries)
        if self.session.layout.needs_update:
            self._say_problem(
                "This output folder has to be updated before anything can be replaced: open "
                "Manage folders in step 1. You can still restore originals."
            )
            self.games.set_rows([])
        elif pending:
            self._say_problem(
                f"Replacing {plural(pending, 'original')} was interrupted. \u201cRestore all"
                "\u201d under Held originals puts everything back."
            )
        else:
            self._say_problem("")
        self._show_held()
        self._show_ready()
        self._show_view()
        if self._stale and not self.session.layout.needs_update:
            self.look_for_candidates()

    # --- Ready to replace ---

    def look_for_candidates(self) -> None:
        """Work out what can be replaced. Runs beside the page's other work: checking hundreds
        of copies takes a while, and restoring need not wait for it."""
        out = self.session.out_dir
        if out is None:
            return
        self._forget_plan()
        self._stale = False
        task: Task | None = None

        def found(plan: object) -> None:
            if self._looking is task:  # else: started again meanwhile
                self._looking = None
                self._show_plan(plan)

        def failed(exc: BaseException) -> None:
            if self._looking is task:
                self._looking = None
                self._show_ready()
                self.show_error(exc)

        task = self.lookup(lambda t, r: find_candidates(out, t, r), found, on_failed=failed)
        task.progress.connect(self._looked_at)
        self._looking = task
        self._show_ready()

    def _looked_at(self, update: object) -> None:
        if self._looking is not None:
            done, total = update  # type: ignore[misc]
            self.skipped_text.setText(f"Checking copy {done + 1:,} of {total:,}...")

    def _show_plan(self, plan: object) -> None:
        first = not self.games.all_rows
        before = {item.key for item in self.games.all_rows}
        left_out = before - set(self.games.checked())
        self.plan = plan if isinstance(plan, ReplacePlan) else None
        self._show_ready()
        games = {c.game for c in self.plan.candidates} if self.plan is not None else set()
        # Everything is ticked at first; what the user unticked stays that way.
        self.games.set_checked(games if first else games - left_out)
        self._show_view()

    def _show_ready(self) -> None:
        plan, looking = self.plan, self._looking is not None
        candidates = plan.candidates if plan is not None else ()
        if not looking and not self._stale:  # while checking, the old list stays
            by_game: dict[str, list[Candidate]] = {}
            for c in candidates:
                by_game.setdefault(c.game, []).append(c)
            self.games.set_rows(_game_row(game, found) for game, found in by_game.items())
            if self.game not in by_game:
                self.game = None
            self.clips.set_rows(_clip_row(c) for c in by_game.get(self.game or "", []))
        label = "Ready to replace" + (f" {len(candidates):,}" if plan is not None else "")
        self.view.set_label("ready", label)
        skipped = plan.skipped if plan is not None else ()
        if looking:
            self.skipped_text.setText("Checking the compressed copies...")
        elif skipped:
            verb = "is" if len(skipped) == 1 else "are"
            self.skipped_text.setText(
                f"{plural(len(skipped), 'compressed clip')} {verb} not offered, for example "
                "because the original changed or is gone."
            )
        elif plan is None and self.state is not None and not self.session.layout.needs_update:
            self.skipped_text.setText("No finished copies are recorded for this output folder yet.")
        else:
            self.skipped_text.setText("")
        self.skipped_row.setVisible(bool(self.skipped_text.text()))
        self.skipped_link.setVisible(bool(skipped) and not looking)
        days = self.state.retention_days if self.state is not None else None
        self.step_three.setText(
            f"Set-aside originals are deleted after {plural(days, 'day')}, as you chose. You can "
            "turn that off."
            if days is not None
            else "Originals are kept until you choose when to delete them, under Held originals."
        )
        self._show_actions()

    def _open_game(self, game: object) -> None:
        self.game = str(game)
        self._show_ready()
        self._show_view()

    def go_back(self) -> None:
        if self.game is not None:
            self.game = None
            self._show_view()

    def show_skipped(self) -> None:
        if self.plan is None:
            return
        table = Table(
            [Column("Original"), Column("Why", stretch=True)],
            row_height=ROW_IN_DIALOG,
            sort=(0, False),
        )
        table.set_rows(
            Row(n, (Cell(s.path.name, tip=str(s.path)), Cell(_reason(s.reason), tip=s.reason)))
            for n, s in enumerate(self.plan.skipped)
        )
        close = button("Close", kind="primary")
        shown = dialogs.Dialog(
            "Compressed clips that are not offered",
            text("Their originals stay where they are.", tone="text2"),
            table_card(table),
            buttons=(close,),
            width=760,
            parent=self,
        )
        close.clicked.connect(shown.accept)
        dialogs.run(shown)

    def _ask(self, request: ConfirmRequest) -> str | None:
        """The confirmation callback the core calls (on the UI thread, via the bridge)."""
        days = self.state.retention_days if self.state is not None else None
        setting = "never, until you choose so" if days is None else plural(days, "day")
        typed = confirm.ask_typed_confirmation(self, request, setting)
        if typed is not None and request.action == "replace":
            # Before the first file is moved: closing the app has to ask from here on. If the core
            # refuses the word after all, the run ends and this goes away with it.
            self.session.set_running(Step.FREE, "Replacing...")
        return typed

    def chosen(self) -> ReplacePlan | None:
        """What the Replace button is about: the open game, else the ticked games."""
        if self.plan is None:
            return None
        games = [self.game] if self.game is not None else self.games.checked()
        return self.plan.limited_to(str(game) for game in games)

    def replace(self) -> None:
        out, plan = self.session.out_dir, self.chosen()
        if out is None or plan is None or not plan.candidates:
            return
        self._moved_count = 0
        self._say("Waiting for your confirmation...", total=len(plan.candidates))
        self.start(
            lambda t, r: run_replace(out, plan, self.bridge.ask, t, r),
            self._replaced,
            on_progress=self._moved,
            on_failed=self._action_failed,
        )

    def _moved(self, update: object) -> None:
        match update:
            case ("moved", MoveResult() as result):
                self._moved_count += 1
                self.progress.setValue(self._moved_count)
                set_text(self.status, f"{self._moved_count:,} done: {result.path.name}")
                words = f"{self._moved_count:,} of {self.progress.maximum():,} replaced"
                self.session.set_running(Step.FREE, words)
            case _:
                pass

    def _replaced(self, outcome: object) -> None:
        assert isinstance(outcome, ReplaceOutcome)
        done = [r for r in outcome.results if r.ok]
        problems = [r for r in outcome.results if not r.ok]
        words = (
            f"{len(done):,} of {plural(len(outcome.results), 'original')} replaced. You can get "
            "any of them back under Held originals."
        )
        if outcome.purged.removed:
            held = plural(len(outcome.purged.removed), "older original")
            words += f" {held} reached the day you chose and {_was(outcome.purged)} deleted."
        if outcome.log_warning:
            words += f" The run could not be recorded ({outcome.log_warning})."
        self._say(words)
        self._list_problems("Some originals were not replaced", problems)
        self._after_change()

    # --- Held originals ---

    def _show_held(self) -> None:
        state = self.state
        entries = state.entries if state is not None else ()
        days = state.retention_days if state is not None else None
        out, layout = self.session.out_dir or Path(), self.session.layout
        held = [e for e in entries if e.state == State.REPLACED]
        self.held.set_rows(_held_row(e, layout, deletion_time(e, out, days)) for e in held)
        self.view.set_label("held", "Held originals" + (f" {len(held):,}" if state else ""))
        games = len({_game_of(e, layout) for e in held})
        size = format_size(sum(e.original_bytes for e in held))
        self.held_tile.show_value(
            f"{len(held):,}", f"{size} in {plural(games, 'game')}" if held else "nothing held"
        )
        restored = sum(e.state == State.RESTORED for e in entries)
        self.restored_tile.show_value(f"{restored:,}")
        gone = [e for e in entries if e.state == State.PURGED]
        freed = format_size(sum(e.original_bytes for e in gone))
        self.deleted_tile.show_value(
            f"{len(gone):,}", f"{freed} of disk space freed" if gone else "nothing so far"
        )
        self.due_label.setText(_next_deletion(held, state.due if state else None, out, days))
        self._show_actions()

    def restore_selected(self) -> None:
        ids = set(self.held.checked())
        entries = self.state.entries if self.state is not None else ()
        chosen = [Path(e.original) for e in entries if e.id in ids]
        if not chosen:
            dialogs.show_warning(self, "Nothing selected", "Tick the originals to restore.")
            return
        self._restore(chosen)

    def restore_all(self) -> None:
        self._restore(None)

    def _restore(self, targets: list[Path] | None) -> None:
        out = self.session.out_dir
        if out is None:
            return
        self._say("Restoring...", total=0)
        self.session.set_running(Step.FREE, "Restoring...")
        self.start(
            lambda t, r: run_restore(out, targets, t, r),
            self._restored,
            on_failed=self._action_failed,
        )

    def _restored(self, results: object) -> None:
        assert isinstance(results, list)
        done = sum(1 for r in results if r.ok)
        self._say(
            f"{done:,} of {plural(len(results), 'original')} restored. Their compressed copies are "
            "back in the output folder."
            if results
            else "There was nothing to restore."
        )
        self._list_problems("Some originals were not restored", [r for r in results if not r.ok])
        self._after_change()

    # --- Deleting held originals ---

    def _days_changed(self, days: int) -> None:
        self.retention_days.setSuffix(" day" if days == 1 else " days")
        self._show_actions()

    def _wanted_days(self) -> int | None:
        return self.retention_days.value() if self.retention_on.isChecked() else None

    def apply_retention(self) -> None:
        out = self.session.out_dir
        if self.state is None or out is None:
            return
        days = self._wanted_days()
        # A new period can make originals due at once: deleting those needs its own
        # confirmation (the typed word `purge`), never the silent automatic purge. The period
        # itself is only saved once the user confirmed. In the background, because finding out
        # what is due probes each of those files and its replacement.
        self._say("Checking what this would delete right away...", total=0)
        self.session.set_running(Step.FREE, "Checking...")
        self.start(
            lambda t, r: run_set_retention(out, days, self.bridge.ask, t, r),
            lambda report: self._retention_set(days, report),
            on_failed=self._purge_refused,
        )

    def _retention_set(self, days: int | None, report: object) -> None:
        assert isinstance(report, PurgeReport)
        if report.results:
            self._purged(report)
            return
        self._say(
            "Saved. Held originals are kept until you restore them."
            if days is None
            else f"Saved. Held originals are deleted after {plural(days, 'day')}."
        )
        self._after_change()

    def _purge_refused(self, exc: object) -> None:
        if isinstance(exc, PurgeRefused):
            self._say(f"The setting was not changed: {exc}.")
            self._after_change()  # re-reads the saved (previous) period into the controls
            return
        self._action_failed(exc)

    def purge_now(self) -> None:
        out = self.session.out_dir
        if out is None or self.state is None or not self.state.due.removed:
            return
        due = self.state.due
        question = (
            f"Delete {plural(len(due.removed), 'original')} that {_was(due)} held for longer than "
            f"{plural(due.retention_days or 0, 'day')}? They cannot be restored afterwards. Their "
            "compressed copies stay."
        )
        if not dialogs.ask_yes_no(self, "Delete now", question):
            return
        self._say("Deleting...", total=0)
        self.session.set_running(Step.FREE, "Deleting...")
        self.start(lambda t, r: run_purge(out, t, r), self._purged, on_failed=self._action_failed)

    def _purged(self, report: object) -> None:
        assert isinstance(report, PurgeReport)
        kept = [r for r in report.results if not r.ok]
        freed = sum(r.entry.original_bytes for r in report.removed if r.entry is not None)
        words = f"{plural(len(report.removed), 'original')} deleted, {format_size(freed)} freed."
        if kept:
            words += f" {plural(len(kept), 'original')} kept, to be safe."
        self._say(words)
        self._list_problems("Some originals were kept", kept)
        self._after_change()

    # --- Shared ---

    def _say(self, words: str, *, total: int | None = None) -> None:
        """Show what is going on or was done. `total`: work is running (0: no known end)."""
        set_text(self.status, words)
        self.status_card.show()
        self.progress.setVisible(total is not None)
        if total is not None:
            self.progress.setRange(0, total)
            self.progress.setValue(0)

    def _list_problems(self, title: str, problems: Sequence[MoveResult]) -> None:
        if problems:
            lines = [f"{r.path}: {r.detail}" for r in problems[:20]]
            if len(problems) > 20:
                lines.append(f"... and {len(problems) - 20:,} more")
            dialogs.show_warning(self, title, "\n".join(lines))

    def _action_failed(self, exc: object) -> None:
        self._say("Nothing more was changed.")
        self.show_error(exc)
        self._after_change()

    def _after_change(self) -> None:
        """Files moved, or may have. The page is still busy (this runs in its task's own result
        slot), so it reads again once that task has ended."""
        self.session.library_changed.emit()
        self.when_idle(self.refresh)

    def _show_view(self) -> None:
        ready = self.view.value == "ready"
        inside = ready and self.game is not None
        self.back.setVisible(inside)
        self.title_label.setText(self.game if inside and self.game else self.title)
        self.purpose_label.setText(
            "Originals that can be swapped for their compressed copies." if inside else PURPOSE
        )
        self.ready_box.setVisible(ready)
        self.held_box.setVisible(not ready)
        self.steps.setVisible(not inside)
        self.games_card.setVisible(not inside)
        self.clips_card.setVisible(inside)
        for widget in (self.restore_all_button, self.restore_button):
            widget.setVisible(not ready)
        self.replace_button.setVisible(ready)
        self._show_actions()

    def _show_clip_actions(self) -> None:
        """Undo and "don't compress again": for the ticked games or originals, or in an open
        game for the clip that is picked (else for the whole game)."""
        if self.view.value == "held":
            ids = set(self.held.checked())
            entries = self.state.entries if self.state is not None else ()
            files = tuple(Path(e.original) for e in entries if e.id in ids)
            targets = Targets(files=files)
            words = f"{plural(len(files), 'original')} ticked"
        elif self.game is not None:
            picked = self.clips.current_key()
            if isinstance(picked, Path):
                targets, words = Targets(files=(picked,)), picked.name
            else:
                targets, words = Targets(games=(self.game,)), "The whole game"
        else:
            games = tuple(str(game) for game in self.games.checked())
            targets = Targets(games=games)
            words = f"{plural(len(games), 'game')} ticked"
        self.ticked.show_for(targets, words, can_undo=bool(targets))

    def _show_actions(self) -> None:
        """What can be pressed now, and what it would do."""
        self._show_clip_actions()
        state, free = self.state, not self.busy and self.state is not None
        plan = self.chosen()
        files = len(plan.candidates) if plan is not None else 0
        self.check_button.setEnabled(free and self._looking is None)
        self.replace_button.setEnabled(free and files > 0 and self._looking is None)
        self.replace_button.setText(
            f"Replace {plural(files, 'original')}..." if files else "Replace..."
        )
        entries = state.entries if state is not None else ()
        chosen = len(self.held.checked())
        back = any(e.state in (State.REPLACED, State.PENDING) for e in entries)
        self.restore_all_button.setEnabled(free and back)
        self.restore_button.setEnabled(free and chosen > 0)
        self.restore_button.setText(
            f"Restore {plural(chosen, 'original')}" if chosen else "Restore"
        )
        self.retention_on.setEnabled(free)
        self.retention_days.setEnabled(free and self.retention_on.isChecked())
        changed = state is not None and self._wanted_days() != state.retention_days
        self.apply_button.setEnabled(free and changed and not self.session.layout.needs_update)
        due = state is not None and bool(state.due.removed)
        self.purge_button.setVisible(due)
        self.purge_button.setEnabled(free and due)
        if self.view.value == "held":
            if chosen:
                self.bar.say(f"{plural(chosen, 'original')} selected")
            else:
                self.bar.say("Nothing selected", "Tick the originals you want back")
        elif files and plan is not None:
            games = len({c.game for c in plan.candidates})
            self.bar.say(
                f"{plural(files, 'original')} in {plural(games, 'game')}, "
                f"{format_size(plan.source_bytes)}",
                "You will be asked to confirm before anything moves",
            )
        else:
            self.bar.say("Nothing selected", "Tick the games whose originals you want to replace")


# --- Rows and words (pure) ---------------------------------------------------------------------


def _bytes(count: int) -> Cell:
    return Cell(format_size(count), count)


def _game_row(game: str, found: Sequence[Candidate]) -> Row:
    before, after = sum(c.source_bytes for c in found), sum(c.output_bytes for c in found)
    return Row(
        game,
        (
            Cell(game, tip="\n".join(dict.fromkeys(str(c.home) for c in found))),
            Cell(f"{len(found):,}", len(found)),
            _bytes(before),
            _bytes(after),
            _bytes(before - after),
        ),
    )


def _clip_row(c: Candidate) -> Row:
    name = c.source.relative_to(c.home).as_posix()
    return Row(
        c.source,
        (
            Cell(name, tip=f"{c.source}\nCompressed copy: {c.output}"),
            _bytes(c.source_bytes),
            _bytes(c.output_bytes),
            _bytes(c.source_bytes - c.output_bytes),
        ),
    )


def _day(when: datetime) -> date:
    return when.astimezone().date()


def _game_of(entry: Entry, layout: Layout) -> str:
    folder = Path(entry.original).parent
    game = layout.game_folder(folder)
    return folder.name if game is None else layout.name_of(game).name


def _held_row(entry: Entry, layout: Layout, deleted: datetime | None) -> Row:
    original = Path(entry.original)
    folder = layout.game_folder(original.parent)
    name = original.relative_to(folder).as_posix() if folder is not None else original.name
    return Row(
        entry.id,
        (
            Cell(name, tip=f"{entry.original}\nHeld at {entry.quarantined}"),
            Cell(_game_of(entry, layout)),
            _bytes(entry.original_bytes),
            Cell(_day(entry.replaced_time).isoformat(), entry.replaced_at),
            Cell(_day(deleted).isoformat() if deleted is not None else "never"),
        ),
    )


def _was(report: PurgeReport) -> str:
    return "was" if len(report.removed) == 1 else "were"


def _next_deletion(
    held: Sequence[Entry], due: PurgeReport | None, out: Path, days: int | None
) -> str:
    if days is None:
        return "Nothing is ever deleted"
    if due is not None and due.removed:
        return f"{plural(len(due.removed), 'original')} can be deleted now"
    times = [when for e in held if (when := deletion_time(e, out, days)) is not None]
    if not times:
        return "Nothing to delete"
    first = min(_day(when) for when in times)
    count = sum(_day(when) == first for when in times)
    return f"Next: {plural(count, 'original')} on {first.isoformat()}"


def _reason(reason: str) -> str:
    words = reason.replace("output", "copy")
    return words[:1].upper() + words[1:]
