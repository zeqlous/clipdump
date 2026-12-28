"""The summary of Storage optimization: the next step with its button, the four steps, three
numbers and the library. Nothing is scanned from here unless a button says so."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame

from clipdump.core.journey import Journey, Next, StepState
from clipdump.core.overview import FileState, LibraryOverview
from clipdump.core.presets import get_preset
from clipdump.core.stats import savings_of
from clipdump.core.units import format_size
from clipdump.gui import dialogs
from clipdump.gui.controls import (
    Badge,
    ElidedText,
    Item,
    Tile,
    button,
    card,
    clear_layout,
    column,
    holder,
    row,
    rule,
    text,
    tiles,
)
from clipdump.gui.pages.base import Page
from clipdump.gui.pages.compress import QUALITIES
from clipdump.gui.session import Session
from clipdump.gui.steps import NAMES, Step, free_up_words, game_folders, is_next, state_of
from clipdump.gui.theme import XS, L, M, S
from clipdump.gui.words import moment, plural, size


@dataclass(frozen=True, slots=True)
class NextStep:
    title: str
    detail: str
    action: str  # the button's words
    scan_first: bool = False  # offer "Scan again first"


def next_step(journey: Journey, overview: LibraryOverview | None, out: str) -> NextStep:
    """What the big card says."""
    match journey.next:
        case Next.ADD_CLIPS:
            return NextStep(
                "Add your clips",
                "Say where your recordings are. Nothing is changed or scanned until you ask.",
                "Add clips",
            )
        case Next.LIBRARY_MISSING:
            return NextStep(
                "Your library's drive is not there",
                f"Connect the drive with {out}, or choose another folder.",
                "Manage folders",
            )
        case Next.UPDATE:
            return NextStep(
                "Update your library first",
                "It comes from an older version, or moving its copies was interrupted. Nothing "
                "can be compressed or replaced until this is done.",
                "Show what to do",
            )
        case Next.REVIEW:
            why = (
                "The folders changed since the last scan."
                if journey.review.outdated
                else "A scan shows where your clips stand, game by game."
            )
            return NextStep(
                "Review your library",
                f"{why} Scanning only reads your files, and can take a few minutes for a large "
                "library.",
                "Scan my clips",
            )
        case Next.COMPRESS:
            return _compress_step(journey, overview)
        case Next.FREE_UP:
            return NextStep(
                "Free up space",
                free_up_words(journey.free.ready, journey.free.ready_bytes),
                "Go to Free up space",
                scan_first=True,
            )
        case Next.ALL_DONE:
            return NextStep(
                "All done",
                "Everything that could be compressed has been tried. New recordings? Scan again.",
                "Scan again",
            )


def _compress_step(journey: Journey, overview: LibraryOverview | None) -> NextStep:
    to_do, failed = journey.compress.to_do, journey.compress.failed
    if not to_do:
        return NextStep(
            "Try the clips with problems again",
            f"{plural(failed, 'clip')} could not be compressed last time. Your originals are not "
            "changed.",
            "Go to Compress",
            scan_first=True,
        )
    files = overview.files if overview is not None else ()
    todo = [f for f in files if f.state is FileState.TO_DO]
    games = len({f.video.game.casefold() for f in todo})
    saving = sum(f.estimated_saving for f in todo)
    begun = any(f.state in (FileState.COMPRESSED, FileState.REPLACED) for f in files)
    verb = "clip is" if to_do == 1 else "clips are"
    detail = f"{to_do:,} {verb} not compressed yet, in {plural(games, 'game')}."
    if saving:
        detail += f" That could save about {format_size(saving)} (estimate)."
    return NextStep(
        "Compress the rest of your library" if begun else "Compress your library",
        f"{detail} Your originals are not changed.",
        "Go to Compress",
        scan_first=True,
    )


def step_detail(
    journey: Journey, step: Step, overview: LibraryOverview | None, folders: list[str]
) -> str:
    """The line of one step in "Your library, step by step"."""
    match step:
        case Step.ADD:
            add = journey.add
            if add.missing:
                return f"{game_folders([str(p) for p in add.missing])} cannot be found."
            if not folders:
                return "No folders yet."
            return f"{plural(add.games, 'game')} from {game_folders(folders)}"
        case Step.REVIEW:
            review = journey.review
            if review.outdated:
                return "The folders changed since the last scan."
            if overview is None or review.scanned_at is None:
                return "Not scanned yet."
            total = sum(f.video.size_bytes for f in overview.files)
            checks = (
                f"{plural(review.checks, 'thing')} to check." if review.checks else
                "Nothing to check."
            )  # fmt: skip
            return f"{plural(len(overview.files), 'clip')}, {size(total)}. {checks}"
        case Step.COMPRESS:
            if overview is None:
                return "Not started."
            done = sum(
                f.state in (FileState.COMPRESSED, FileState.REPLACED) for f in overview.files
            )
            left = len(overview.files) - done - journey.compress.to_do - journey.compress.failed
            parts = [f"{plural(done, 'clip')} done", f"{journey.compress.to_do:,} to do"]
            if journey.compress.failed:
                parts.append(plural(journey.compress.failed, "problem"))
            if left:
                parts.append(f"{left:,} left as they are")
            return ", ".join(parts)
        case Step.FREE:
            return _free_detail(journey)


def _free_detail(journey: Journey) -> str:
    free = journey.free
    parts = []
    if free.replaced:
        parts.append(f"{plural(free.replaced, 'original')} replaced.")
    elif free.state is StepState.NOT_STARTED:
        parts.append("Optional.")
    if free.held_bytes:
        parts.append(f"{format_size(free.held_bytes)} held, not free yet.")
    if free.ready:
        have = "original" if free.ready == 1 else "originals"
        parts.append(f"{free.ready:,} {have} can be replaced by their copies.")
    return " ".join(parts)


LINKS = {Step.ADD: "Add more", Step.REVIEW: "Review", Step.COMPRESS: "Go on", Step.FREE: "Look"}


class StartPage(Page):
    title = "Summary"
    scan_wanted = Signal()  # a button that says "scan" was pressed
    update_wanted = Signal()  # the library has to be updated, or a move finished

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.content = column(gap=L)
        self.compose(
            self.title,
            "Where your library stands and what comes next. Nothing is scanned or changed until "
            "you ask.",
            self.content,
            None,
            gap=L,
        )
        session.steps_changed.connect(self._rebuild)
        session.overview_changed.connect(self._rebuild)
        session.folders_changed.connect(self._rebuild)
        self._rebuild()

    def refresh(self) -> None:
        self._rebuild()

    def _rebuild(self) -> None:
        clear_layout(self.content)
        steps = self.session.steps
        if steps is None:
            self.content.addWidget(text("Looking at your library...", tone="text2"))
            return
        journey = steps.journey
        overview = self.session.overview if journey.review.scanned_at is not None else None
        out = self.session.out_dir
        self.content.addWidget(self._next_card(journey, overview))
        if journey.review.checks:
            words = f"{plural(journey.review.checks, 'thing')} to check in step 2."
            self.content.addLayout(
                row(
                    text(f"{words} They do not hold up the rest.", "small", wrap=True),
                    button("Look", lambda: self.step_wanted.emit(Step.REVIEW), kind="link"),
                    None,
                )
            )
        self.content.addWidget(text("Your library, step by step", "section"))
        self.content.addWidget(self._steps_card(journey, overview))
        if overview is not None:
            self.content.addWidget(holder(tiles(*self._numbers(journey, overview))))
        if out is not None and self.session.ready:
            self.content.addLayout(
                row(
                    text("Your library", "strong"),
                    (ElidedText(str(out), tone="text2"), 1),
                    button("Open", lambda: dialogs.open_folder(out), kind="link"),
                    button("Manage folders", lambda: self.step_wanted.emit(None), kind="link"),
                    gap=M,
                )
            )

    def _next_card(self, journey: Journey, overview: LibraryOverview | None) -> QFrame:
        said = next_step(journey, overview, str(self.session.out_dir))
        go = button(said.action, self._press(journey.next), kind="primary")
        actions: list[Item] = [go]
        if said.scan_first:
            actions.append(button("Scan again first", self.scan_wanted.emit))
        scanned = journey.review.scanned_at
        if scanned is not None:
            actions.append(text(f"Last scan: {moment(scanned)}", "small"))
        return card(
            text("Next step", "small", "accent"),
            text(said.title, "title", wrap=True),
            text(said.detail, tone="text2", wrap=True),
            row(*actions, None, gap=M),
            gap=S,
        )

    def _press(self, following: Next) -> Callable[[], object]:
        """What the card's button does."""
        if following in (Next.REVIEW, Next.ALL_DONE):
            return self.scan_wanted.emit
        if following is Next.UPDATE:
            return self.update_wanted.emit
        step = {
            Next.ADD_CLIPS: Step.ADD,
            Next.COMPRESS: Step.COMPRESS,
            Next.FREE_UP: Step.FREE,
            Next.LIBRARY_MISSING: None,  # the Manage folders page
        }[following]
        return lambda: self.step_wanted.emit(step)

    def _steps_card(self, journey: Journey, overview: LibraryOverview | None) -> QFrame:
        folders = [str(s.path) for s in self.session.layout.sources]
        items: list[Item] = []
        for step in Step:
            badge = Badge(int(step))
            done = state_of(journey, step) is StepState.DONE
            warn = state_of(journey, step) is StepState.NEEDS_YOU
            badge.show_look(
                "warn" if warn else "done" if done else "next" if is_next(journey, step) else "idle"
            )
            words = column(
                text(NAMES[step], "strong"),
                text(step_detail(journey, step, overview, folders), "small", wrap=True),
                gap=XS,
            )
            link = button(LINKS[step], lambda s=step: self.step_wanted.emit(s), kind="link")
            if items:
                items.append(rule())
            items.append(holder(row(badge, (words, 1), link, gap=M)))
        return card(*items, gap=S)

    def _numbers(self, journey: Journey, overview: LibraryOverview) -> list[Tile]:
        done = savings_of(overview.files)
        saved = Tile("Saved by the copies so far")
        saved.show_value(
            size(done.saved),
            f"{size(done.original_bytes)} of originals became {size(done.copy_bytes)} of copies",
        )
        freed = Tile("Already free on your disk", "grows in step 4, when originals are deleted")
        freed.show_value(size(max(journey.free.freed_bytes, 0)))
        can = Tile("Can still save (estimate)")
        quality = QUALITIES[get_preset(self.session.preset_name).name][0]
        can.show_value(size(done.can_save), f"{plural(done.to_do, 'clip')} at quality {quality}")
        return [saved, freed, can]
