"""Merging games: the games that look like one, with what each merge would move, and a merge the
user puts together by hand. They show what `core.merging` worked out and hand back a choice.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from PySide6.QtWidgets import QCheckBox, QDialog, QFrame, QLineEdit, QWidget

from clipdump.core.merging import Merge, MergePreview
from clipdump.core.sources import Layout, SourcesError
from clipdump.gui.controls import (
    ElidedText,
    Item,
    button,
    card,
    checkbox,
    column,
    holder,
    row,
    set_text,
    text,
)
from clipdump.gui.dialogs import Dialog
from clipdump.gui.pages.base import PageScroll
from clipdump.gui.table import ROW_IN_DIALOG, Cell, Column, Row, Table, table_card
from clipdump.gui.theme import XL, XS, M, S
from clipdump.gui.words import plural

LIST_HEIGHT = 400
SHOWN_CLIPS = 4


class ScrollList(PageScroll):
    """Cards under each other, as high as they are up to `LIST_HEIGHT`, then scrolling."""

    def __init__(self, *cards: Item) -> None:
        self.inner = column(*cards, gap=M, margin=(0, 0, S, 0))
        body = QWidget()
        body.setLayout(self.inner)
        super().__init__(body, self.inner)

    def fit_to(self, width: int) -> None:
        self.inner.activate()
        needed = self.inner.totalHeightForWidth(width)
        self.setFixedHeight(min(max(needed, 1) + 2, LIST_HEIGHT))


class MergeDialog(Dialog):
    """The suggestions, the likely ones ticked. "Keep separate" is remembered at once."""

    def __init__(
        self,
        found: Sequence[tuple[MergePreview, bool]],
        keep: Callable[[Merge], bool],
        parent: QWidget | None = None,
    ) -> None:
        self._keep = keep
        self.choices: list[tuple[Merge, QCheckBox]] = []
        self.list = ScrollList(*(self._card(preview, likely) for preview, likely in found))
        self.merge_button = button("Merge", self.accept, kind="primary")
        super().__init__(
            "Are these the same game?",
            text(
                "Ticked games get one folder in your library, and their compressed copies move "
                "there. Your recordings are not touched, and folders can be separated again.",
                wrap=True,
            ),
            self.list,
            buttons=(button("Cancel", self.reject), self.merge_button),
            width=820,
            parent=parent,
        )
        self._count()

    def _card(self, preview: MergePreview, likely: bool) -> QFrame:
        merge = preview.merge
        tick = checkbox(merge.name, checked=likely)
        tick.toggled.connect(lambda _on: self._count())
        keep = button("Keep separate", kind="link", tip="Not suggested again.")
        items: list[Item] = [row(tick, None, keep)]
        items += [ElidedText(str(folder), "small", "text2") for folder in merge.folders]
        for moved in preview.copies:
            verb = "moves" if moved.count == 1 else "move"
            words = (
                f"{plural(moved.count, 'compressed copy')} {verb} from {moved.source} to "
                f"{moved.target}."
            )
            items.append(text(words, wrap=True))
        if not preview.copies:
            items.append(text("No compressed copy has to move.", wrap=True))
        if preview.stay:
            stays = "stays where it is" if preview.stay == 1 else "stay where they are"
            items.append(text(f"{plural(preview.stay, 'file')} {stays}.", tone="text2", wrap=True))
        if preview.shared:
            items.append(_shared(preview.shared))
        shown = card(*items, gap=XS)
        keep.clicked.connect(lambda _on: self._kept(merge, shown))
        self.choices.append((merge, tick))
        return shown

    def _kept(self, merge: Merge, shown: QFrame) -> None:
        if not self._keep(merge):
            return
        self.choices = [c for c in self.choices if c[0] is not merge]
        shown.hide()
        self._count()
        self.fit()

    def merges(self) -> list[Merge]:
        return [merge for merge, tick in self.choices if tick.isChecked()]

    def _count(self) -> None:
        count = len(self.merges())
        self.merge_button.setEnabled(count > 0)
        self.merge_button.setText(f"Merge {plural(count, 'game')}" if count else "Merge")

    def fit(self) -> None:
        self.list.fit_to(self.width() - 2 * XL - S)
        super().fit()


def _shared(shared: Sequence[tuple[Path, str]]) -> QWidget:
    one = len(shared) == 1
    words = (
        f"{plural(len(shared), 'clip')} {'wants' if one else 'want'} the same place as another "
        f"one. {'It is' if one else 'They are'} left alone until one is renamed:"
    )
    lines: list[Item] = [text(words, tone="warn", wrap=True)]
    for clip, why in shared[:SHOWN_CLIPS]:
        line = ElidedText(str(clip), "small")
        line.setToolTip(why)
        lines.append(line)
    if len(shared) > SHOWN_CLIPS:
        lines.append(text(f"and {len(shared) - SHOWN_CLIPS:,} more", "small"))
    return holder(column(*lines, gap=XS))


class MergeByHandDialog(Dialog):
    """Tick the games that are one, and name it."""

    def __init__(self, layout: Layout, parent: QWidget | None = None) -> None:
        self.before = layout
        self.result_layout: Layout | None = None
        games: dict[str, list[Path]] = {}
        for folder in layout.game_folders():
            found = layout.name_of(folder)
            key = str(folder) if found.problem else found.name.casefold()
            games.setdefault(key, []).append(folder)
        self.games = {folders[0]: folders for folders in games.values()}
        self.table = Table(
            [Column("Game", stretch=True), Column("Folders", "number")],
            mode="check",
            row_height=ROW_IN_DIALOG,
            sort=(0, False),
            empty="No games found.",
        )
        self.table.set_rows(self._row(folder, folders) for folder, folders in self.games.items())
        self.table.setMaximumHeight(min(self.table.maximumHeight(), 36 + 9 * ROW_IN_DIALOG))
        self.table.setMinimumHeight(self.table.maximumHeight())
        self.name = QLineEdit()
        self._typed = False
        self.name.textEdited.connect(self._edited)
        self.name.textChanged.connect(lambda _t: self._check())
        self.problem = text("", "small", "error", wrap=True)
        self.merge_button = button("Merge...", self.accept, kind="primary")
        self.table.checked_changed.connect(self._ticked)
        super().__init__(
            "Merge games",
            text(
                "Tick the games that are one. You see what would move before anything does.",
                wrap=True,
            ),
            table_card(self.table),
            column(row(text("Name of the game"), (self.name, 1)), self.problem, gap=S),
            buttons=(button("Cancel", self.reject), self.merge_button),
            parent=parent,
        )
        self._check()

    def _row(self, folder: Path, folders: list[Path]) -> Row:
        found = self.before.name_of(folder)
        name = folder.name if found.problem else found.name
        tip = "\n".join(map(str, folders))
        return Row(folder, (Cell(name, tip=tip), Cell(f"{len(folders):,}", len(folders))))

    def _chosen(self) -> list[Path]:
        return [f for key in self.table.checked() if isinstance(key, Path) for f in self.games[key]]

    def _edited(self, _text: str) -> None:
        self._typed = True

    def _ticked(self) -> None:
        keys = self.table.checked()
        if not self._typed:
            first = next((k for k in keys if isinstance(k, Path)), None)
            self.name.setText(self.table.shown(first)[0] if first is not None else "")
        self._check()

    def _check(self) -> None:
        self.result_layout, why = None, ""
        if len(self.table.checked()) >= 2:
            try:
                self.result_layout = self.before.merged(self._chosen(), self.name.text().strip())
            except SourcesError as exc:
                why = str(exc)
        set_text(self.problem, why[:1].upper() + why[1:])
        self.problem.setVisible(bool(why))
        self.merge_button.setEnabled(self.result_layout is not None)
        self.fit()

    def accept(self) -> None:
        if self.result_layout is not None:
            super().accept()


# --- What the pages call (tests replace these) ---------------------------------------------------


def ask_merge(
    parent: QWidget | None,
    found: Sequence[tuple[MergePreview, bool]],
    keep: Callable[[Merge], bool],
) -> list[Merge]:
    """The merges the user said yes to; none if cancelled."""
    dialog = MergeDialog(found, keep, parent)
    return dialog.merges() if dialog.exec() == QDialog.DialogCode.Accepted else []


def ask_merge_by_hand(parent: QWidget | None, layout: Layout) -> Layout | None:
    dialog = MergeByHandDialog(layout, parent)
    return dialog.result_layout if dialog.exec() == QDialog.DialogCode.Accepted else None
