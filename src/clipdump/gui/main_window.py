"""The main window: the sidebar with the pages of one area, and the page that is open.

Two areas (`sidebar.Area`): Storage optimization has the summary, the four steps and the savings;
Clip editing has cutting and joining, and needs no library. Settings belongs to both. "Manage
folders" is not in the sidebar: it is a part of step 1, which stays highlighted while it is open.
Home belongs to neither area and has no sidebar.

Opens on Home, or on the area chosen in Settings; neither scans anything. Ctrl+0 is Home, Ctrl+1 to
Ctrl+4 the steps, Ctrl+5 and Ctrl+6 cutting and joining, Ctrl+7 the savings, Ctrl+8 the settings,
Ctrl+9 the summary, from everywhere. Ctrl+F goes to a page's search field, Esc goes back inside a
page.

Clips dropped on the window (or on the desktop shortcut) open in Clip editing.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import (
    QCloseEvent,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import QApplication, QHBoxLayout, QMainWindow, QStackedWidget, QWidget

from clipdump import __version__
from clipdump.core.journey import StepState
from clipdump.core.paths import VIDEO_EXTENSIONS
from clipdump.gui import dialogs
from clipdump.gui.controls import rule
from clipdump.gui.pages.add import AddClipsPage
from clipdump.gui.pages.base import Page
from clipdump.gui.pages.compress import CompressPage
from clipdump.gui.pages.edit import CUT, JOIN, TITLES, EditPage
from clipdump.gui.pages.folders import FoldersPage
from clipdump.gui.pages.home import HomePage
from clipdump.gui.pages.overview import OverviewPage
from clipdump.gui.pages.quarantine import QuarantinePage
from clipdump.gui.pages.savings import SavingsPage
from clipdump.gui.pages.settings import SettingsPage
from clipdump.gui.pages.start import StartPage
from clipdump.gui.session import Session
from clipdump.gui.sidebar import Area, NavButton, Sidebar, StepButton
from clipdump.gui.steps import Step, is_next, state_of, status_line
from clipdump.gui.theme import XS

LOOK_AGAIN_MS = 300  # a dialog is open: try again after this long


def dropped_clips(event: QDropEvent) -> list[Path]:
    """The clips among the files that are being dragged."""
    files = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
    return [f for f in files if f.suffix.lower() in VIDEO_EXTENSIONS]


class MainWindow(QMainWindow):
    def __init__(self, session: Session | None = None, *, profile: str = "") -> None:
        super().__init__()
        self.session = session or Session()
        name = f"clipdump ({profile})" if profile else "clipdump"
        self.setWindowTitle(name)
        self.setMinimumSize(1080, 720)
        self.resize(1280, 800)
        place = self.session.window_place
        if place is not None:
            self.restoreGeometry(place)
        self.setAcceptDrops(True)

        self.home = HomePage(self.session)
        self.start = StartPage(self.session)
        self.add = AddClipsPage(self.session)
        self.overview = OverviewPage(self.session)
        self.compress = CompressPage(self.session)
        self.free = QuarantinePage(self.session)
        self.edit = EditPage(self.session)
        self.savings = SavingsPage(self.session)
        self.folders = FoldersPage(self.session)
        self.settings = SettingsPage(self.session)
        self.pages: list[Page] = [
            self.home,
            self.start,
            self.add,
            self.overview,
            self.compress,
            self.free,
            self.edit,
            self.savings,
            self.folders,
            self.settings,
        ]
        self.stack = QStackedWidget()
        for page in self.pages:
            self.stack.addWidget(page)
            page.step_wanted.connect(self.go_to)

        self.nav: list[NavButton] = []
        self.steps: dict[Step, StepButton] = {}
        summary = self._entry(NavButton(self.start.title), 9, lambda: self._open(self.start))
        for step_page in (self.add, self.overview, self.compress, self.free):
            step = Step(step_page.step)
            self.steps[step] = StepButton(step)
            self._entry(self.steps[step], int(step), lambda p=step_page: self._open(p))
        self.cut = self._entry(NavButton(TITLES[CUT]), 5, lambda: self.open_editor(CUT))
        self.join = self._entry(NavButton(TITLES[JOIN]), 6, lambda: self.open_editor(JOIN))
        savings = self._entry(NavButton(self.savings.title), 7, lambda: self._open(self.savings))
        settings = self._entry(NavButton(self.settings.title), 8, lambda: self._open(self.settings))
        self._buttons: dict[Page, NavButton] = {
            self.start: summary,
            self.folders: self.steps[Step.ADD],
            self.savings: savings,
            self.settings: settings,
        }
        self.sidebar = Sidebar(
            {
                Area.STORAGE: [summary, XS, *self.steps.values(), XS, rule(), XS, savings],
                Area.CLIPS: [self.cut, self.join],
            },
            settings,
            f"{name} {__version__}",
        )
        self.sidebar.switch_wanted.connect(self.open_area)
        self.sidebar.home_wanted.connect(self.open_home)
        QShortcut(QKeySequence("Ctrl+0"), self).activated.connect(self.open_home)
        # The page each area was left on: switching there and back changes nothing.
        self._last: dict[Area, Page] = {Area.STORAGE: self.start, Area.CLIPS: self.edit}

        self._undo_asked = False  # about an Undo that was cut short
        self._undo_timer = QTimer(self)
        self._undo_timer.setSingleShot(True)
        self._undo_timer.timeout.connect(self._ask_about_undo)

        QShortcut(QKeySequence.StandardKey.Find, self).activated.connect(
            lambda: self.current_page.focus_search()
        )
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self).activated.connect(
            lambda: self.current_page.go_back()
        )
        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.sidebar)
        layout.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self.home.open_wanted.connect(self._choose_clip)
        self.home.join_wanted.connect(lambda: self.open_editor(JOIN))
        self.home.continue_wanted.connect(self._continue_clip)
        self.home.storage_wanted.connect(lambda: self.open_area(Area.STORAGE))
        self.home.settings_wanted.connect(lambda: self.show_page(SettingsPage))
        self.overview.edit_wanted.connect(self.edit_clip)
        self.add.setup_done.connect(self._scan)
        self.start.scan_wanted.connect(self._scan)
        self.start.update_wanted.connect(self._update_library)
        self.overview.compress_wanted.connect(lambda: self.show_page(CompressPage))
        self.compress.overview_wanted.connect(lambda: self.show_page(OverviewPage))
        self.compress.replace_wanted.connect(lambda: self.show_page(QuarantinePage))
        self.overview.folders_wanted.connect(lambda: self.show_page(FoldersPage))
        self.overview.matches_wanted.connect(self._check_matches)
        session = self.session
        session.steps_changed.connect(self._show_steps)
        session.steps_changed.connect(self._show_work)
        session.clip_job_changed.connect(self._show_work)
        session.folders_changed.connect(session.update_steps)
        session.overview_changed.connect(session.update_steps)
        session.library_changed.connect(session.update_steps)
        self._show_steps()
        first: dict[str, Page] = {"storage": self.start, "clips": self.edit}
        self._open(first.get(session.opens_with, self.home))

    def _entry(self, button: NavButton, number: int, press: Callable[[], None]) -> NavButton:
        """An entry of the sidebar, and its Ctrl number."""
        keys = f"Ctrl+{number}"
        self.nav.append(button)
        button.setToolTip(keys)
        button.clicked.connect(lambda: press())
        QShortcut(QKeySequence(keys), self).activated.connect(press)
        return button

    def _show_steps(self) -> None:
        steps, running = self.session.steps, self.session.running
        for step, widget in self.steps.items():
            if step in running:
                widget.show_status(running[step], "text2", "running")
                continue
            if steps is None:
                widget.show_status("", "text2", "idle")
                continue
            journey = steps.journey
            words, tone = status_line(journey, step)
            state = state_of(journey, step)
            if state is StepState.NEEDS_YOU:
                look = "warn"
            elif state is StepState.DONE:
                look = "done"
            else:
                look = "next" if is_next(journey, step) else "idle"
            widget.show_status(words, tone, look)

    def _show_work(self) -> None:
        """What runs in the area that is not shown."""
        if self.sidebar.area is Area.CLIPS:
            running = self.session.library_work()
        else:
            job = self.session.clip_job
            running = [f"{Area.CLIPS.value}: {job}"] if job else []
        self.sidebar.show_work("\n".join(running))

    # --- Going somewhere ---

    def go_to(self, step: object) -> None:
        """Open a step's page; None: the Manage folders page."""
        kinds: dict[object, type[Page]] = {
            Step.ADD: AddClipsPage,
            Step.REVIEW: OverviewPage,
            Step.COMPRESS: CompressPage,
            Step.FREE: QuarantinePage,
            None: FoldersPage,
        }
        self.show_page(kinds[step])

    def open_home(self) -> None:
        self._open(self.home)

    def open_area(self, area: Area) -> None:
        self._open(self._last[area])

    def open_editor(self, view: str) -> None:
        """Clip editing: `CUT` or `JOIN`."""
        self.edit.show_view(view)
        self._open(self.edit)

    # --- Clips to edit ---

    def _choose_clip(self) -> None:
        if self.edit.choose_clip():
            self.open_editor(CUT)

    def _continue_clip(self) -> None:
        self.edit.continue_last()
        self.open_editor(CUT)

    def edit_clip(self, clip: Path) -> None:
        self.edit.open_clip(clip)
        self.open_editor(CUT)

    def open_clips(self, clips: Sequence[Path]) -> None:
        """Clips that were dropped, or given at the start: one is opened to cut; several, or any
        while Join clips is open, are added to the clips to join."""
        if not clips:
            return
        if QApplication.activeModalWidget() is not None:  # never change the page under a question
            QTimer.singleShot(LOOK_AGAIN_MS, self, lambda: self.open_clips(clips))
            return
        joining = self.current_page is self.edit and self.edit.view == JOIN
        if len(clips) == 1 and not joining:
            self.edit_clip(clips[0])
            return
        self.open_editor(JOIN)
        for clip in clips:
            self.edit.add_clip(clip)

    def started_again(self, clips: Sequence[Path]) -> None:
        """The app was started while this window is open (`gui/single.py`)."""
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        front = QApplication.activeModalWidget() or self
        front.raise_()
        front.activateWindow()
        self.open_clips(clips)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        self._take_drag(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        self._take_drag(event)

    def dropEvent(self, event: QDropEvent) -> None:
        clips = dropped_clips(event)
        if self._take_drag(event):
            self.open_clips(clips)

    def _take_drag(self, event: QDropEvent) -> bool:
        """Always as a copy. Explorer proposes a move for files on the same drive, and may delete
        the file it came from once a program says it moved it (invariant 1)."""
        can_copy = bool(event.possibleActions() & Qt.DropAction.CopyAction)
        busy = QApplication.activeModalWidget() is not None
        if not can_copy or busy or not dropped_clips(event):
            event.ignore()
            return False
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        return True

    # --- Work the pages ask for ---

    def _scan(self) -> None:
        """A button that says "scan" was pressed."""
        self.show_page(OverviewPage)
        self.overview.scan()

    def _update_library(self) -> None:
        """An output folder made by an older version, or a move that was cut short."""
        self.show_page(FoldersPage)
        self.folders.offer_update()

    def _ask_about_undo(self) -> None:
        """An Undo that was cut short: asked once, when Storage optimization is first opened. Not
        before: it is no concern of someone who only wants to cut a clip."""
        if self.current_page is self.home or self.sidebar.area is not Area.STORAGE:
            return  # left again already: asked the next time
        if QApplication.activeModalWidget() is not None:
            self._undo_timer.start(LOOK_AGAIN_MS)
            return
        self._undo_asked = True
        self.overview.ticked.offer_unfinished()

    def _check_matches(self) -> None:
        self.show_page(FoldersPage)
        self.folders.check_matches()

    @property
    def current_page(self) -> Page:
        return self.pages[self.stack.currentIndex()]

    def page(self, kind: type[Page]) -> Page:
        return next(p for p in self.pages if isinstance(p, kind))

    def show_page(self, kind: type[Page]) -> None:
        self._open(self.page(kind))

    def _show(self, index: int) -> None:
        self._open(self.pages[index])

    def _button_of(self, page: Page) -> NavButton:
        """The entry that is highlighted while `page` is open (Home has none)."""
        if page is self.edit:
            return self.cut if self.edit.view == CUT else self.join
        return self._buttons[page] if page in self._buttons else self.steps[Step(page.step)]

    def _open(self, page: Page) -> None:
        if page not in (self.settings, self.home):  # these belong to both: the area stays
            area = Area.CLIPS if page is self.edit else Area.STORAGE
            self._last[area] = page
            self.sidebar.show_area(area)
            self._show_work()
            if area is Area.STORAGE and not self._undo_asked:
                self._undo_timer.start(0)  # once the page is on screen
        self.sidebar.setVisible(page is not self.home)
        button = self._button_of(page) if page is not self.home else None
        if button is not None:
            button.setChecked(True)
        self.stack.setCurrentWidget(page)
        page.refresh()
        if not page.take_focus() and button is not None:
            button.setFocus()
        self.session.update_steps()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Closing while work runs asks first, and then cancels it: ffmpeg is stopped and partial
        files are removed, exactly as for a Cancel button press."""
        running = self.session.library_work()
        if self.session.clip_job:
            running.append(f"{Area.CLIPS.value}: {self.session.clip_job}")
        if running and not dialogs.ask_close(self, running):
            event.ignore()
            return
        self.session.set_window_place(self.saveGeometry())
        for page in self.pages:
            page.shutdown()
        self.session.shutdown()
        event.accept()
