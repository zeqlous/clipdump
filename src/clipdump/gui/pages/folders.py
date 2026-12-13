"""Folders page: what was chosen, to change later. Remove a folder, change what it is, rename
a game, choose another output folder, and the one-time update of output folders made by an older
version. A new library is set up on the Add clips page."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QFrame, QGridLayout

from clipdump.core.migrate import apply, plan_edit
from clipdump.core.setup import check_output, no_output_yet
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
from clipdump.gui.pages.folder_base import (
    FolderPage,
    detected_text,
    games_text,
    library_missing,
)
from clipdump.gui.session import Recent, Session
from clipdump.gui.steps import Step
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
    title = "Folders"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.out_notes: tuple[str, ...] = ()
        self.compose(
            self.title,
            "Which folders clipdump reads, and where it writes compressed copies.",
            self.status,
            self.content,
            None,
        )
        session.folders_changed.connect(self._rebuild)
        self._rebuild()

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
        if session.out_dir is not None:
            self._add_all(
                holder(column(text("Compressed copies", "section"), self._output_card(), gap=M))
            )
        self._add_used_before()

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
                button("Change...", self.choose_output),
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

    # --- Output folders used before ---

    def _add_used_before(self) -> None:
        others = [e for e in self.session.recent() if e.out != self.session.out_dir]
        if not others:
            return
        cards = [self._used_card(entry) for entry in others]
        self._add_all(holder(column(text("Used before", "section"), *cards, gap=M)))

    def _used_card(self, entry: Recent) -> QFrame:
        out = entry.out
        sources, there = describe_folder(out)
        use = button("Use", lambda: self.use_library(out))
        use.setEnabled(there)
        remove = button(
            "Remove from list",
            lambda: self._forget(out),
            kind="link",
            tip="Only forgets it here. No file is touched.",
        )
        items: list[Item] = [
            row((ElidedText(out.name or str(out), "strong"), 1), remove, use),
            ElidedText(str(out), "small", "text2"),
            text(sources, wrap=True) if there else text(sources, tone="warn", wrap=True),
        ]
        if entry.opened is not None:
            items.append(text(f"Last used {moment(entry.opened)}", "small"))
        return card(*items, gap=XS)

    def use_library(self, out: Path) -> None:
        """Switch to an output folder used before, as it was. Nothing is moved or scanned."""
        self.out_notes = ()
        self.session.set_out_dir(out)
        self.offer_update()

    def _forget(self, out: Path) -> None:
        self.session.forget(out)
        self._rebuild()

    # --- The output folder ---

    def choose_output(self) -> None:
        folder = dialogs.ask_folder(
            self, "Choose a folder for compressed copies", self.session.out_dir
        )
        if folder is not None:
            self._use_output(folder)

    def _use_output(self, folder: Path) -> None:
        chosen = self.session.layout
        if not self.session.ready or chosen.needs_update:
            chosen = no_output_yet()
        try:
            found = check_output(folder, chosen)
        except SourcesError as exc:
            self.show_error(exc)
            return
        self.out_notes = found.notes
        if not found.layout.needs_update:
            try:
                plan = plan_edit(found.layout)
                if plan.moves and not folder_dialogs.ask_moves(self, plan, update=False):
                    return
                apply(plan)
            except Exception as exc:
                self.show_error(exc)
                return
        self.session.set_out_dir(found.layout.out_dir)
        if found.layout.needs_update:
            self.offer_update()
