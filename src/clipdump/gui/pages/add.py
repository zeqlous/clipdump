"""Add clips (step 1): say where the recordings are. At the first start it also asks where the
compressed copies should go, with a suggestion and the room they need. It only adds; changing the
list later is done on the Manage folders page, which opens from here."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame

from clipdump.core.lock import LockError
from clipdump.core.setup import (
    SpaceEstimate,
    check_output,
    estimate_space,
    finish,
    no_output_yet,
    suggest_output,
)
from clipdump.core.sources import Layout, Source, SourcesError, check_folder
from clipdump.core.units import format_size
from clipdump.gui import dialogs
from clipdump.gui.controls import (
    ElidedText,
    Item,
    box,
    button,
    card,
    column,
    notice,
    row,
    text,
)
from clipdump.gui.pages.base import ActionBar, NextCard
from clipdump.gui.pages.folder_base import Ask, FolderPage, games_text, library_missing
from clipdump.gui.session import Session
from clipdump.gui.steps import NAMES, Step, following
from clipdump.gui.theme import XL, XS, L, M, S
from clipdump.gui.words import plural

SETUP_PURPOSE = (
    "Two choices and you are ready. Your clips are only read, unless you later choose to replace "
    "them."
)
PURPOSE = "Where your recordings are. Adding a folder changes nothing in it."


@dataclass(slots=True)
class Setup:
    """The choices of the first start, before anything is saved."""

    layout: Layout = field(default_factory=no_output_yet)
    out_dir: Path | None = None
    suggested: bool = False  # `out_dir` is ours, not the user's: it follows the folders
    known: bool = False  # `out_dir` was used with clipdump before
    notes: tuple[str, ...] = ()


class AddClipsPage(FolderPage):
    title = NAMES[Step.ADD]
    step = Step.ADD
    setup_done = Signal()  # the user asked for the first scan

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.setup: Setup | None = None
        self.space: tuple[object, SpaceEstimate] | None = None  # (what it is for, estimate)
        self._wanted_space: object = None
        self.next_card = NextCard()
        self.scan_button = button("Scan my clips", self._go_on, kind="primary")
        self.bar = ActionBar(self.scan_button)
        self.compose(
            self.title,
            PURPOSE,
            self.status,
            self.content,
            self.next_card,
            None,
            bar=self.bar,
        )
        session.folders_changed.connect(self._folders_changed)
        session.overview_changed.connect(self._rebuild)
        session.steps_changed.connect(self._show_next)
        self._folders_changed()

    @property
    def asks_before_removing(self) -> bool:
        return self.setup is None  # nothing is saved yet during the first start

    @property
    def layout_shown(self) -> Layout:
        return self.setup.layout if self.setup is not None else self.session.layout

    def add(self, folder: Path) -> None:
        setup = self.setup
        if setup is not None and setup.suggested:
            try:
                check_folder(setup.layout.out_dir, folder)
            except SourcesError:  # a suggestion must not stand in the way of a folder
                setup.layout = replace(setup.layout, out_dir=no_output_yet().out_dir)
                setup.out_dir, setup.suggested = None, False
        super().add(folder)

    def _folders_changed(self) -> None:
        session = self.session
        if session.ready or session.layout_error is not None or library_missing(session):
            self.setup = None
        elif self.setup is None:
            self.setup = Setup()
            if session.out_dir is not None:
                self._use_output(session.out_dir)
        self._rebuild()

    def _build(self) -> None:
        if self.setup is not None:
            self.purpose_label.setText(SETUP_PURPOSE)
            self._build_setup(self.setup)
        else:
            self.purpose_label.setText(PURPOSE)
            self._build_added()
        self._show_next()

    # --- First start ---

    def _build_setup(self, setup: Setup) -> None:
        chosen: list[Item] = []
        for source in setup.layout.sources:
            remove = button("Remove", lambda path=source.path: self.remove_source(path))
            chosen.append(self._folder_well(source, remove))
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
                button("Add a folder...", self.add_folder, kind="" if chosen else "primary"),
                text(self._together() or "You can add more at any time, in any order.", "small",
                     wrap=True),
                gap=L,
            ),
            margin=XL,
        )  # fmt: skip
        self._add_all(first, self._library_card(setup))

    def _library_card(self, setup: Setup) -> QFrame:
        out = setup.out_dir
        if out is None:
            words = column(text("Suggested once you add a folder", tone="text2"), gap=XS)
        else:
            why = "Chosen by you"
            if setup.suggested:
                why = (
                    "Suggested: a folder you used before"
                    if setup.known
                    else "Suggested: a new folder on the same drive as your clips"
                )
            words = column(ElidedText(str(out), "strong"), text(why, "small"), gap=XS)
        change = button("Change..." if out else "Choose...", self.choose_output)
        items: list[Item] = [
            text("2.  Your clipdump library", "section"),
            text(
                "Compressed copies go here, with one folder per game. Everything clipdump makes "
                "stays in this one place.",
                tone="text2",
                wrap=True,
            ),
            XS,
            box("well", (words, 1), change, margin=M, horizontal=True),
            *[text(note, "small", "warn", wrap=True) for note in setup.notes],
        ]
        if out is not None and setup.layout.sources:
            items += self._space_lines(setup)
        return card(*items, margin=XL)

    def _space_lines(self, setup: Setup) -> list[Item]:
        out, layout = setup.out_dir, setup.layout
        assert out is not None
        key = (out, layout.sources)
        if self.space is None or self.space[0] != key:
            if self._wanted_space != key:
                self._wanted_space = key
                self.lookup(
                    lambda _t, _r: (key, estimate_space(out, layout)),
                    self._space_read,
                    on_failed=lambda _exc: None,  # only costs the estimate
                )
            return [text("Working out how much room the copies need...", "small")]
        estimate = self.space[1]
        need = ("up to " if estimate.at_most else "about ") + format_size(estimate.needed)
        free = "unknown" if estimate.free is None else format_size(estimate.free)
        line: list[Item] = [
            text(f"Free on {out.drive or out.anchor}  {free}"),
            L,
            text(f"The copies need {need}"),
            L,
        ]
        if estimate.short:
            line.append(text("May not be enough", tone="warn"))
        elif estimate.free is not None:
            line.append(text("Enough space", tone="good"))
        return [
            row(*line, None),
            text(
                "Your originals stay until you replace them in step 4, so for a while both need "
                "space.",
                "small",
                wrap=True,
            ),
        ]

    def _space_read(self, result: object) -> None:
        key, estimate = result  # type: ignore[misc]
        self.space = (key, estimate)
        if self.setup is not None and key == self._wanted_space:
            self._rebuild(read=False)

    def _save(self, layout: Layout, *, ask: Ask = "moves", action: str = "") -> None:
        setup = self.setup
        if setup is None:
            super()._save(layout, ask=ask, action=action)
            return
        setup.layout = layout
        if not layout.sources and setup.suggested:
            self.setup = Setup()
        elif layout.sources and (setup.suggested or setup.out_dir is None):
            self._suggest(setup)
        self._rebuild()

    def _suggest(self, setup: Setup) -> None:
        setup.out_dir, setup.notes, setup.suggested, setup.known = None, (), False, False
        try:
            out = suggest_output([s.path for s in setup.layout.sources])
            found = check_output(out, setup.layout)
        except (SourcesError, OSError):
            return  # the user chooses one
        if found.layout.needs_update:
            setup.notes = (f"{out} was made by an older version. Choose it yourself to update it.",)
            return
        setup.layout, setup.out_dir = found.layout, found.layout.out_dir
        setup.suggested, setup.known, setup.notes = True, found.known, found.notes

    def choose_output(self) -> None:
        start = self.setup.out_dir if self.setup is not None else None
        folder = dialogs.ask_folder(self, "Choose a folder for compressed copies", start)
        if folder is not None:
            self._use_output(folder)

    def _use_output(self, folder: Path) -> None:
        setup = self.setup
        if setup is None:
            return
        try:
            found = check_output(folder, self.layout_shown)
        except SourcesError as exc:
            self.show_error(exc)
            return
        if found.layout.needs_update:
            # It has to be updated before anything else, so it becomes the library now.
            self.session.set_out_dir(found.layout.out_dir)
            self.offer_update()
            return
        setup.layout, setup.out_dir = found.layout, found.layout.out_dir
        setup.suggested, setup.known, setup.notes = False, found.known, found.notes
        self._rebuild()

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

    # --- Once set up: only adding ---

    def _build_added(self) -> None:
        session = self.session
        folders = lambda: self.step_wanted.emit(None)  # noqa: E731
        if library_missing(session) or session.layout_error or session.layout.needs_update:
            why = "Your library needs a look before folders can be added."
            go = button("Manage folders", folders)
            self._add_all(notice("Look at this first", text(why, wrap=True), row(go, None)))
            return
        wells = [self._folder_well(source) for source in session.layout.sources]
        together = self._together()
        items: list[Item] = [
            text("Your folders", "section"),
            *wells,
            XS,
            row(
                button("Add a folder...", self.add_folder),
                button(
                    "Manage folders",
                    folders,
                    tip="Remove or rename folders, merge games, change where the copies go",
                ),
                None,
                gap=L,
            ),
        ]
        if together:
            items.append(text(together, "small", wrap=True))
        self._add_all(card(*items, margin=XL))

    def _folder_well(self, source: Source, *actions: Item) -> QFrame:
        facts = self.facts.get(source.path)
        if not source.path.is_dir():
            detail = text("Not there now. Is its drive connected?", "small", "warn")
        elif facts is None:
            detail = text("Looking inside...", "small")
        else:
            amount = (
                self.amount_text(source, facts) if self.setup is None else games_text(source, facts)
            )
            kind = "Game" if source.kind.value == "game" else "Collection"
            detail = text(f"{kind}: {amount}", "small")
        inner = column(ElidedText(str(source.path), "strong"), detail, gap=XS)
        if facts is not None and facts.other_drive:
            inner.addWidget(
                text(
                    "On another drive than your library: these clips can be compressed, but "
                    "their originals cannot be replaced.",
                    "small",
                    "warn",
                    wrap=True,
                )
            )
        return box("well", (inner, 1), *actions, margin=M, gap=S, horizontal=True)

    def _together(self) -> str:
        """Said when several folders hold clips of the same game."""
        shared = {g.name.casefold() for f in self.facts.values() for g in f.games if g.joins}
        if not shared:
            return ""
        verb, their = ("is", "Its") if len(shared) == 1 else ("are", "Their")
        games = plural(len(shared), "game")
        return f"{games} {verb} in more than one folder. {their} clips are kept together."

    # --- What comes next ---

    def _show_next(self) -> None:
        steps = self.session.steps
        found = None
        if self.setup is None and steps is not None:
            found = following(steps.journey, Step.ADD)
        self.next_card.show_card(found)
        self._update_bar()

    def _set_busy(self) -> None:
        super()._set_busy()
        self._update_bar()

    def _update_bar(self) -> None:
        setup = self.setup
        if setup is not None:
            ready = bool(setup.layout.sources) and setup.out_dir is not None
            self.scan_button.setText("Scan my clips")
            self.scan_button.setEnabled(ready and not self.busy)
            if not setup.layout.sources:
                self.bar.say("Add a folder to continue")
            elif setup.out_dir is None:
                self.bar.say("Choose where compressed copies should go")
            else:
                self.bar.say("Ready", "Scanning only reads your clips")
            return
        session = self.session
        scanned = session.overview is not None
        self.scan_button.setText("Go to Review library" if scanned else "Scan my clips")
        self.scan_button.setEnabled(session.ready and not self.busy)
        count = len(session.layout.sources)
        said = f"{plural(count, 'folder')} added" if count else "No folders yet"
        self.bar.say(said, "" if scanned else "Scanning only reads your clips")

    def _go_on(self) -> None:
        if self.setup is not None:
            self.finish_setup()
        elif self.session.overview is None:
            self.setup_done.emit()
        else:
            self.step_wanted.emit(Step.REVIEW)


def _example(title: str, path: str) -> QFrame:
    return box("well", text(title, "strong"), text(path, "small"), gap=XS)
