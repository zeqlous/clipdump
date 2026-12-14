"""The questions of Undo (invariant 14): what goes back and what is removed, the second question
for copies that no Recycle Bin can take, and an Undo that was cut short.

They show what `core.undo` planned and hand back the answer; they move and remove nothing.
Enter never answers yes.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path

from PySide6.QtWidgets import QDialog, QPushButton, QWidget

from clipdump.core.undo import UndoItem, UndoPlan
from clipdump.gui.controls import ElidedText, Item, button, column, text
from clipdump.gui.dialogs import Dialog
from clipdump.gui.table import ROW_IN_DIALOG, Cell, Column, Row, Table, table_card
from clipdump.gui.theme import XS
from clipdump.gui.words import plural, size

MOST_ROWS = 8


def _bounded(table: Table) -> None:
    """As high as its rows, up to `MOST_ROWS`; longer lists scroll."""
    table.setMaximumHeight(min(table.maximumHeight(), 36 + MOST_ROWS * ROW_IN_DIALOG))
    table.setMinimumHeight(table.maximumHeight())


def _no_default(cancel: QPushButton) -> QPushButton:
    cancel.setDefault(True)
    return cancel


class UndoDialog(Dialog):
    def __init__(self, plan: UndoPlan, parent: QWidget | None = None) -> None:
        self.table = Table(
            [Column("Clip", stretch=True), Column("Original"), Column("Copy removed", "number")],
            row_height=ROW_IN_DIALOG,
            sortable=False,
        )
        self.table.set_rows(_row(item) for item in plan.items)
        _bounded(self.table)
        count = len(plan.items)
        copies = [i for i in plan.items if i.copy is not None]
        facts: list[Item] = []
        if plan.replaced:
            verb = "goes" if plan.replaced == 1 else "go"
            facts.append(
                text(f"{plural(plan.replaced, 'original')} {verb} back to where it was.", wrap=True)
                if plan.replaced == 1
                else text(f"{plan.replaced:,} originals {verb} back to where they were.", wrap=True)
            )
        removed = f"{plural(len(copies), 'compressed copy')}, {size(plan.copy_bytes)}"
        facts.append(text(f"Removed: {removed}.", "strong", wrap=True))
        forever = sum(1 for i in copies if i.no_bin)
        if forever:
            words = (
                f"{plural(forever, 'compressed copy')} cannot go to the Recycle Bin. You are asked "
                "about that next."
            )
            facts.append(text(words, tone="warn", wrap=True))
        if copies and forever < len(copies):
            facts.append(text("Removed copies go to the Recycle Bin.", wrap=True))
        facts.append(text("No original is ever deleted.", wrap=True))
        content: list[Item] = [table_card(self.table), column(*facts, gap=XS)]
        if plan.skipped:
            self.skipped = Table(
                [Column("Left as they are", stretch=True)],
                row_height=ROW_IN_DIALOG,
                sortable=False,
            )
            self.skipped.set_rows(
                Row(n, (Cell(f"{s.path.name}: {s.reason}", tip=f"{s.path}\n{s.reason}"),))
                for n, s in enumerate(plan.skipped)
            )
            _bounded(self.skipped)
            content.append(table_card(self.skipped))
        self.go_button = button(f"Undo {plural(count, 'clip')}", self.accept, kind="primary")
        super().__init__(
            f"Undo compressing {plural(count, 'clip')}?",
            *content,
            buttons=(_no_default(button("Cancel", self.reject)), self.go_button),
            width=760,
            parent=parent,
        )


def _row(item: UndoItem) -> Row:
    removed = item.copy is not None
    back = "goes back" if item.entry_id is not None else "stays"
    return Row(
        item.original,
        (
            Cell(item.original.name, tip=str(item.original)),
            Cell(back),
            Cell(
                size(item.copy_bytes) if removed else "kept",
                tone="text" if removed else "text2",
                tip=str(item.copy) if removed else item.note,
            ),
        ),
    )


class PermanentDialog(Dialog):
    """The second question: these copies would be deleted for good."""

    def __init__(self, items: Sequence[UndoItem], parent: QWidget | None = None) -> None:
        self.table = Table(
            [Column("Compressed copy", stretch=True), Column("Size", "number")],
            row_height=ROW_IN_DIALOG,
            sortable=False,
        )
        self.table.set_rows(
            Row(
                item.original,
                (
                    Cell(str(item.copy), tip=f"{item.copy}\n{item.no_bin}"),
                    Cell(size(item.copy_bytes)),
                ),
            )
            for item in items
        )
        _bounded(self.table)
        why = dict.fromkeys(f"{i.no_bin[:1].upper()}{i.no_bin[1:]}." for i in items)
        count = plural(len(items), "compressed copy")
        self.delete_button = button("Delete permanently", self.accept, kind="primary")
        super().__init__(
            f"Delete {count} permanently?",
            column(*(text(line, wrap=True) for line in why), gap=XS),
            table_card(self.table),
            text(
                "They cannot be brought back. If you keep them, those clips stay exactly as they "
                "are now.",
                wrap=True,
            ),
            buttons=(_no_default(button("Keep them", self.reject)), self.delete_button),
            width=760,
            parent=parent,
        )


class Unfinished(StrEnum):
    FINISH = "finish"
    GIVE_UP = "give up"
    LATER = "later"


class UnfinishedDialog(Dialog):
    def __init__(self, out_dir: Path, parent: QWidget | None = None) -> None:
        self.answer = Unfinished.LATER
        give_up = button("Give it up", lambda: self._choose(Unfinished.GIVE_UP))
        finish = button("Finish the Undo", lambda: self._choose(Unfinished.FINISH), kind="primary")
        super().__init__(
            "An Undo was not finished",
            ElidedText(str(out_dir), "strong"),
            text(
                "Finishing does what you said yes to before. Giving it up removes nothing: "
                "originals that are back stay back, and the others stay replaced.",
                wrap=True,
            ),
            text(
                "Until then you cannot undo other clips or move compressed copies.",
                "small",
                wrap=True,
            ),
            buttons=(button("Not now", self.reject), give_up, finish),
            parent=parent,
        )

    def _choose(self, answer: Unfinished) -> None:
        self.answer = answer
        self.accept()


# --- What the pages call (tests replace these) ---------------------------------------------------


def ask_undo(parent: QWidget | None, plan: UndoPlan) -> bool:
    return UndoDialog(plan, parent).exec() == QDialog.DialogCode.Accepted


def ask_permanent(parent: QWidget | None, items: Sequence[UndoItem]) -> bool:
    return PermanentDialog(items, parent).exec() == QDialog.DialogCode.Accepted


def ask_unfinished(parent: QWidget | None, out_dir: Path) -> Unfinished:
    dialog = UnfinishedDialog(out_dir, parent)
    dialog.exec()
    return dialog.answer
