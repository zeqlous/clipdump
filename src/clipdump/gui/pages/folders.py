"""Folders page: which folders clipdump reads, and where it writes compressed copies. Also the
first-start setup, and the one-time update of output folders made by an older version.

Every change goes through `core.migrate` (`plan_edit` / `plan_update`, then `apply`): if it
gives compressed copies another place, the moves are shown first and made only after a yes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QFrame, QGridLayout, QWidget

from clipdump.core.lock import LockError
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
from clipdump.core.paths import path_key
from clipdump.core.setup import (
    FoundGame,
    check_output,
    describe_games,
    finish,
    no_output_yet,
    on_other_drive,
)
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
from clipdump.core.units import format_size
from clipdump.gui import dialogs, folder_dialogs
from clipdump.gui.controls import (
    ElidedText,
    Item,
    box,
    button,
    card,
    choose,
    clear_layout,
    column,
    combo,
    holder,
    notice,
    row,
    text,
)
from clipdump.gui.folder_dialogs import Interrupted
from clipdump.gui.pages.base import ActionBar, Page
from clipdump.gui.session import Session
from clipdump.gui.theme import XL, XS, L, M, S
from clipdump.gui.words import plural

KINDS = [("collection of game folders", Kind.COLLECTION.value), ("game folder", Kind.GAME.value)]


@dataclass(frozen=True, slots=True)
class SourceFacts:
    """What a source folder looks like on disk, read in the background."""

    found: Detection
    games: tuple[FoundGame, ...]
    other_drive: bool

    @property
    def clips(self) -> int:
        return sum(g.clips for g in self.games)


@dataclass(slots=True)
class Setup:
    """The choices of the first start, before anything is saved."""

    layout: Layout = field(default_factory=no_output_yet)
    out_dir: Path | None = None
    notes: tuple[str, ...] = ()


def read_facts(layout: Layout) -> dict[Path, SourceFacts]:
    return {
        source.path: SourceFacts(
            detect_kind(source.path, exclude=layout.out_dir),
            tuple(describe_games(layout, source)),
            on_other_drive(source.path, layout.out_dir),
        )
        for source in layout.sources
        if source.path.is_dir()
    }


class FoldersPage(Page):
    title = "Folders"
    setup_done = Signal()  # the user pressed "Scan my clips"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.setup: Setup | None = None
        self.facts: dict[Path, SourceFacts] = {}
        self.out_notes: tuple[str, ...] = ()
        self.content = column(gap=XL)
        self.status = text("", tone="text2", wrap=True)
        self.status.hide()
        self.scan_button = button("Scan my clips", self.finish_setup, kind="primary")
        self.bar = ActionBar(self.scan_button)
        self.compose(
            "Folders",
            "Which folders clipdump reads, and where it writes compressed copies.",
            self.status,
            self.content,
            None,
            bar=self.bar,
        )
        self.busy_changed.connect(lambda _busy: self._set_busy())
        session.folders_changed.connect(self._folders_changed)
        self._folders_changed()

    # --- What is shown ---

    @property
    def layout_shown(self) -> Layout:
        return self.setup.layout if self.setup is not None else self.session.layout

    def _folders_changed(self) -> None:
        if self.session.ready or self.session.layout_error is not None:
            self.setup = None
        elif self.setup is None:
            self.setup = Setup()
            if self.session.out_dir is not None:
                self._use_output(self.session.out_dir)
        self._rebuild()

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

    def _rebuild(self, *, read: bool = True) -> None:
        clear_layout(self.content)
        if self.setup is not None:
            self._build_setup(self.setup)
        else:
            self._build_settings()
        self.bar.setVisible(self.setup is not None)
        self._set_busy()
        if read:
            self._read_facts()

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
        self._update_bar()

    # --- First start ---

    def _build_setup(self, setup: Setup) -> None:
        self.title_label.setText("Welcome to clipdump")
        self.purpose_label.setText(
            "Two choices and you are ready. Your clips are only read, unless you later choose to "
            "replace them."
        )
        chosen: list[Item] = []
        for source in setup.layout.sources:
            remove = button("Remove", lambda path=source.path: self.remove_source(path))
            facts = self.facts.get(source.path)
            detail = _games_text(source, facts) if facts is not None else "Looking inside..."
            inner = column(ElidedText(str(source.path), "strong"), text(detail, "small"), gap=XS)
            chosen.append(box("well", (inner, 1), remove, margin=M, gap=S, horizontal=True))
        add_kind = "" if chosen else "primary"
        examples = row(
            (
                _example("A game folder has clips inside", "Captures \\ Rocket League \\ clip.mp4"),
                1,
            ),
            (
                _example(
                    "A collection has game folders inside",
                    "Captures \\ Rocket League, Valorant, Minecraft...",
                ),
                1,
            ),
            gap=L,
        )
        first = card(
            text("1.  Where are your clips?", "section"),
            text(
                "Pick the folder your recorder saves to. It can be one game, or the folder that "
                "holds all your games. clipdump looks inside and tells you which one it found.",
                tone="text2",
                wrap=True,
            ),
            XS,
            *(chosen if chosen else [examples]),
            XS,
            row(
                button("Add a folder...", self.add_folder, kind=add_kind),
                text("You can add more at any time, in any order.", "small"),
                None,
                gap=L,
            ),
            margin=XL,
        )
        out = setup.out_dir
        path = ElidedText(str(out), "strong") if out else text("No folder chosen yet", tone="text2")
        second = card(
            text("2.  Where should compressed copies go?", "section"),
            text(
                "Pick an empty folder, or one you already use with clipdump. Every game gets its "
                "own folder in there. Your originals stay where they are.",
                tone="text2",
                wrap=True,
            ),
            XS,
            box("well", (path, 1), button("Choose...", self.choose_output), margin=M,
                horizontal=True),
            *[text(note, "small", "warn", wrap=True) for note in setup.notes],
            text(
                "Tip: to replace originals later, choose a folder on the same drive as your "
                "clips.",
                "small",
                wrap=True,
            ),
            margin=XL,
        )  # fmt: skip
        self._add_all(first, second)

    def _update_bar(self) -> None:
        setup = self.setup
        ready = setup is not None and bool(setup.layout.sources) and setup.out_dir is not None
        self.scan_button.setEnabled(ready and not self.busy)
        if setup is None:
            return
        if not setup.layout.sources:
            self.bar.say("Add a folder to continue")
        elif setup.out_dir is None:
            self.bar.say("Choose where compressed copies should go")
        else:
            self.bar.say("Ready", "Scanning only reads your clips")

    def finish_setup(self) -> None:
        setup = self.setup
        if setup is None or setup.out_dir is None or not setup.layout.sources:
            return
        try:
            finish(setup.layout)
        except (LockError, SourcesError, OSError) as exc:
            self.show_error(exc)
            return
        self.setup = None
        self.session.set_out_dir(setup.out_dir)
        self.setup_done.emit()

    # --- The settings, once set up ---

    def _build_settings(self) -> None:
        self.title_label.setText("Folders")
        self.purpose_label.setText(
            "Which folders clipdump reads, and where it writes compressed copies."
        )
        layout = self.session.layout
        if self.session.layout_error is not None:
            message = str(self.session.layout_error)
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
        if not layout.needs_update and self.session.layout_error is None:
            cards = [self._source_card(source) for source in layout.sources]
            head = row(
                text("Your clips", "section"),
                None,
                button("Add a folder...", self.add_folder),
            )
            self._add_all(holder(column(head, *cards, gap=M)))
        self._add_all(
            holder(column(text("Compressed copies", "section"), self._output_card(), gap=M))
        )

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
            row(text("This is a"), kind, (ElidedText(_detected(facts), "small", "text2"), 1)),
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
        amount = self._amount(source, facts)
        if source.kind is Kind.COLLECTION or amount != _games_text(source, facts):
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

    def _amount(self, source: Source, facts: SourceFacts) -> str:
        content = _games_text(source, facts)
        overview = self.session.overview
        if overview is None:
            return content
        folders = {path_key(g.folder) for g in facts.games}
        size = sum(g.size_bytes for g in overview.games if path_key(g.folder) in folders)
        return f"{content}, {format_size(size)}" if size else content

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
            game = _found(layout, folder)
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
        if self.setup is not None or dialogs.ask_yes_no(self, "Remove folder", question):
            self._save(self.layout_shown.without_source(folder))

    def _save(self, layout: Layout) -> None:
        if self.setup is not None:
            self.setup.layout = layout
            self._rebuild()
            return
        self._say("Checking whether compressed copies have to move...")
        self.start(
            lambda token, _r: plan_edit(layout, cancel=token),
            lambda plan: self.when_idle(lambda: self._planned(plan, update=False)),
            on_failed=self._failed,
        )

    # --- The output folder ---

    def choose_output(self) -> None:
        folder = dialogs.ask_folder(
            self, "Choose a folder for compressed copies", self.session.out_dir
        )
        if folder is not None:
            self._use_output(folder)

    def _use_output(self, folder: Path) -> None:
        chosen = self.layout_shown
        if self.setup is None and chosen.needs_update:
            chosen = no_output_yet()
        try:
            found = check_output(folder, chosen)
        except SourcesError as exc:
            self.show_error(exc)
            return
        out = found.layout.out_dir
        if self.setup is not None and not found.layout.needs_update:
            self.setup.layout, self.setup.out_dir = found.layout, out
            self.setup.notes = found.notes
            self._rebuild()
            return
        self.setup = None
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
        self.session.set_out_dir(out)
        if found.layout.needs_update:
            self.offer_update()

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

    def _planned(self, plan: object, *, update: bool) -> None:
        assert isinstance(plan, MovePlan)
        self._say("")
        if (plan.moves or update) and not folder_dialogs.ask_moves(self, plan, update=update):
            self._rebuild()  # the drop-downs show again what is saved
            return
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


# --- Text (pure) ------------------------------------------------------------------------------


def _found(layout: Layout, folder: Path) -> FoundGame | None:
    source = layout.owner(folder)
    games = describe_games(layout, source) if source is not None else []
    return next((g for g in games if g.folder == folder), None)


def _games_text(source: Source, facts: SourceFacts) -> str:
    clips = plural(facts.clips, "clip")
    if source.kind is Kind.GAME:
        return clips
    return f"{plural(len(facts.games), 'game')}, {clips}"


def _detected(facts: SourceFacts | None) -> str:
    if facts is None:
        return ""
    found = facts.found
    parts = []
    if found.folders:
        parts.append(f"{plural(len(found.folders), 'folder')} with clips inside")
    if found.loose:
        parts.append(f"{plural(found.loose, 'clip')} directly inside")
    return "Found: " + " and ".join(parts) if parts else "No clips found"


def _example(title: str, path: str) -> QFrame:
    return box("well", text(title, "strong"), text(path, "small"), gap=XS)
