"""Home: what the app opens on. Two choices of equal weight, Clip editing and Storage
optimization, each with where the user left off. It belongs to neither area, so it is shown
without a sidebar. Nothing is scanned from here."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Signal

from clipdump.core.units import format_time
from clipdump.gui.controls import ElidedText, box, button, card, column, row, set_text, text
from clipdump.gui.pages.base import Page
from clipdump.gui.session import LastClip, Session
from clipdump.gui.sidebar import Area
from clipdump.gui.steps import next_line
from clipdump.gui.theme import XS, L, M
from clipdump.gui.words import moment


def marked_words(clip: LastClip) -> str:
    """Which part of the clip of last time is marked."""
    if clip.mark_in is None and clip.mark_out is None:
        return "The whole clip, nothing marked yet"
    start = "the start" if clip.mark_in is None else format_time(clip.mark_in)
    end = "the end" if clip.mark_out is None else format_time(clip.mark_out)
    return f"Part to keep: {start} to {end}"


class HomePage(Page):
    title = "Home"
    open_wanted = Signal()  # choose a clip to cut
    join_wanted = Signal()
    continue_wanted = Signal()  # the clip of last time
    storage_wanted = Signal()
    settings_wanted = Signal()

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.clip_name = ElidedText("", "strong")
        self.clip_marks = text("", "small", wrap=True)
        self.continue_button = button("Continue", self.continue_wanted.emit)
        self.last_box = box(
            "well",
            text("Last clip", "small"),
            row((column(self.clip_name, self.clip_marks, gap=XS), 1), self.continue_button, gap=M),
            gap=XS,
            margin=M,
        )
        self.clip_work = text("", "strong", "accent", wrap=True)
        clips = card(
            text(Area.CLIPS.value, "title"),
            text("Cut a clip, make it small enough to share, or join several.", wrap=True),
            text("Always makes a new file. Needs no folders and no scan.", "small", wrap=True),
            self.clip_work,
            self.last_box,
            None,
            row(
                button("Open a clip...", self.open_wanted.emit, kind="primary"),
                button("Join clips", self.join_wanted.emit),
                None,
            ),
            gap=M,
            margin=L,
        )

        self.library_line = text("", "strong", wrap=True)
        self.library_note = text("", "small", wrap=True)
        storage = card(
            text(Area.STORAGE.value, "title"),
            text("Make your whole clip library smaller and free up space.", wrap=True),
            text("Nothing is scanned or changed until you ask.", "small", wrap=True),
            box("well", self.library_line, self.library_note, gap=XS, margin=M),
            None,
            row(
                button(f"Open {Area.STORAGE.value}", self.storage_wanted.emit, kind="primary"),
                None,
            ),
            gap=M,
            margin=L,
        )
        self.compose(
            "What do you want to do?",
            "Two separate things. You can switch at any time, and work that is running goes on.",
            row((clips, 1), (storage, 1), gap=L),
            text(
                "You can also drop a clip anywhere on this window to open it.", "small", wrap=True
            ),
            None,
            right=(button("Settings", self.settings_wanted.emit, kind="link"),),
        )
        session.steps_changed.connect(self._show_library)
        session.overview_changed.connect(self._show_library)
        session.clip_job_changed.connect(self._show_clips)
        self._show_library()
        self._show_clips()

    def refresh(self) -> None:
        self._show_library()
        self._show_clips()
        last = self.session.last_clip
        if last is not None:  # in the background: its drive may be asleep, or gone
            path = last.path
            self.lookup(lambda _t, _r: (path, path.is_file()), self._looked)

    def take_focus(self) -> bool:
        """Neither choice is the usual one, so none gets the ring; Tab goes to the first."""
        self.setFocus()
        return True

    def _show_library(self) -> None:
        running, steps = self.session.library_work(), self.session.steps
        if running:
            set_text(self.library_line, "\n".join(running), "accent")
            self.library_note.hide()
            return
        words = next_line(steps.journey) if steps is not None else "Looking at your library..."
        set_text(self.library_line, words, "text")
        scanned = steps.journey.review.scanned_at if steps is not None else None
        self.library_note.setVisible(scanned is not None)
        if scanned is not None:
            self.library_note.setText(f"Last scan: {moment(scanned)}")

    def _show_clips(self) -> None:
        job, last = self.session.clip_job, self.session.last_clip
        self.clip_work.setText(f"Working: {job}")
        self.clip_work.setVisible(bool(job))
        self.last_box.setVisible(last is not None)
        if last is not None and self.clip_name.text() != last.path.name:
            self.clip_name.setText(last.path.name)
            self.continue_button.setEnabled(True)
        if last is not None and self.continue_button.isEnabled():
            self.clip_marks.setText(marked_words(last))

    def _looked(self, found: object) -> None:
        path, there = found  # type: ignore[misc]
        last = self.session.last_clip
        if last is None or last.path != Path(path):
            return
        self.continue_button.setEnabled(there)
        self.clip_marks.setText(
            marked_words(last) if there else "This clip is not there now. Was it moved or deleted?"
        )
