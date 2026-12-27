"""The four steps in words: what the sidebar, Start and the "next" cards say about them. Pure:
the states and numbers come from `core.journey`; what is running right now comes from the page
that runs it."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from clipdump.core.journey import Journey, Next, StepState
from clipdump.core.units import format_size
from clipdump.gui.words import listing, moment, plural


class Step(IntEnum):
    ADD = 1
    REVIEW = 2
    COMPRESS = 3
    FREE = 4


NAMES = {
    Step.ADD: "Add clips",
    Step.REVIEW: "Review library",
    Step.COMPRESS: "Compress",
    Step.FREE: "Free up space",
}


def state_of(journey: Journey, step: Step) -> StepState:
    parts = (journey.add, journey.review, journey.compress, journey.free)
    return parts[step - 1].state


def is_next(journey: Journey, step: Step) -> bool:
    return step == {
        Next.ADD_CLIPS: Step.ADD,
        Next.REVIEW: Step.REVIEW,
        Next.COMPRESS: Step.COMPRESS,
        Next.FREE_UP: Step.FREE,
    }.get(journey.next)


def _checks(journey: Journey) -> str:
    review = journey.review
    if review.similar == review.checks:
        return f"{review.similar:,} {'match' if review.similar == 1 else 'matches'} to check"
    return f"{plural(review.checks, 'thing')} to check"


def status_line(journey: Journey, step: Step) -> tuple[str, str]:
    """The line under a step's name in the sidebar, and its color. Short: it has one line."""
    match step:
        case Step.ADD:
            add = journey.add
            if add.missing:
                return "A folder is missing", "warn"
            if add.state is StepState.NOT_STARTED:
                return "Choose your folders", "text2"
            folders = plural(add.folders, "folder")
            return f"{plural(add.games, 'game')} in {folders}", "text2"
        case Step.REVIEW:
            review = journey.review
            if review.outdated:
                return "Folders changed", "text2"
            if review.scanned_at is None:
                return "Not scanned yet", "text2"
            if review.checks:
                return _checks(journey), "warn"
            return f"Scanned {moment(review.scanned_at).split(' at ')[0]}", "text2"
        case Step.COMPRESS:
            compress = journey.compress
            if compress.failed:
                return plural(compress.failed, "problem"), "warn"
            if compress.to_do:
                return f"{plural(compress.to_do, 'clip')} to do", "text2"
            done = compress.state is StepState.DONE
            return ("Done for now" if done else "Not started"), "text2"
        case Step.FREE:
            free = journey.free
            if free.state is StepState.NEEDS_YOU:
                return f"{format_size(free.held_bytes)} not free yet", "warn"
            if free.state is StepState.IN_PROGRESS:
                total = free.replaced + free.ready
                return f"{free.replaced:,} of {total:,} replaced", "text2"
            if free.ready:
                return f"{format_size(free.ready_bytes)} ready to free", "text2"
            if free.freed_bytes > 0:
                return f"{format_size(free.freed_bytes)} freed", "text2"
            if free.replaced:
                return f"{free.replaced:,} replaced", "text2"
            return "Not started", "text2"


def next_line(journey: Journey) -> str:
    """What comes next for the library, in one line for Home."""
    match journey.next:
        case Next.ADD_CLIPS:
            return "Not set up yet: say where your clips are"
        case Next.LIBRARY_MISSING:
            return "Your library's drive is not there"
        case Next.UPDATE:
            return "Your library has to be updated first"
        case Next.REVIEW:
            outdated = journey.review.outdated
            return "Folders changed: scan again" if outdated else "Ready for the first scan"
        case Next.COMPRESS:
            if journey.compress.to_do:
                return f"{plural(journey.compress.to_do, 'clip')} to compress"
            return f"{plural(journey.compress.failed, 'clip')} with problems to try again"
        case Next.FREE_UP:
            return f"{format_size(journey.free.ready_bytes)} ready to free up"
        case Next.ALL_DONE:
            return "All done"


@dataclass(frozen=True, slots=True)
class Card:
    """A "what comes next" card: which step it is about, its title and why."""

    step: Step
    title: str
    detail: str


def free_up_words(ready: int, ready_bytes: int) -> str:
    have = "clip has" if ready == 1 else "clips have"
    return (
        f"{ready:,} {have} a checked copy. Replacing the originals frees "
        f"{format_size(ready_bytes)} once the originals are deleted. You choose the games, and "
        "you are asked first. This step is optional."
    )


def following(journey: Journey, step: Step) -> Card | None:
    """The card a step's page shows once that step is finished. None: it is not finished, or
    nothing is left after it."""
    compress, free = journey.compress, journey.free
    if step is Step.ADD:
        if journey.add.state is StepState.DONE and journey.review.scanned_at is None:
            return Card(
                Step.REVIEW,
                "Next: Review library",
                "A scan shows where your clips stand, game by game. It only reads your files.",
            )
        return None
    if journey.review.scanned_at is None:
        return None
    if step is Step.REVIEW and compress.to_do:
        return Card(
            Step.COMPRESS,
            "Next: Compress",
            f"{plural(compress.to_do, 'clip')} not compressed yet. Your originals are not changed.",
        )
    if step in (Step.REVIEW, Step.COMPRESS) and not compress.to_do and free.ready:
        return Card(Step.FREE, "Next: Free up space", free_up_words(free.ready, free.ready_bytes))
    return None


def game_folders(names: list[str]) -> str:
    """`a and b`, or `a, b and 3 more`."""
    if len(names) > 3:
        names = [*names[:2], f"{len(names) - 2} more"]
    return listing(names)
