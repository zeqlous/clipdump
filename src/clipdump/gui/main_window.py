"""The main window: the sidebar with the pages, and the page that is open.

Opens on the start screen, which scans nothing. The four steps come first in the sidebar, then
the tools, then the configuration. Ctrl+0 is Start, Ctrl+1 to Ctrl+4 the steps, Ctrl+5 to Ctrl+8
the other pages, Ctrl+F goes to a page's search field, Esc goes back inside a page.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QHBoxLayout,
    QMainWindow,
    QStackedWidget,
    QWidget,
)

from clipdump import __version__
from clipdump.core.journey import StepState
from clipdump.gui.controls import Item, box, rule, text
from clipdump.gui.pages.add import AddClipsPage
from clipdump.gui.pages.base import Page
from clipdump.gui.pages.compress import CompressPage
from clipdump.gui.pages.edit import EditPage
from clipdump.gui.pages.folders import FoldersPage
from clipdump.gui.pages.overview import OverviewPage
from clipdump.gui.pages.quarantine import QuarantinePage
from clipdump.gui.pages.savings import SavingsPage
from clipdump.gui.pages.settings import SettingsPage
from clipdump.gui.pages.start import StartPage
from clipdump.gui.session import Session
from clipdump.gui.sidebar import NavButton, StepButton
from clipdump.gui.steps import Step, is_next, state_of, status_line
from clipdump.gui.theme import XL, XS, L, M

SIDEBAR = 232


class MainWindow(QMainWindow):
    def __init__(self, session: Session | None = None) -> None:
        super().__init__()
        self.session = session or Session()
        self.setWindowTitle("clipdump")
        self.setMinimumSize(1080, 720)
        self.resize(1280, 800)

        self.start = StartPage(self.session)
        self.add = AddClipsPage(self.session)
        self.overview = OverviewPage(self.session)
        self.compress = CompressPage(self.session)
        self.free = QuarantinePage(self.session)
        self.folders = FoldersPage(self.session)
        self.pages: list[Page] = [  # in the order of the sidebar: the index is the Ctrl number
            self.start,
            self.add,
            self.overview,
            self.compress,
            self.free,
            EditPage(self.session),
            SavingsPage(self.session),
            self.folders,
            SettingsPage(self.session),
        ]
        self.stack = QStackedWidget()
        self.nav: list[NavButton] = []
        self.steps: dict[Step, StepButton] = {}
        self._group = QButtonGroup(self)
        for index, page in enumerate(self.pages):
            self.stack.addWidget(page)
            widget = self._nav_button(page, index)
            widget.setToolTip(f"Ctrl+{index}")
            shortcut = QShortcut(QKeySequence(f"Ctrl+{index}"), self)
            shortcut.activated.connect(lambda i=index: self._show(i))
            page.step_wanted.connect(self.go_to)
        self._group.idClicked.connect(self._show)
        QShortcut(QKeySequence.StandardKey.Find, self).activated.connect(
            lambda: self.current_page.focus_search()
        )
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self).activated.connect(
            lambda: self.current_page.go_back()
        )

        start, *rest = self.nav
        main, config = rest[:6], rest[6:]
        items: list[Item] = [text("clipdump", "section"), L, start, M, *main[:4]]
        items += [XS, rule(), XS, *main[4:], None, rule(), XS]
        items += [*config, text(f"Version {__version__}", "small")]
        self.sidebar = box("sidebar", *items, gap=XS, margin=(L, XL, L, L))
        self.sidebar.setFixedWidth(SIDEBAR)
        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.sidebar)
        layout.addWidget(self.stack, 1)
        self.setCentralWidget(central)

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
        session.folders_changed.connect(session.update_steps)
        session.overview_changed.connect(session.update_steps)
        session.library_changed.connect(session.update_steps)
        self._show_steps()
        self.show_page(StartPage)

    def _nav_button(self, page: Page, index: int) -> NavButton:
        if page.step:
            step = Step(page.step)
            widget: NavButton = StepButton(step)
            self.steps[step] = widget
        else:
            widget = NavButton(page.title)
        self.nav.append(widget)
        self._group.addButton(widget, index)
        return widget

    def _show_steps(self) -> None:
        steps, running = self.session.steps, self.session.running
        for step, widget in self.steps.items():
            if step in running:
                widget.show_status(running[step], "text2", "next")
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

    def go_to(self, step: object) -> None:
        """Open a step's page; None: the Folders page."""
        kinds: dict[object, type[Page]] = {
            Step.ADD: AddClipsPage,
            Step.REVIEW: OverviewPage,
            Step.COMPRESS: CompressPage,
            Step.FREE: QuarantinePage,
            None: FoldersPage,
        }
        self.show_page(kinds[step])

    def _scan(self) -> None:
        """A button that says "scan" was pressed."""
        self.show_page(OverviewPage)
        self.overview.scan()

    def _update_library(self) -> None:
        """An output folder made by an older version, or a move that was cut short."""
        self.show_page(FoldersPage)
        self.folders.offer_update()

    def offer_unfinished_undo(self) -> None:
        """Asked once, when the app starts."""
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
        self._show(self.pages.index(self.page(kind)))

    def _show(self, index: int) -> None:
        self.nav[index].setChecked(True)
        self.nav[index].setFocus()  # the focus ring belongs to the open page
        self.stack.setCurrentIndex(index)
        self.pages[index].refresh()
        self.session.update_steps()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Closing while work runs cancels it first: ffmpeg is stopped and partial files are
        removed, exactly as for a Cancel button press."""
        for page in self.pages:
            page.shutdown()
        self.session.shutdown()
        event.accept()
