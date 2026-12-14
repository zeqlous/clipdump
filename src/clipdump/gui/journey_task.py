"""Reads what the four steps need in the background (folders on disk, quarantine records), so
the sidebar never holds up the window, even with a drive that is slow to answer."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from clipdump.core.cancel import CancelToken
from clipdump.core.journey import Journey, journey
from clipdump.core.overview import LibraryOverview
from clipdump.core.quarantine import load_entries
from clipdump.core.sources import Layout
from clipdump.core.suggest import suggestions
from clipdump.gui.tasks import Report


@dataclass(frozen=True, slots=True)
class Steps:
    journey: Journey
    matches: tuple[tuple[str, ...], ...]  # folder names of games that look like one


def read_steps(
    out: Path | None,
    layout: Layout,
    overview: LibraryOverview | None,
    scanned_before: bool,
    _token: CancelToken,
    _report: Report,
) -> Steps:
    entries = []
    if out is not None:
        try:
            entries = load_entries(out)
        except Exception:  # the Free up space page says what is wrong with them
            entries = []
    found = journey(layout, overview, entries, scanned_before=scanned_before)
    matches: tuple[tuple[str, ...], ...] = ()
    if found.review.similar:
        matches = tuple(tuple(f.name for f in s.folders) for s in suggestions(layout) if s.likely)
    return Steps(found, matches)
