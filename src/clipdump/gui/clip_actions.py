"""What can be done with ticked clips and games, wherever they are listed: undo compressing,
and "don't compress this again" (and taking that back).

One row that a page puts under its list. The page says what is ticked; everything else is the
core (`core.undo`, `core.exclude`). Undo asks once, and a second time only for copies that no
Recycle Bin can take; the answers are handed to the core's own callbacks.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget

from clipdump.core.cancel import CancelToken
from clipdump.core.exclude import set_excluded
from clipdump.core.lock import LockError
from clipdump.core.overview import LibraryOverview
from clipdump.core.quarantine import MoveResult, log_to_vault
from clipdump.core.sources import SourcesError
from clipdump.core.undo import (
    UndoItem,
    UndoPlan,
    cancel_undo,
    is_unfinished,
    plan_undo,
    resume_undo,
    still_replaced,
    undo,
)
from clipdump.core.vault import Vault, default_vault_path
from clipdump.gui import dialogs, undo_dialogs
from clipdump.gui.controls import button, row, text
from clipdump.gui.pages.base import Page
from clipdump.gui.steps import Step
from clipdump.gui.tasks import Report
from clipdump.gui.undo_dialogs import Unfinished
from clipdump.gui.words import plural


@dataclass(frozen=True, slots=True)
class Targets:
    """Single clips, and whole games by their name in the output folder."""

    files: tuple[Path, ...] = ()
    games: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.files or self.games)


def targets_of(chosen: Sequence[Path], overview: LibraryOverview | None) -> Targets:
    """A selection of game folders and clips, as the lists hold it."""
    files: list[Path] = []
    games: dict[str, None] = {}
    for path in chosen:
        game = overview.game_with(path) if overview is not None else None
        if game is None:
            files.append(path)
        else:
            games[game.game] = None
    return Targets(tuple(files), tuple(games))


# --- Background work (no Qt) -------------------------------------------------------------------


def log_moves(out_dir: Path, action: str, results: list[MoveResult]) -> str | None:
    """Log to the vault if there is one; never creates it, never fails the action."""
    vault_path = default_vault_path(out_dir)
    if not results or not vault_path.is_file():
        return None
    try:
        with Vault.open(vault_path) as vault:
            return log_to_vault(vault, out_dir, action, results)
    except Exception as exc:
        return f"could not log to the vault: {exc}"


def run_undo(plan: UndoPlan, permanent: bool, _t: CancelToken, _r: Report) -> list[MoveResult]:
    """`plan` was shown and confirmed; `permanent` is the answer about deleting for good."""
    results = undo(plan, confirm=lambda _plan: True, confirm_permanent=lambda _items: permanent)
    log_moves(plan.out_dir, "undo", results)
    return results


def finish_undo(out_dir: Path, _t: CancelToken, _r: Report) -> list[MoveResult]:
    results = resume_undo(out_dir)
    log_moves(out_dir, "undo", results)
    return results


def give_up_undo(out_dir: Path, _t: CancelToken, _r: Report) -> list[MoveResult]:
    results = cancel_undo(out_dir)
    log_moves(out_dir, "undo --cancel", results)
    return results


def given_up_text(results: Sequence[MoveResult]) -> str:
    """What giving up an Undo left behind. Copies removed before it was cut short stay removed."""
    replaced = sum(1 for r in results if still_replaced(r))
    back = len(results) - replaced
    words = ["Nothing more was removed."]
    if back:
        put = "is back in its place and stays" if back == 1 else "are back in their place and stay"
        words.append(f"{plural(back, 'original')} {put} there.")
    if replaced:
        verb = "is" if replaced == 1 else "are"
        words.append(f"{plural(replaced, 'clip')} {verb} still replaced, as before.")
    return " ".join(words)


def _listed(results: Sequence[MoveResult]) -> list[str]:
    """What went wrong, a line for each clip."""
    problems = [f"{r.path}: {r.detail}" for r in results if not r.ok]
    if len(problems) > 20:
        problems = [*problems[:20], f"... and {len(problems) - 20:,} more"]
    return problems


# --- The row ------------------------------------------------------------------------------------


class ClipActions(QWidget):
    changed = Signal()  # files or exclusions changed

    def __init__(self, page: Page, step: Step, *extra: QWidget) -> None:
        """`step`: the page's own, where a running Undo is shown. `extra`: buttons of the page's
        own, shown before the others."""
        super().__init__()
        self.step = step
        self.page = page
        self.session = page.session
        self.targets = Targets()
        self.can_undo = False
        self.busy = False
        self.label = text("", "small")
        self.include_button = button("Allow compressing", lambda: self.exclude(False))
        self.exclude_button = button("Don't compress again", lambda: self.exclude(True))
        self.undo_button = button("Undo compressing...", self.undo)
        self.setLayout(
            row(
                self.label,
                None,
                *extra,
                self.include_button,
                self.exclude_button,
                self.undo_button,
            )
        )
        page.busy_changed.connect(lambda _busy: self._enable())
        self.session.steps_changed.connect(self._enable)  # an Undo began or ended on any page
        self.hide()

    def show_for(self, targets: Targets, words: str = "", *, can_undo: bool = False) -> None:
        """What is ticked now (nothing: the row is hidden). `can_undo`: some of it has a
        compressed copy."""
        self.targets, self.can_undo = targets, can_undo
        layout = self.session.layout
        allowed = bool(targets) and self.session.ready and not layout.needs_update
        self.setVisible(allowed)
        if not allowed:
            return
        excluded = [bool(layout.exclusion(f)) for f in targets.files]
        # Listing the games reads the folders, so it is done once, and only if a game is excluded.
        games = layout.folders_by_name() if layout.excluded_games and targets.games else {}
        excluded += [
            any(layout.game_excluded(f) for f in games.get(name.casefold(), []))
            for name in targets.games
        ]
        self.label.setText(words)
        self.include_button.setVisible(any(excluded))
        self.exclude_button.setVisible(not all(excluded))
        self._enable()

    def _enable(self) -> None:
        free = not (self.busy or self.page.busy or self.session.undoing is not None)
        self.undo_button.setEnabled(free and self.can_undo)
        self.exclude_button.setEnabled(free)
        self.include_button.setEnabled(free)

    def _working(self, on: bool) -> None:
        self.busy = on
        self._enable()

    # --- Don't compress again ---

    def exclude(self, excluded: bool) -> None:
        out = self.session.out_dir
        if out is None or not self.targets:
            return
        try:
            change = set_excluded(out, self.targets.files, self.targets.games, excluded=excluded)
        except (SourcesError, LockError) as exc:
            self.page.show_error(exc)
            return
        if not change.changed:
            dialogs.show_info(self.page, "Nothing changed", "\n".join(change.unchanged[:10]))
            return
        overview = self.session.overview
        self.session.reload()
        if overview is not None:
            self.session.set_overview(overview.with_exclusions(self.session.layout))
        self.changed.emit()

    # --- Undo ---

    def undo(self) -> None:
        out = self.session.out_dir
        if out is None or self.busy or self.offer_unfinished() or not self.targets:
            return
        files, games = list(self.targets.files), list(self.targets.games)
        self._working(True)
        self.page.lookup(
            lambda _t, _r: plan_undo(out, files or None, games or None),
            self._planned,
            on_failed=self._failed,
        )

    def _planned(self, plan: object) -> None:
        assert isinstance(plan, UndoPlan)
        self._working(False)
        if not plan.items:
            why = [f"{s.path.name}: {s.reason}" for s in plan.skipped[:10]]
            dialogs.show_info(
                self.page, "Nothing to undo", "\n".join(why) or "No compressed copy is there."
            )
            return
        if not undo_dialogs.ask_undo(self.page, plan):
            return
        forever: list[UndoItem] = [i for i in plan.items if i.no_bin and i.copy is not None]
        permanent = bool(forever) and undo_dialogs.ask_permanent(self.page, forever)
        self._working(True)
        self.session.set_undoing(self.step)
        self.page.lookup(
            lambda t, r: run_undo(plan, permanent, t, r), self._undone, on_failed=self._failed
        )

    def offer_unfinished(self) -> bool:
        """If an Undo was cut short, ask what to do about it. True: there was one. One that is
        still running looks the same on disk (its journal is there), but is left alone."""
        if self.session.undoing is not None:
            return True
        out = self.session.out_dir
        if out is None or not self.session.ready or not is_unfinished(out):
            return False
        answer = undo_dialogs.ask_unfinished(self.page.window(), out)
        if answer is not Unfinished.LATER:
            finish = answer is Unfinished.FINISH
            work = finish_undo if finish else give_up_undo
            self._working(True)
            self.session.set_undoing(self.step)
            self.page.lookup(
                lambda t, r: work(out, t, r),
                self._undone if finish else self._given_up,
                on_failed=self._failed,
            )
        return True

    def _undone(self, results: object) -> None:
        assert isinstance(results, list)
        self._ended()
        done = sum(1 for r in results if r.ok)
        problems = _listed(results)
        if problems:
            title = f"{done:,} of {plural(len(results), 'clip')} done"
            dialogs.show_warning(self.page, title, "\n".join(problems))
        elif results:
            words = (
                "Compressing would include these clips again. Choose “Don't compress "
                "again” to stop that."
            )
            dialogs.show_info(self.page, f"Done: {plural(done, 'clip')}", words)
        self.session.library_changed.emit()
        self.changed.emit()

    def _given_up(self, results: object) -> None:
        assert isinstance(results, list)
        self._ended()
        words, problems = given_up_text(results), _listed(results)
        if problems:
            dialogs.show_warning(self.page, "Undo given up", "\n".join([words, "", *problems]))
        else:
            dialogs.show_info(self.page, "Undo given up", words)
        self.session.library_changed.emit()
        self.changed.emit()

    def _ended(self) -> None:
        self.session.set_undoing(None)
        self._working(False)

    def _failed(self, exc: BaseException) -> None:
        self._ended()
        self.page.show_error(exc)
        self.session.library_changed.emit()  # some of it may have happened
