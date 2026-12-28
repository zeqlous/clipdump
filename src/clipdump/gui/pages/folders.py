"""Manage folders, a part of step 1 that opens from it: what was chosen, to change later. Remove a
folder, change what it is, rename a game, choose another output folder, and the one-time update of
output folders made by an older version. A new library is set up on the Add clips page."""

from __future__ import annotations

from pathlib import Path
from typing import cast

from PySide6.QtWidgets import QFrame, QGridLayout

from clipdump.core.cancel import CancelToken
from clipdump.core.migrate import MovePlan, apply, plan_edit
from clipdump.core.overview import FileState
from clipdump.core.setup import OutputCheck, check_output, no_output_yet
from clipdump.core.sources import Kind, Source, SourcesError, load_layout
from clipdump.gui import dialogs, folder_dialogs
from clipdump.gui.controls import (
    ElidedText,
    Item,
    box,
    button,
    card,
    choose,
    column,
    combo,
    holder,
    notice,
    row,
    text,
)
from clipdump.gui.folder_dialogs import UsedFolder
from clipdump.gui.pages.folder_base import (
    FolderPage,
    detected_text,
    games_text,
    library_missing,
    link_lines,
)
from clipdump.gui.session import Recent, Session
from clipdump.gui.steps import NAMES, Step
from clipdump.gui.tasks import Report
from clipdump.gui.theme import XS, L, M
from clipdump.gui.words import listing, moment

KINDS = [("collection of game folders", Kind.COLLECTION.value), ("game folder", Kind.GAME.value)]
SHOWN_SOURCES = 4


def describe_folder(out: Path) -> tuple[str, bool]:
    """(where its clips come from, or why it cannot be opened; whether it can)"""
    if not out.is_dir():
        return "The folder is not there now. Is its drive connected?", False
    try:
        layout = load_layout(out)
    except SourcesError:
        return "Its list of folders could not be read.", True
    if layout.legacy_root is not None:
        return "Made by an older version: it is updated when you use it.", True
    names = [s.path.name or str(s.path) for s in layout.sources]
    if not names:
        return "No clip folders yet.", True
    if len(names) > SHOWN_SOURCES:
        names = [*names[:SHOWN_SOURCES], f"{len(names) - SHOWN_SOURCES} more"]
    return f"Clips from {listing(names)}", True


class FoldersPage(FolderPage):
    title = "Manage folders"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.out_notes: tuple[str, ...] = ()
        back = button(
            f"\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK} {NAMES[Step.ADD]}",
            self.go_back,
            kind="link",
        )
        self.compose(
            self.title,
            "Which folders clipdump reads, and where it writes compressed copies.",
            self.status,
            self.content,
            None,
            crumb=holder(row(back, None)),
        )
        session.folders_changed.connect(self._rebuild)
        self._rebuild()

    def go_back(self) -> None:
        self.step_wanted.emit(Step.ADD)

    def _build(self) -> None:
        session = self.session
        layout = session.layout
        missing = library_missing(session)
        if missing:
            why = "Connect its drive, or choose another folder below."
            self._add_all(notice("Your library is not there", text(why, wrap=True)))
        elif session.layout_error is not None:
            message = str(session.layout_error)
            self._add_all(notice("The list of folders could not be read", text(message, wrap=True)))
        elif layout.interrupted:
            self._add_all(
                notice(
                    "Moving your compressed copies was interrupted",
                    text("Finish it or undo it before you go on.", wrap=True),
                    row(button("Finish or undo...", self.offer_update), None),
                )
            )
        elif layout.legacy_root is not None:
            self._add_all(
                notice(
                    "This output folder has to be updated first",
                    text(
                        "It comes from an older version. Until it is updated you can look around "
                        "and restore originals, but not compress or replace.",
                        wrap=True,
                    ),
                    row(button("Update...", self.offer_update), None),
                )
            )
        if not session.ready and session.layout_error is None and not missing:
            why = "Say where your recordings are and where the copies should go in step 1."
            go = button("Go to Add clips", lambda: self.step_wanted.emit(Step.ADD))
            self._add_all(notice("No clip folders yet", text(why, wrap=True), row(go, None)))
        elif session.ready and not layout.needs_update and session.layout_error is None:
            cards = [self._source_card(source) for source in layout.sources]
            head = row(
                text("Your clips", "section"),
                None,
                button("Add a folder...", self.add_folder),
            )
            self._add_all(holder(column(head, *cards, gap=M)))
        if session.ready and not layout.needs_update and session.layout_error is None:
            self._add_games()
        if session.out_dir is not None:
            self._add_all(
                holder(column(text("Compressed copies", "section"), self._output_card(), gap=M))
            )
        elif session.recent():
            self._add_all(row(button("Folders used before...", self.change_library), None))

    def _add_games(self) -> None:
        """Games whose clips come from several folders, and the ways to merge and separate."""
        head = row(
            text("Games", "section"),
            None,
            button("Check matches...", self.check_matches),
            button("Merge games...", self.merge_by_hand),
        )
        found = self.session.layout.folders_by_name().values()
        cards = [self._game_card(folders) for folders in found if len(folders) > 1]
        if not cards:
            words = "Folders with the same name are one game. No game has several folders yet."
            cards = [card(text(words, tone="text2", wrap=True))]
        self._add_all(holder(column(head, *cards, gap=M)))

    def _game_card(self, folders: list[Path]) -> QFrame:
        name = self.session.layout.name_of(folders[0]).name
        items: list[Item] = [
            row(
                (ElidedText(name, "strong"), 1),
                button("Rename...", lambda: self.rename(folders[0]), kind="link"),
            )
        ]
        items += [
            row(
                (ElidedText(str(folder), "small", "text2"), 1),
                button("Separate...", lambda f=folder: self.separate(f), kind="link"),
            )
            for folder in folders
        ]
        return card(*items, gap=XS)

    def _source_card(self, source: Source) -> QFrame:
        facts = self.facts.get(source.path)
        kind = combo(KINDS, width=240)
        choose(kind, source.kind.value)
        kind.activated.connect(lambda _i: self.change_kind(source, kind))
        items: list[Item] = [
            row(
                (ElidedText(str(source.path), "strong"), 1),
                button("Open", lambda: dialogs.open_folder(source.path)),
                button("Remove", lambda: self.remove_source(source.path)),
            ),
            row(text("This is a"), kind, (ElidedText(detected_text(facts), "small", "text2"), 1)),
        ]
        if not source.path.is_dir():
            items.append(
                text(
                    "This folder is not there now. Is its drive connected?", tone="warn", wrap=True
                )
            )
            return card(*items)
        if facts is None:
            items.append(text("Looking inside...", tone="text2"))
            return card(*items)
        amount = self.amount_text(source, facts)
        if source.kind is Kind.COLLECTION or amount != games_text(source, facts):
            items.append(text(amount, tone="text2"))  # a game's clips are in "Found" already
        for game in facts.games:
            own = source.kind is Kind.GAME or game.name.casefold() != game.folder.name.casefold()
            if game.problem:
                items.append(self._needs_name(game))
            elif own:
                items.append(
                    row(
                        text("Copies are saved as" if source.kind is Kind.GAME
                             else f"Copies of {game.folder.name} are saved as"),
                        ElidedText(game.name, "strong"),
                        button("Rename...", lambda f=game.folder: self.rename(f), kind="link"),
                        None,
                    )
                )  # fmt: skip
        if facts.links:
            items += link_lines(facts.links)
        if facts.other_drive:
            items.append(
                text(
                    "On another drive than your output folder: these clips can be compressed, but "
                    "their originals cannot be replaced.",
                    "small",
                    "warn",
                    wrap=True,
                )
            )
        return card(*items)

    def _output_card(self) -> QFrame:
        out = self.session.out_dir
        items: list[Item] = [
            row(
                (ElidedText(str(out), "strong"), 1),
                button("Open", lambda: dialogs.open_folder(out) if out else None),
                button("Change...", self.change_library),
            ),
            text(
                "Each game has its own folder here, no matter which of your folders it was found "
                "through.",
                tone="text2",
                wrap=True,
            ),
            *[text(note, "small", "warn", wrap=True) for note in self.out_notes],
        ]
        examples = [g for f in self.facts.values() for g in f.games if not g.problem][:2]
        if examples and out is not None:
            grid = QGridLayout()
            grid.setHorizontalSpacing(L)
            grid.setVerticalSpacing(XS)
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(2, 1)
            for index, game in enumerate(examples):
                grid.addWidget(ElidedText(str(game.folder / "clip.mp4"), "small"), index, 0)
                grid.addWidget(text("→", "small"), index, 1)
                grid.addWidget(ElidedText(str(out / game.name / "clip.mp4"), "small"), index, 2)
            items.append(box("well", grid, margin=M))
        return card(*items)

    # --- Changing the library ---

    def change_library(self) -> None:
        session, overview = self.session, self.session.overview
        used = [self._used(e) for e in session.recent() if e.out != session.out_dir]
        copies = None
        if overview is not None:
            copies = sum(f.state is FileState.COMPRESSED for f in overview.files)
        answer = folder_dialogs.ask_library(self, session.out_dir, copies, used, session.forget)
        if isinstance(answer, Path):
            self.use_library(answer)
        elif answer == folder_dialogs.BROWSE:
            self.choose_output()

    def _used(self, entry: Recent) -> UsedFolder:
        summary, there = describe_folder(entry.out)
        when = f"Last used {moment(entry.opened)}" if entry.opened is not None else ""
        return UsedFolder(entry.out, summary, there, when)

    def use_library(self, out: Path) -> None:
        """Switch to an output folder used before, as it was. Nothing is moved or scanned."""
        self.out_notes = ()
        self.session.set_out_dir(out)
        self.offer_update()

    # --- The output folder ---

    def choose_output(self) -> None:
        folder = dialogs.ask_folder(
            self, "Choose a folder for compressed copies", self.session.out_dir
        )
        if folder is not None:
            self._use_output(folder)

    def _use_output(self, folder: Path) -> None:
        """Take the folders along to another output folder. Looking at it, and moving copies that
        are in it already, can take a while, so both are done in the background."""
        chosen = self.session.layout
        if not self.session.ready or chosen.needs_update:
            chosen = no_output_yet()

        def look(token: CancelToken, _report: Report) -> tuple[OutputCheck, MovePlan | None]:
            found = check_output(folder, chosen)
            old = found.layout.needs_update
            return found, None if old else plan_edit(found.layout, cancel=token)

        self._say("Looking at the folder...")
        self.start(
            look,
            lambda result: self.when_idle(lambda: self._output_checked(result)),
            on_failed=self._failed,
        )

    def _output_checked(self, result: object) -> None:
        found, plan = cast(tuple[OutputCheck, MovePlan | None], result)
        self._say("")

        def switch() -> None:
            self.out_notes = found.notes
            self.session.set_out_dir(found.layout.out_dir)

        if plan is None:
            switch()
            self.offer_update()
            return
        if plan.moves and not folder_dialogs.ask_moves(self, plan, update=False):
            return

        def saved(report: object) -> None:
            switch()
            if plan.moves:
                self._moved(report)

        if plan.moves:
            self.session.set_running(Step.ADD, "Moving copies...")
        self.start(
            lambda _t, report: apply(plan, on_move=lambda i, n, move: report((i, n, move))),
            saved,
            on_progress=self._move_progress,
            on_failed=self._failed,
        )
