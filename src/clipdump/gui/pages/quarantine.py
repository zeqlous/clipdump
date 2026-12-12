"""Quarantine page: replace originals with their verified outputs, see the originals held in
quarantine, set the retention period, preview and run purges, and restore.

This is the only page that moves or deletes originals, so it adds no rules of its own: every
move goes through `core.quarantine`. Replacing, and the purge right after setting a retention
period, ask through the core's confirmation callback, which here shows the typed-word dialog
(`confirm.py`) on every run (invariant 7).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from clipdump.core.cancel import CancelToken
from clipdump.core.library import read_marker
from clipdump.core.lock import output_lock
from clipdump.core.quarantine import (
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
    load_manifest,
    load_retention,
    log_to_vault,
    plan_replace,
    purge,
    quarantine_root,
    restore,
    retention_preview,
)
from clipdump.core.units import format_size
from clipdump.core.vault import Vault, default_vault_path
from clipdump.gui import confirm, dialogs
from clipdump.gui.pages.base import Page, heading, hint
from clipdump.gui.session import Session
from clipdump.gui.tasks import ConfirmBridge, Report
from clipdump.gui.widgets import (
    Cell,
    error_color,
    fill_table,
    make_table,
    selected_data,
    size_cell,
)

HELD_HEADERS = ["Original", "Size", "Replaced", "Deleted after"]
CANDIDATE_HEADERS = ["Original", "Size", "Compressed", "Saving"]


@dataclass(frozen=True, slots=True)
class QuarantineState:
    """What the page shows, read in the background."""

    library_root: Path
    entries: tuple[Entry, ...]
    retention_days: int | None
    due: PurgeReport  # a dry run: what the next purge would delete now


# --- Background work (no Qt) -------------------------------------------------------------------


def _log(out_dir: Path, root: Path, action: str, results: list[MoveResult]) -> str | None:
    """Log to the vault if there is one; never creates it, never fails the action."""
    vault_path = default_vault_path(out_dir)
    if not results or not vault_path.is_file():
        return None
    try:
        with Vault.open(vault_path) as vault:
            return log_to_vault(vault, root, action, results)
    except Exception as exc:
        return f"could not log to the vault: {exc}"


def library_root_of(out_dir: Path) -> Path:
    """The library root recorded under the output folder. Raises LibraryError if damaged,
    ValueError if none is recorded yet."""
    root = read_marker(out_dir)
    if root is None:
        raise ValueError(
            f"no library is recorded under {out_dir} yet: compress into it first (the Compress "
            "page records the library folder on its first real run)"
        )
    return root.resolve()


def read_state(out_dir: Path, _token: CancelToken, _report: Report) -> QuarantineState:
    root = library_root_of(out_dir)
    return QuarantineState(
        library_root=root,
        entries=tuple(load_manifest(root)),
        retention_days=load_retention(root),
        due=purge(root, dry_run=True),
    )


def find_candidates(out_dir: Path, _token: CancelToken, _report: Report) -> ReplacePlan:
    root = library_root_of(out_dir)
    vault_path = default_vault_path(out_dir)
    if not vault_path.is_file():
        raise ValueError(f"no vault at {vault_path}: nothing is recorded as compressed yet")
    with Vault.open(vault_path) as vault:
        records = vault.compressed_outputs()
    return plan_replace(root, records)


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
    root = plan.library_root
    with output_lock(out_dir, "replace"):
        purged = purge(root)
        _log(out_dir, root, "purge", [r for r in purged.results if r.ok])
        results = confirm_and_replace(plan, confirm=ask, on_result=lambda r: report(("moved", r)))
        warning = _log(out_dir, root, "replace", results)
    return ReplaceOutcome(purged, tuple(results), warning)


def run_restore(
    out_dir: Path, targets: list[Path] | None, _token: CancelToken, _report: Report
) -> list[MoveResult]:
    root = library_root_of(out_dir)
    with output_lock(out_dir, "restore"):
        results = restore(root, targets)
        _log(out_dir, root, "restore", [r for r in results if r.entry is not None])
    return results


def run_purge(out_dir: Path, _t: CancelToken, _r: Report) -> PurgeReport:
    """The ordinary purge of everything due (`clipdump purge`)."""
    root = library_root_of(out_dir)
    with output_lock(out_dir, "purge"):
        result = purge(root)
        _log(out_dir, root, "purge", [r for r in result.results if r.ok])
    return result


def run_set_retention(
    out_dir: Path, days: int | None, ask: Confirm, _t: CancelToken, _r: Report
) -> PurgeReport:
    """Like `clipdump quarantine --retention-days`: if the new period makes originals due at
    once, it is saved (and they are purged) only once the user typed `purge`. Cancelled:
    PurgeRefused, and the previous period stays. Nothing due: saved without asking."""
    root = library_root_of(out_dir)
    with output_lock(out_dir, "quarantine settings"):
        preview = retention_preview(root, days)
        result = confirm_and_set_retention(root, days, preview, confirm=ask)
        _log(out_dir, root, "purge", [r for r in result.results if r.ok])
    return result


# --- The page ----------------------------------------------------------------------------------


def shown_path(path: Path | str, root: Path) -> str:
    """`path` relative to the library root when it is inside it (the full path is in the
    tooltip), else as is."""
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return str(path)


def _local(entry: Entry) -> str:
    return entry.replaced_time.astimezone().strftime("%Y-%m-%d %H:%M")


class QuarantinePage(Page):
    title = "Quarantine"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.state: QuarantineState | None = None
        self.plan: ReplacePlan | None = None
        self.bridge = ConfirmBridge(self._ask)

        self.where = QLabel()
        self.where.setWordWrap(True)
        self.where.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        # Replace
        self.find_button = QPushButton("Find replaceable originals")
        self.find_button.clicked.connect(self.look_for_candidates)
        self.replace_button = QPushButton("Replace...")
        self.replace_button.setEnabled(False)
        self.replace_button.clicked.connect(self.replace)
        self.candidates = make_table(CANDIDATE_HEADERS, stretch=0)
        self.plan_label = QLabel(
            "Only outputs that passed verification, still match their original, and are "
            "smaller are offered."
        )
        self.plan_label.setWordWrap(True)
        replace_box = QGroupBox("Replace originals with their compressed versions")
        replace_layout = QVBoxLayout(replace_box)
        row = QHBoxLayout()
        row.addWidget(self.find_button)
        row.addWidget(self.replace_button)
        row.addStretch()
        replace_layout.addLayout(row)
        replace_layout.addWidget(self.plan_label)
        replace_layout.addWidget(self.candidates, 1)

        # Held originals
        self.held = make_table(HELD_HEADERS, stretch=0)
        self.held_label = QLabel()
        self.held_label.setWordWrap(True)
        self.restore_button = QPushButton("Restore selected")
        self.restore_button.clicked.connect(self.restore_selected)
        self.restore_all_button = QPushButton("Restore all")
        self.restore_all_button.clicked.connect(self.restore_all)
        held_box = QGroupBox("Originals held in quarantine")
        held_layout = QVBoxLayout(held_box)
        held_layout.addWidget(self.held_label)
        held_layout.addWidget(self.held, 1)
        row = QHBoxLayout()
        row.addWidget(self.restore_button)
        row.addWidget(self.restore_all_button)
        row.addStretch()
        held_layout.addLayout(row)

        # Retention and purge
        self.retention_on = QCheckBox("Delete quarantined originals after")
        self.retention_days = QSpinBox()
        self.retention_days.setRange(1, 3650)
        self.retention_days.setValue(30)
        self.retention_days.setSuffix(" day(s)")
        self.retention_on.toggled.connect(self.retention_days.setEnabled)
        self.retention_days.setEnabled(False)
        self.apply_button = QPushButton("Apply")
        self.apply_button.clicked.connect(self.apply_retention)
        self.due_label = QLabel()
        self.due_label.setWordWrap(True)
        self.purge_button = QPushButton("Purge now")
        self.purge_button.clicked.connect(self.purge_now)
        retention_box = QGroupBox("Retention")
        retention_layout = QVBoxLayout(retention_box)
        row = QHBoxLayout()
        row.addWidget(self.retention_on)
        row.addWidget(self.retention_days)
        row.addWidget(self.apply_button)
        row.addStretch()
        retention_layout.addLayout(row)
        retention_layout.addWidget(
            hint(
                "Off (the default) keeps originals until you restore them. With a period set, "
                "originals older than it are deleted when clipdump compresses or replaces in "
                "this library, and only while their replacement is still in place."
            )
        )
        row = QHBoxLayout()
        row.addWidget(self.due_label, 1)
        row.addWidget(self.purge_button)
        retention_layout.addLayout(row)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(held_box, 1)
        right_layout.addWidget(retention_box)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(replace_box)
        split.addWidget(right)
        split.setSizes([560, 560])

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout = QVBoxLayout(self)
        layout.addWidget(heading("Quarantine"))
        layout.addWidget(
            hint(
                "Replacing moves each original into the quarantine folder inside your library "
                "and puts its verified compressed version in its place. Nothing is deleted "
                "until a retention period you set has passed. You are asked every time."
            )
        )
        layout.addWidget(self.where)
        layout.addWidget(split, 1)
        layout.addWidget(self.status)

        self._refresh_when_idle = False
        self.busy_changed.connect(self._busy_changed)
        session.folders_changed.connect(self.refresh)
        self._set_busy(False)

    # --- Reading ---

    def refresh(self) -> None:
        out = self.session.out_dir
        if out is None:
            self._no_library("Choose an output folder on the Library page first.")
            return
        if self.busy:
            return
        self.start(
            lambda t, r: read_state(out, t, r), self._show_state, on_failed=self._read_failed
        )

    def _no_library(self, text: str) -> None:
        self.state = None
        self.where.setText(text)
        fill_table(self.held, [])
        self.held_label.setText("")
        self.due_label.setText("")
        self._set_busy(self.busy)

    def _read_failed(self, exc: object) -> None:
        if isinstance(exc, ValueError):  # no library recorded yet: not an error worth a dialog
            self._no_library(str(exc)[:1].upper() + str(exc)[1:] + ".")
            return
        self._no_library("The quarantine could not be read.")
        self.show_error(exc)

    def _show_state(self, state: object) -> None:
        assert isinstance(state, QuarantineState)
        self.state = state
        root = state.library_root
        self.where.setText(f"Library: {root}\nQuarantine folder: {quarantine_root(root)}")
        days = state.retention_days
        self.retention_on.setChecked(days is not None)
        self.retention_days.setEnabled(days is not None)
        if days is not None:
            self.retention_days.setValue(days)

        held = [e for e in state.entries if e.state == State.REPLACED]
        rows = []
        for e in held:
            due = "never (retention off)"
            if days is not None:
                due = (e.replaced_time + timedelta(days=days)).astimezone().strftime("%Y-%m-%d")
            rows.append(
                [
                    Cell(
                        shown_path(e.original, root),
                        tooltip=f"{e.original}\nHeld at {e.quarantined}",
                    ),
                    size_cell(e.original_bytes),
                    Cell(_local(e), e.replaced_at),
                    Cell(due),
                ]
            )
        fill_table(self.held, rows, data=[e.original for e in held])
        restored = sum(1 for e in state.entries if e.state == State.RESTORED)
        purged = sum(1 for e in state.entries if e.state == State.PURGED)
        text = (
            f"{len(held)} original(s) held, {format_size(sum(e.original_bytes for e in held))}; "
            f"{restored} restored and {purged} purged so far."
        )
        pending = [e for e in state.entries if e.state == State.PENDING]
        if pending:
            text += f" {len(pending)} replacement(s) were interrupted: Restore all puts them back."
            self.held_label.setStyleSheet(f"color: {error_color(self).name()}")
        else:
            self.held_label.setStyleSheet("")
        self.held_label.setText(text)

        due = state.due
        if due.retention_days is None:
            self.due_label.setText("Retention is off: nothing is ever deleted.")
        elif not due.removed:
            self.due_label.setText(f"Nothing is older than {due.retention_days} day(s).")
        else:
            size = sum(r.entry.original_bytes for r in due.removed if r.entry is not None)
            self.due_label.setText(
                f"{len(due.removed)} original(s), {format_size(size)}, are past the retention "
                "period and will be deleted the next time clipdump compresses or replaces "
                "in this library (or now, with Purge now)."
            )
        self._set_busy(self.busy)

    # --- Replace ---

    def look_for_candidates(self) -> None:
        out = self.session.out_dir
        if out is None:
            dialogs.show_warning(self, "Choose folders", "Choose the folders on the Library page.")
            return
        self.plan = None
        self.status.setText("Checking compressed outputs against their originals...")
        self.start(lambda t, r: find_candidates(out, t, r), self._show_plan)

    def _show_plan(self, plan: object) -> None:
        assert isinstance(plan, ReplacePlan)
        self.plan = plan
        rows = [
            [
                Cell(
                    shown_path(c.source, plan.library_root),
                    tooltip=f"{c.source}\nCompressed version: {c.output}",
                ),
                size_cell(c.source_bytes),
                size_cell(c.output_bytes),
                size_cell(c.source_bytes - c.output_bytes),
            ]
            for c in plan.candidates
        ]
        fill_table(self.candidates, rows)
        text = (
            f"{len(plan.candidates)} original(s), {format_size(plan.source_bytes)}, can be "
            f"replaced by verified outputs totalling {format_size(plan.output_bytes)}; "
            f"{format_size(plan.freed_bytes)} freed once the originals are purged."
        )
        if plan.skipped:
            reasons = "\n".join(f"{s.path}: {s.reason}" for s in plan.skipped)
            text += f" {len(plan.skipped)} not offered (hover for why)."
            self.plan_label.setToolTip(reasons)
        else:
            self.plan_label.setToolTip("")
        self.plan_label.setText(text)
        self.status.setText("")
        self._set_busy(self.busy)

    def _ask(self, request: ConfirmRequest) -> str | None:
        """The confirmation callback the core calls (on the UI thread, via the bridge)."""
        where = ""
        if self.state is not None:
            where = str(quarantine_root(self.state.library_root))
        return confirm.ask_typed_confirmation(self, request, where)

    def replace(self) -> None:
        out, plan = self.session.out_dir, self.plan
        if out is None or plan is None or not plan.candidates:
            return
        self.status.setText("Waiting for your confirmation...")
        self.start(
            lambda t, r: run_replace(out, plan, self.bridge.ask, t, r),
            self._replaced,
            on_progress=self._moved,
            on_failed=self._action_failed,
        )

    def _moved(self, update: object) -> None:
        match update:
            case ("moved", MoveResult() as result):
                word = "Replaced" if result.ok else "Not replaced"
                self.status.setText(f"{word}: {result.path} ({result.detail})")
            case _:
                pass

    def _replaced(self, outcome: object) -> None:
        assert isinstance(outcome, ReplaceOutcome)
        done = sum(1 for r in outcome.results if r.ok)
        problems = [r for r in outcome.results if not r.ok]
        text = f"{done} of {len(outcome.results)} replaced. Restore puts any of them back."
        if outcome.purged.removed:
            text += f" Retention purge removed {len(outcome.purged.removed)} older original(s)."
        if outcome.log_warning:
            text += f" Vault: {outcome.log_warning}."
        self.status.setText(text)
        if problems:
            dialogs.show_warning(
                self,
                "Some originals were not replaced",
                "\n".join(f"{r.path}: {r.detail}" for r in problems),
            )
        self._after_change()

    # --- Restore ---

    def restore_selected(self) -> None:
        chosen = [Path(str(p)) for p in selected_data(self.held)]
        if not chosen:
            dialogs.show_warning(self, "Nothing selected", "Select originals to restore.")
            return
        self._restore(chosen)

    def restore_all(self) -> None:
        self._restore(None)

    def _restore(self, targets: list[Path] | None) -> None:
        out = self.session.out_dir
        if out is None:
            return
        self.status.setText("Restoring...")
        self.start(
            lambda t, r: run_restore(out, targets, t, r),
            self._restored,
            on_failed=self._action_failed,
        )

    def _restored(self, results: object) -> None:
        assert isinstance(results, list)
        done = sum(1 for r in results if r.ok)
        self.status.setText(
            f"{done} of {len(results)} restored." if results else "Nothing to restore."
        )
        problems = [r for r in results if not r.ok]
        if problems:
            dialogs.show_warning(
                self,
                "Some originals were not restored",
                "\n".join(f"{r.path}: {r.detail}" for r in problems),
            )
        self._after_change()

    # --- Retention and purge ---

    def apply_retention(self) -> None:
        if self.state is None or self.session.out_dir is None:
            return
        days = self.retention_days.value() if self.retention_on.isChecked() else None
        out = self.session.out_dir
        setting = "off" if days is None else f"{days} day(s)"
        # A new period can make originals due at once: deleting those needs its own
        # confirmation (the typed word `purge`), never the silent automatic purge. The period
        # itself is only saved once the user confirmed. In the background, because finding out
        # what is due probes each of those files and its replacement.
        self.status.setText(f"Checking what a retention of {setting} would delete now...")
        self.start(
            lambda t, r: run_set_retention(out, days, self.bridge.ask, t, r),
            lambda report: self._retention_set(setting, report),
            on_failed=self._purge_refused,
        )

    def _retention_set(self, setting: str, report: object) -> None:
        assert isinstance(report, PurgeReport)
        if report.results:
            self._purged(report)
            return
        self.status.setText(f"Retention set to {setting}.")
        self._after_change()

    def _purge_refused(self, exc: object) -> None:
        if isinstance(exc, PurgeRefused):
            self.status.setText(f"Retention not changed: {exc}.")
            self._after_change()  # re-reads the saved (previous) period into the controls
            return
        self._action_failed(exc)

    def purge_now(self) -> None:
        out = self.session.out_dir
        if out is None or self.state is None or not self.state.due.removed:
            return
        count = len(self.state.due.removed)
        question = (
            f"Permanently delete the {count} quarantined original(s) that are past the "
            f"retention period ({self.state.due.retention_days} day(s))? They cannot be "
            "restored afterwards."
        )
        if not dialogs.ask_yes_no(self, "Purge now", question):
            return
        self.start(lambda t, r: run_purge(out, t, r), self._purged)

    def _purged(self, report: object) -> None:
        assert isinstance(report, PurgeReport)
        kept = [r for r in report.results if not r.ok]
        self.status.setText(
            f"Purged {len(report.removed)} original(s)" + (f"; kept {len(kept)}." if kept else ".")
        )
        if kept:
            dialogs.show_warning(
                self, "Some originals were kept", "\n".join(f"{r.path}: {r.detail}" for r in kept)
            )
        self._after_change()

    # --- Shared ---

    def _action_failed(self, exc: object) -> None:
        self.status.setText("Nothing more was changed.")
        self.show_error(exc)
        self._after_change()

    def _after_change(self) -> None:
        """Files moved: forget the old plan and re-read the quarantine once the task ends
        (this runs inside the task's own result slot, while the page is still busy)."""
        self.plan = None
        fill_table(self.candidates, [])
        self.session.library_changed.emit()
        self._refresh_when_idle = True

    def _busy_changed(self, busy: bool) -> None:
        self._set_busy(busy)
        if not busy and self._refresh_when_idle:
            self._refresh_when_idle = False
            self.refresh()

    def _set_busy(self, busy: bool) -> None:
        has_library = self.state is not None
        self.find_button.setEnabled(not busy and self.session.out_dir is not None)
        self.replace_button.setEnabled(
            not busy and self.plan is not None and bool(self.plan.candidates)
        )
        held = has_library and any(
            e.state in (State.REPLACED, State.PENDING)
            for e in self.state.entries  # type: ignore[union-attr]
        )
        self.restore_button.setEnabled(not busy and held)
        self.restore_all_button.setEnabled(not busy and held)
        self.apply_button.setEnabled(not busy and has_library)
        self.purge_button.setEnabled(
            not busy and has_library and bool(self.state and self.state.due.removed)
        )
