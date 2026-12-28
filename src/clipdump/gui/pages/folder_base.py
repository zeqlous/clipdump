"""What the pages that show the source folders share (Add clips and Folders): looking inside
the folders, adding one, naming games, and moving compressed copies.

Every change goes through `core.migrate` (`plan_edit` / `plan_update`, then `apply`): if it
gives compressed copies another place, the moves are shown first and made only after a yes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PySide6.QtWidgets import QComboBox, QFrame, QWidget

from clipdump.core.cancel import CancelToken
from clipdump.core.lock import LockError
from clipdump.core.merging import Merge, MergePreview, keep_apart, merged_layout, preview_merge
from clipdump.core.migrate import (
    Move,
    MovePlan,
    MoveReport,
    OldLayout,
    apply,
    old_layout,
    plan_edit,
    plan_update,
    resume,
    rollback,
)
from clipdump.core.scan import SkippedLink, skipped_links
from clipdump.core.setup import FoundGame, describe_games, on_other_drive
from clipdump.core.sources import (
    Coverage,
    Detection,
    Kind,
    Layout,
    Source,
    SourcesError,
    check_folder,
    detect_kind,
)
from clipdump.core.suggest import suggestions
from clipdump.core.units import format_size
from clipdump.gui import dialogs, folder_dialogs, merge_dialogs
from clipdump.gui.controls import (
    ElidedText,
    Item,
    button,
    clear_layout,
    column,
    notice,
    row,
    text,
)
from clipdump.gui.folder_dialogs import Interrupted
from clipdump.gui.pages.base import Page
from clipdump.gui.session import Session
from clipdump.gui.steps import Step
from clipdump.gui.tasks import Report
from clipdump.gui.theme import XL
from clipdump.gui.words import plural

Ask = Literal["moves", "always", "no"]


@dataclass(frozen=True, slots=True)
class SourceFacts:
    """What a source folder looks like on disk, read in the background."""

    found: Detection
    games: tuple[FoundGame, ...]
    other_drive: bool
    links: tuple[SkippedLink, ...]  # not looked into

    @property
    def clips(self) -> int:
        return sum(g.clips for g in self.games)


def read_facts(layout: Layout) -> dict[Path, SourceFacts]:
    return {
        source.path: SourceFacts(
            detect_kind(source.path, exclude=layout.out_dir),
            tuple(describe_games(layout, source)),
            on_other_drive(source.path, layout.out_dir),
            tuple(skipped_links(layout, source)),
        )
        for source in layout.sources
        if source.path.is_dir()
    }


def library_missing(session: Session) -> bool:
    """The drive of the output folder is not there: it would read as an empty one."""
    out = session.out_dir
    return out is not None and not Path(out.anchor).exists()


class FolderPage(Page):
    """A page that lists the source folders and can change the list."""

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.facts: dict[Path, SourceFacts] = {}
        self.content = column(gap=XL)
        self.status = text("", tone="text2", wrap=True)
        self.status.hide()
        self.busy_changed.connect(lambda _busy: self._set_busy())
        self.busy_changed.connect(self._ended)

    def _ended(self, busy: bool) -> None:
        if not busy:
            self.session.set_running(Step.ADD, None)

    # --- What is shown ---

    @property
    def layout_shown(self) -> Layout:
        return self.session.layout

    @property
    def asks_before_removing(self) -> bool:
        return True

    def _build(self) -> None:
        raise NotImplementedError

    def _rebuild(self, *, read: bool = True) -> None:
        clear_layout(self.content)
        self._build()
        self._set_busy()
        if read:
            self._read_facts()

    def refresh(self) -> None:
        self._read_facts()

    def _read_facts(self) -> None:
        layout = self.layout_shown
        if layout.needs_update or not layout.sources:
            return
        self.lookup(lambda _t, _r: (layout, read_facts(layout)), self._facts_read)

    def _facts_read(self, result: object) -> None:
        layout, facts = result  # type: ignore[misc]
        if layout == self.layout_shown and facts != self.facts:
            self.facts = facts
            self._rebuild(read=False)

    def _add_all(self, *items: Item) -> None:
        for item in items:
            if isinstance(item, QWidget):
                self.content.addWidget(item)
            elif item is not None and not isinstance(item, int | tuple):
                self.content.addLayout(item)

    def _set_busy(self) -> None:
        for index in range(self.content.count()):
            item = self.content.itemAt(index)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setEnabled(not self.busy)

    def amount_text(self, source: Source, facts: SourceFacts) -> str:
        content = games_text(source, facts)
        overview = self.session.overview
        if overview is None:
            return content
        folders = {g.folder for g in facts.games}
        size = sum(f.video.size_bytes for f in overview.files if f.video.game_folder in folders)
        return f"{content}, {format_size(size)}" if size else content

    def _needs_name(self, game: FoundGame) -> QFrame:
        why = (
            f"{game.rival} has the same name. Its clips are not compressed until it has a name of "
            "its own."
            if game.rival is not None
            else f"{game.problem[:1].upper()}{game.problem[1:]}."
        )
        return notice(
            f"{game.folder.name or game.folder} needs a name",
            text(why, "small", "text", wrap=True),
            row(button("Choose a name...", lambda: self.name_game(game)), None),
        )

    # --- Changing the list ---

    def add_folder(self) -> None:
        folder = dialogs.ask_folder(self, "Choose a folder of clips")
        if folder is not None:
            self.add(folder)

    def add(self, folder: Path) -> None:
        """Start adding a folder: look inside, then ask what it is."""
        layout = self.layout_shown
        try:
            folder = check_folder(layout.out_dir, folder)
        except SourcesError as exc:
            self.show_error(exc)
            return
        coverage = layout.coverage(folder)
        if coverage in (Coverage.LISTED, Coverage.GAME):
            dialogs.show_info(
                self, "Already in your list", f"The clips in {folder} are included already."
            )
            return
        if coverage is Coverage.INSIDE:
            game = layout.game_folder(folder)
            name = game.name if game is not None else "another game"
            question = (
                f"The clips in {folder} are included already, as part of {name}. Should this "
                "folder become a game of its own?"
            )
            if dialogs.ask_yes_no(self, f"Part of {name}", question):
                self._name_and_save(layout.with_source(folder, Kind.GAME), [folder], alone=True)
            return
        self.lookup(
            lambda _t, _r: detect_kind(folder, exclude=layout.out_dir),
            lambda found: self._detected(folder, found),
        )

    def _detected(self, folder: Path, found: object) -> None:
        assert isinstance(found, Detection)
        preview = folder_dialogs.ask_add(self, self.layout_shown, folder, found)
        if preview is None:
            return
        alone = preview.kind is Kind.GAME
        self._name_and_save(preview.layout, [g.folder for g in preview.flagged], alone=alone)

    def _name_and_save(self, layout: Layout, flagged: list[Path], *, alone: bool) -> None:
        """Ask for a name for each game whose own name is taken, then save. Without a name a
        game stays in the list, marked, and is not compressed."""
        for folder in flagged:
            game = found_game(layout, folder)
            if game is None or not game.problem:
                continue
            named = folder_dialogs.ask_other_name(self, layout, game, alone=alone)
            if named is not None:
                layout = named
            elif alone:
                return
        self._save(layout)

    def name_game(self, game: FoundGame) -> None:
        self._name_and_save(self.layout_shown, [game.folder], alone=True)

    def rename(self, folder: Path) -> None:
        named = folder_dialogs.ask_rename(self, self.layout_shown, folder)
        if named is not None:
            self._save(named)

    def change_kind(self, source: Source, widget: QComboBox) -> None:
        kind = Kind(widget.currentData())
        if kind is not source.kind:
            layout = self.layout_shown.with_source(source.path, kind)
            flagged = [g.folder for g in describe_games(layout, source) if g.problem]
            self._name_and_save(layout, flagged, alone=False)

    def remove_source(self, folder: Path) -> None:
        question = (
            f"Take {folder} off the list? No file is touched: your clips and the compressed "
            "copies stay where they are."
        )
        if not self.asks_before_removing or dialogs.ask_yes_no(self, "Remove folder", question):
            self._save(self.layout_shown.without_source(folder))

    def _save(self, layout: Layout, *, ask: Ask = "moves", action: str = "") -> None:
        """Save an edited list; copies move along. `ask`: show the moves first when there are
        some ("moves"), always (merging and separating by hand), or not at all: the user has
        just seen them and said yes (the merge dialog)."""
        self._say("Checking whether compressed copies have to move...")
        self.start(
            lambda token, _r: plan_edit(layout, cancel=token),
            lambda plan: self.when_idle(
                lambda: self._planned(plan, update=False, ask=ask, action=action)
            ),
            on_failed=self._failed,
        )

    # --- Merging and separating ---

    def check_matches(self) -> None:
        """Offer the games that look like one, with what each merge would do."""
        if self.busy or not self.session.ready or self.session.layout.needs_update:
            return
        layout = self.layout_shown

        def work(token: CancelToken, _report: Report) -> list[tuple[MergePreview, bool]]:
            return [
                (preview_merge(layout, Merge(s.folders, s.name), cancel=token), s.likely)
                for s in suggestions(layout)
            ]

        self._say("Working out what merging would move...")
        self.start(
            work,
            lambda found: self.when_idle(lambda: self._choose_matches(found)),
            on_failed=self._failed,
        )

    def _choose_matches(self, found: object) -> None:
        assert isinstance(found, list)
        self._say("")
        if not found:
            words = "No games look like the same one. You can still merge them by hand."
            dialogs.show_info(self, "No matches", words)
            return
        merges = merge_dialogs.ask_merge(self, found, self._keep_apart)
        self.session.reload()  # "Keep separate" may have changed the list
        if merges:
            try:
                layout = merged_layout(self.session.layout, merges)
            except SourcesError as exc:
                self.show_error(exc)
                return
            self._save(layout, ask="no")

    def _keep_apart(self, merge: Merge) -> bool:
        try:
            keep_apart(self.session.layout.out_dir, merge.folders)
        except (SourcesError, LockError) as exc:
            self.show_error(exc)
            return False
        return True

    def merge_by_hand(self) -> None:
        layout = merge_dialogs.ask_merge_by_hand(self, self.layout_shown)
        if layout is not None:
            self._save(layout, ask="always", action="Merge")

    def separate(self, folder: Path) -> None:
        layout = folder_dialogs.ask_separate(self, self.layout_shown, folder)
        if layout is not None:
            self._save(layout, ask="always", action="Separate")

    # --- Moving copies ---

    def offer_update(self) -> None:
        """Ask about the one-time update, or about a move that was cut short."""
        layout, out = self.session.layout, self.session.out_dir
        if out is None or not layout.needs_update or self.busy:
            return
        if layout.interrupted:
            answer = folder_dialogs.ask_interrupted(self, out)
            if answer is Interrupted.LATER:
                return
            undo = answer is Interrupted.UNDO
            self._say("Putting everything back..." if undo else "Finishing the move...")
            self.session.set_running(Step.ADD, "Moving copies...")
            self.start(
                lambda _t, _r: rollback(out) if undo else resume(out),
                self._moved,
                on_failed=self._failed,
            )
            return
        self.start(
            lambda _t, _r: old_layout(out),
            lambda old: self.when_idle(lambda: self._update_kind(old)),
            on_failed=self._failed,
        )

    def _update_kind(self, old: object) -> None:
        out = self.session.out_dir
        if not isinstance(old, OldLayout) or out is None:
            return
        kind = old.found.kind if old.found.sure else folder_dialogs.ask_kind(self, old)
        if kind is None:
            return
        self._say("Working out which copies have to move...")
        self.start(
            lambda token, _r: plan_update(out, kind, cancel=token),
            lambda plan: self.when_idle(lambda: self._planned(plan, update=True)),
            on_failed=self._failed,
        )

    def _planned(self, plan: object, *, update: bool, ask: Ask = "moves", action: str = "") -> None:
        assert isinstance(plan, MovePlan)
        self._say("")
        wanted = ask == "always" or (ask == "moves" and bool(plan.moves or update))
        title = f"{action} these folders?" if action else ""
        if wanted and not folder_dialogs.ask_moves(
            self, plan, update=update, title=title, action=action
        ):
            self._rebuild()  # the drop-downs show again what is saved
            return
        if plan.moves:
            self.session.set_running(Step.ADD, "Moving copies...")
        self.start(
            lambda _t, report: apply(plan, on_move=lambda i, n, move: report((i, n, move))),
            self._moved,
            on_progress=self._move_progress,
            on_failed=self._failed,
        )

    def _move_progress(self, update: object) -> None:
        index, total, move = update  # type: ignore[misc]
        assert isinstance(move, Move)
        self._say(f"Moving {index:,} of {total:,}: {move.new}")
        self.session.set_running(Step.ADD, f"Moving {index:,} of {total:,}")

    def _moved(self, report: object) -> None:
        assert isinstance(report, MoveReport)
        moved = plural(report.moved, "compressed copy")
        self._say(f"Moved {moved} inside the output folder." if report.moved else "")
        if report.problems:
            listed = "\n".join(f"{p.path}: {p.reason}" for p in report.problems[:20])
            dialogs.show_warning(self, "Some copies stayed where they are", listed)
        self.session.reload()
        self.session.library_changed.emit()

    def _failed(self, exc: object) -> None:
        self._say("")
        self.show_error(exc)
        self.session.reload()

    def _say(self, message: str) -> None:
        self.status.setText(message)
        self.status.setVisible(bool(message))


# --- Links that were skipped ------------------------------------------------------------------

SHOWN_LINKS = 5


def link_lines(links: Sequence[SkippedLink]) -> list[Item]:
    """What was skipped and what to do about it, for a notice or a card."""
    one = len(links) == 1
    words = (
        f"{plural(len(links), 'link')} {'was' if one else 'were'} skipped. Links are not looked "
        f"into, so that no clip is compressed twice. To include {'its' if one else 'their'} clips, "
        "add the folder shown after the arrow."
    )
    lines: list[Item] = [text(words, tone="warn", wrap=True)]
    for link in links[:SHOWN_LINKS]:
        line = ElidedText(f"{link.path.name} → {link.folder}", "small")
        line.setToolTip(str(link))
        lines.append(line)
    if len(links) > SHOWN_LINKS:
        lines.append(text(f"and {len(links) - SHOWN_LINKS:,} more", "small"))
    return lines


# --- Text (pure) ------------------------------------------------------------------------------


def found_game(layout: Layout, folder: Path) -> FoundGame | None:
    source = layout.owner(folder)
    games = describe_games(layout, source) if source is not None else []
    return next((g for g in games if g.folder == folder), None)


def games_text(source: Source, facts: SourceFacts) -> str:
    clips = plural(facts.clips, "clip")
    if source.kind is Kind.GAME:
        return clips
    return f"{plural(len(facts.games), 'game')}, {clips}"


def detected_text(facts: SourceFacts | None) -> str:
    if facts is None:
        return ""
    found = facts.found
    parts = []
    if found.folders:
        parts.append(f"{plural(len(found.folders), 'folder')} with clips inside")
    if found.loose:
        parts.append(f"{plural(found.loose, 'clip')} directly inside")
    return "Found: " + " and ".join(parts) if parts else "No clips found"
