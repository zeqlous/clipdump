"""The dialogs about folders: adding one (game folder or collection?), two games with the same
name, renaming, and moving compressed copies (the one-time update, or an edit of the list).

They show what the core worked out (`core.setup`, `core.migrate`) and hand back a choice; they
save and move nothing themselves.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from pathlib import Path

from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import QDialog, QLineEdit, QPushButton, QVBoxLayout, QWidget

from clipdump.core.migrate import MovePlan, OldLayout
from clipdump.core.setup import AddPreview, FoundGame, preview_add
from clipdump.core.sources import Detection, Kind, Layout, SourcesError
from clipdump.gui.controls import (
    Choice,
    ElidedText,
    Item,
    box,
    button,
    card,
    column,
    exclusive,
    notice,
    row,
    set_text,
    text,
)
from clipdump.gui.table import ROW_IN_DIALOG, Cell, Column, Row, Table, table_card
from clipdump.gui.theme import XL, XS, L, M, S


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}" + ("" if count == 1 else "s")


class Dialog(QDialog):
    """The frame of every dialog: title, content, buttons at the bottom right. Esc cancels."""

    def __init__(
        self, title: str, *content: Item, buttons: tuple[QPushButton, ...], width: int = 640,
        parent: QWidget | None = None,
    ) -> None:  # fmt: skip
        super().__init__(parent)
        self.setWindowTitle("clipdump")
        self.setModal(True)
        self.setFixedWidth(width)
        self.title_label = text(title, "title", wrap=True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(
            column(
                self.title_label, *content, S, row(None, *buttons, gap=S), gap=L, margin=XL
            )
        )  # fmt: skip

    def fit(self) -> None:
        """Just high enough for the content. Qt guesses the height of wrapped text too high."""
        layout = self.layout()
        if layout is not None:
            layout.activate()
            self.setFixedHeight(layout.totalHeightForWidth(self.width()))

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.fit()


# --- Adding a folder --------------------------------------------------------------------------

_KIND_TEXT = {
    Kind.COLLECTION: "A folder of game folders. Each folder inside becomes its own game.",
    Kind.GAME: "One game. Its clips are inside, also in subfolders.",
}


class KindChoices:
    """The two cards "Collection" and "Game folder", with an example from the real folder."""

    def __init__(self, folder: Path, found: Detection, on_change: Callable[[], object]) -> None:
        name = folder.name or str(folder)
        inside = [child for child, _count in found.folders[:2]] or ["Valorant"]
        examples = {
            Kind.COLLECTION: [f"Game: {child}" for child in inside],
            Kind.GAME: [f"Game: {name}", plural(found.clips, "clip") + " in all"],
        }
        self.choices: dict[Kind, Choice] = {}
        for kind, title in ((Kind.COLLECTION, "Collection"), (Kind.GAME, "Game folder")):
            well = box("well", *[text(e, "small", "text") for e in examples[kind]], gap=2, margin=M)
            choice = Choice(title, text(_KIND_TEXT[kind], tone="text2", wrap=True), S, well, None)
            self.choices[kind] = choice
        exclusive(list(self.choices.values()))
        self.choices[found.kind].radio.setChecked(True)
        for choice in self.choices.values():
            choice.chosen.connect(lambda: on_change())
        self.layout = row(*((c, 1) for c in self.choices.values()), gap=L)

    @property
    def kind(self) -> Kind:
        return next(k for k, choice in self.choices.items() if choice.radio.isChecked())


class AddFolderDialog(Dialog):
    """Shows the detected kind, why, and which games that gives, before anything is saved."""

    def __init__(
        self, layout: Layout, folder: Path, found: Detection, parent: QWidget | None = None
    ) -> None:
        self.before = layout
        self.folder = folder
        self.found = found
        self.preview: AddPreview | None = None
        self.kinds = KindChoices(folder, found, self._kind_changed)
        self.reason = text(wrap=True)
        hedge = notice("Please check: this could be either", text(_reason(found), wrap=True))
        hedge.setVisible(not found.sure)
        self.reason.setVisible(found.sure)
        self.table = Table(
            [Column("Game folder", stretch=True), Column("Clips", "number"),
             Column("Copies are saved in")],
            row_height=ROW_IN_DIALOG, sortable=False, empty="No clips were found in it.",
        )  # fmt: skip
        self.games_card = table_card(self.table)
        self.note = text("", "small", wrap=True)
        self.add_button = button("Add", self.accept, kind="primary")
        super().__init__(
            "Add a folder",
            ElidedText(str(folder), "strong"),
            hedge,
            self.kinds.layout,
            self.reason,
            column(self.games_card, self.note, gap=S),
            buttons=(button("Cancel", self.reject), self.add_button),
            width=760,
            parent=parent,
        )
        self.reason.setText(f"{_reason(found)} Change it above if that is wrong.")
        self.add_button.setDefault(True)
        self._kind_changed()

    def _kind_changed(self) -> None:
        preview = preview_add(self.before, self.folder, self.kinds.kind)
        self.preview = preview
        self.table.set_rows(
            Row(
                str(game.folder),
                (
                    Cell(game.name),
                    Cell(f"{game.clips:,}", game.clips),
                    Cell("needs another name", tone="warn")
                    if game.problem
                    else Cell(f"{game.name}\\"),
                ),
            )
            for game in preview.games
        )
        self.table.setMaximumHeight(min(self.table.maximumHeight(), 36 + 6 * ROW_IN_DIALOG))
        self.note.setText(_add_note(preview))
        self.note.setVisible(bool(self.note.text()))
        if self.kinds.kind is Kind.GAME:
            self.add_button.setText(f"Add {self.folder.name or self.folder}")
        else:
            self.add_button.setText(f"Add {plural(len(preview.new), 'game')}")
        self.games_card.updateGeometry()
        self.fit()


def _reason(found: Detection) -> str:
    looks = "a collection" if found.kind is Kind.COLLECTION else "a game folder"
    if not found.clips:
        return "No clips were found in it. You can still add it, and choose what it will be."
    return f"{found.reason} {'This is' if found.sure else 'It looks like'} {looks}."


def _add_note(preview: AddPreview) -> str:
    known = [g.name for g in preview.games if g.known]
    lines = []
    if known:
        names = known[0] if len(known) == 1 else plural(len(known), "game")
        verb = "is" if len(known) == 1 else "are"
        it = "It keeps its" if len(known) == 1 else "They keep their"
        lines.append(f"{names} {verb} already in your list. {it} folder and compressed copies.")
    if preview.flagged:
        lines.append(
            "A game with a name that is already taken gets one of its own in the next step."
        )
    return " ".join(lines)


# --- Names ------------------------------------------------------------------------------------


class NameDialog(Dialog):
    """Asks for a game's folder name in the output folder, and only accepts a free one. With a
    `rival`, it explains that two folders have the same name."""

    def __init__(
        self,
        layout: Layout,
        folder: Path,
        suggestion: str,
        *,
        rival: Path | None = None,
        no_label: str = "Cancel",
        parent: QWidget | None = None,
    ) -> None:
        self.before = layout
        self.folder = folder
        self.result_layout: Layout | None = None
        self.edit = QLineEdit(suggestion)
        self.edit.textChanged.connect(lambda _text: self._check())
        self.problem = text("", "small", "error", wrap=True)
        self.use_button = button("Use this name", self.accept, kind="primary")
        self.use_button.setDefault(True)
        content: list[Item] = []
        if rival is not None:
            title = f"Two folders are called {folder.name}"
            where = layout.out_dir / layout.name_of(rival).name
            content = [
                text(
                    "Both would save their copies in the same place. Give this one a different "
                    "name so their clips never mix.",
                    wrap=True,
                ),
                card(
                    text("Already in your list", "small"),
                    ElidedText(str(rival), "strong"),
                    ElidedText(f"Its copies go to {where}", tone="text2"),
                    gap=XS,
                ),
            ]
            caption = "New"
        else:
            title, caption = f"Rename {layout.name_of(folder).name}", "Game folder"
        super().__init__(
            title,
            *content,
            card(
                text(caption, "small"),
                ElidedText(str(folder), "strong"),
                row(text("Save its copies in"), (self.edit, 1)),
                self.problem,
                gap=S,
            ),
            text(
                "This only names the folder inside the output folder. Your recordings keep their "
                "names.",
                "small",
                wrap=True,
            ),
            buttons=(button(no_label, self.reject), self.use_button),
            parent=parent,
        )
        self._check()
        self.edit.selectAll()
        self.edit.setFocus()

    def _check(self) -> None:
        try:
            self.result_layout = self.before.with_name(self.folder, self.edit.text().strip())
        except SourcesError as exc:
            self.result_layout = None
            set_text(self.problem, _plain(str(exc)))
        self.problem.setVisible(self.result_layout is None)
        self.fit()
        self.use_button.setEnabled(self.result_layout is not None)

    def accept(self) -> None:
        if self.result_layout is not None:
            super().accept()


def _plain(message: str) -> str:
    return message[:1].upper() + message[1:] + ("" if message.endswith(".") else ".")


# --- Moving copies ----------------------------------------------------------------------------


class KindDialog(Dialog):
    """Before the one-time update: is the old library root one game or a collection?"""

    def __init__(self, old: OldLayout, parent: QWidget | None = None) -> None:
        self.kinds = KindChoices(old.root, old.found, lambda: None)
        super().__init__(
            "Update this output folder",
            ElidedText(str(old.root), "strong"),
            notice("Please check: this could be either", text(_reason(old.found), wrap=True)),
            self.kinds.layout,
            buttons=(
                button("Not now", self.reject),
                button("Next", self.accept, kind="primary"),
            ),
            width=720,
            parent=parent,
        )


class MovesDialog(Dialog):
    """Shows every compressed copy that would move, before any does."""

    def __init__(self, plan: MovePlan, *, update: bool, parent: QWidget | None = None) -> None:
        self.plan = plan
        out = plan.out_dir
        self.table = Table(
            [Column("Now", stretch=True), Column("After", stretch=False)],
            row_height=ROW_IN_DIALOG,
            sortable=False,
        )
        shown = [(str(m.old), str(m.new), "text") for m in plan.moves]
        shown += [(str(x.path), f"stays: {x.reason}", "text2") for x in plan.left]
        self.table.set_rows(
            Row(old, (Cell(old, tip=old), Cell(_short(new), tip=new, tone=tone)))
            for old, new, tone in shown
        )
        self.table.setMaximumHeight(min(self.table.maximumHeight(), 36 + 8 * ROW_IN_DIALOG))
        self.table.setMinimumHeight(self.table.maximumHeight())
        count = len(plan.moves)
        content: list[Item] = []
        if update:
            title = "Update this output folder"
            content.append(
                text(
                    "clipdump now gives every game its own folder. This output folder comes from "
                    "an older version.",
                    wrap=True,
                )
            )
        else:
            title = "Move compressed copies"
            content.append(
                text("This change gives some compressed copies another folder.", wrap=True)
            )
        facts: list[Item] = [
            text("Your recordings and the quarantine are not touched."),
            text("Nothing is compressed again, overwritten or deleted."),
        ]
        if plan.left:
            facts.append(text(f"{plural(len(plan.left), 'file')} will stay (listed above)."))
        headline = f"{plural(count, 'compressed copy').replace('copys', 'copies')} will move"
        if not count:
            headline = "No compressed copy has to move"
        content += [text(headline + ", only inside", "strong"), ElidedText(str(out))]
        if shown:
            content.append(table_card(self.table))
        content.append(column(*facts, gap=XS))
        if update:
            content.append(
                text(
                    "Until this is done you can look around and restore originals, but not "
                    "compress or replace.",
                    "small",
                    wrap=True,
                )
            )
        label = f"Move {count:,} {'copy' if count == 1 else 'copies'}" if count else "Update"
        self.go_button = button(label, self.accept, kind="primary")
        super().__init__(
            title,
            *content,
            buttons=(button("Not now" if update else "Cancel", self.reject), self.go_button),
            width=880,
            parent=parent,
        )


def _short(path: str, most: int = 58) -> str:
    """A path cut in the middle (the tooltip has all of it), so both columns keep room."""
    if len(path) <= most:
        return path
    half = (most - 1) // 2
    return f"{path[:half]}…{path[-half:]}"


class Interrupted(StrEnum):
    FINISH = "finish"
    UNDO = "undo"
    LATER = "later"


class InterruptedDialog(Dialog):
    """A move was cut short (power cut, crash): finish it or undo it."""

    def __init__(self, out_dir: Path, parent: QWidget | None = None) -> None:
        self.answer = Interrupted.LATER
        undo = button("Undo the move", lambda: self._choose(Interrupted.UNDO))
        finish = button("Finish the move", lambda: self._choose(Interrupted.FINISH), kind="primary")
        super().__init__(
            "Moving your compressed copies was interrupted",
            ElidedText(str(out_dir), "strong"),
            text(
                "Some copies are already in their new place, some are not. Nothing is lost: "
                "clipdump wrote down every move before it started. You can finish, or put "
                "everything back as it was.",
                wrap=True,
            ),
            text(
                "Until then you cannot compress, replace or restore in this output folder.",
                "small",
                wrap=True,
            ),
            buttons=(button("Not now", self.reject), undo, finish),
            parent=parent,
        )

    def _choose(self, answer: Interrupted) -> None:
        self.answer = answer
        self.accept()


# --- What the Folders page calls (tests replace these) ------------------------------------------


def ask_add(
    parent: QWidget | None, layout: Layout, folder: Path, found: Detection
) -> AddPreview | None:
    dialog = AddFolderDialog(layout, folder, found, parent)
    return dialog.preview if dialog.exec() == QDialog.DialogCode.Accepted else None


def ask_other_name(
    parent: QWidget | None, layout: Layout, game: FoundGame, *, alone: bool
) -> Layout | None:
    """`alone`: the folder being added is this one game, so "no" means not adding it."""
    no_label = "Don't add it" if alone else "Not now"
    dialog = NameDialog(
        layout, game.folder, game.suggestion, rival=game.rival, no_label=no_label, parent=parent
    )
    return dialog.result_layout if dialog.exec() == QDialog.DialogCode.Accepted else None


def ask_rename(parent: QWidget | None, layout: Layout, folder: Path) -> Layout | None:
    dialog = NameDialog(layout, folder, layout.name_of(folder).name, parent=parent)
    return dialog.result_layout if dialog.exec() == QDialog.DialogCode.Accepted else None


def ask_kind(parent: QWidget | None, old: OldLayout) -> Kind | None:
    dialog = KindDialog(old, parent)
    return dialog.kinds.kind if dialog.exec() == QDialog.DialogCode.Accepted else None


def ask_moves(parent: QWidget | None, plan: MovePlan, *, update: bool) -> bool:
    return MovesDialog(plan, update=update, parent=parent).exec() == QDialog.DialogCode.Accepted


def ask_interrupted(parent: QWidget | None, out_dir: Path) -> Interrupted:
    dialog = InterruptedDialog(out_dir, parent)
    dialog.exec()
    return dialog.answer
