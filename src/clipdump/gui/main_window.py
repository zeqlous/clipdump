"""The main window: the sidebar with the pages, and the page that is open.

Opens on the start screen, which scans nothing. Ctrl+0 opens it again, Ctrl+1 to Ctrl+7 the
other pages, Ctrl+F goes to a page's search field, Esc goes back inside a
page.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent, QFocusEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QHBoxLayout,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QWidget,
)

from clipdump import __version__
from clipdump.gui import theme
from clipdump.gui.controls import Item, box, rule, set_property, text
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
from clipdump.gui.theme import XL, XS, L

SIDEBAR = 200


class NavButton(QPushButton):
    """A page in the sidebar. The focus ring only shows for someone using the keyboard: after a
    click the highlighted page already says where you are."""

    def focusInEvent(self, event: QFocusEvent) -> None:
        tabbed = event.reason() in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
        )
        set_property(self, "ring", "true" if tabbed else "false")
        super().focusInEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:
        set_property(self, "ring", "false")
        super().focusOutEvent(event)


class MainWindow(QMainWindow):
    def __init__(self, session: Session | None = None) -> None:
        super().__init__()
        self.session = session or Session()
        self.setWindowTitle("clipdump")
        self.setMinimumSize(1080, 720)
        self.resize(1280, 800)

        self.folders = FoldersPage(self.session)
        self.overview = OverviewPage(self.session)
        self.compress = CompressPage(self.session)
        self.start = StartPage(self.session)
        self.pages: list[Page] = [
            self.overview,
            self.compress,
            EditPage(self.session),
            QuarantinePage(self.session),
            SavingsPage(self.session),
            self.folders,
            SettingsPage(self.session),
            self.start,  # last here, first in the sidebar
        ]
        self.stack = QStackedWidget()
        self.nav: list[QPushButton] = []
        self._group = QButtonGroup(self)
        for index, page in enumerate(self.pages):
            self.stack.addWidget(page)
            self.nav.append(self._nav_button(page.title, index))
            number = 0 if page is self.start else index + 1
            self.nav[-1].setToolTip(f"Ctrl+{number}")
            shortcut = QShortcut(QKeySequence(f"Ctrl+{number}"), self)
            shortcut.activated.connect(lambda i=index: self._show(i))
        self._group.idClicked.connect(self._show)
        QShortcut(QKeySequence.StandardKey.Find, self).activated.connect(
            lambda: self.current_page.focus_search()
        )
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self).activated.connect(
            lambda: self.current_page.go_back()
        )

        *main, folders, settings, start = self.nav
        items: list[Item] = [text("clipdump", "section"), L, start, *main, None, rule(), XS]
        items += [folders, settings, text(f"Version {__version__}", "small")]
        self.sidebar = box("sidebar", *items, gap=XS, margin=(L, XL, L, L))
        self.sidebar.setFixedWidth(SIDEBAR)
        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.sidebar)
        layout.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self.folders.setup_done.connect(self._scan_new_setup)
        self.start.open_wanted.connect(self.open_library)
        self.start.new_wanted.connect(self.new_setup)
        self.overview.compress_wanted.connect(lambda: self.show_page(CompressPage))
        self.compress.overview_wanted.connect(lambda: self.show_page(OverviewPage))
        self.compress.replace_wanted.connect(lambda: self.show_page(QuarantinePage))
        self.overview.folders_wanted.connect(lambda: self.show_page(FoldersPage))
        self.show_page(StartPage)

    def _nav_button(self, title: str, index: int) -> QPushButton:
        widget = NavButton(title)
        widget.setProperty("kind", "nav")
        widget.setFont(theme.font())
        widget.setAutoDefault(False)
        widget.setCheckable(True)
        widget.setFixedHeight(40)
        widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._group.addButton(widget, index)
        return widget

    def open_library(self, out: Path) -> None:
        """Open an output folder from the start screen: its last scan, nothing new."""
        self.session.set_out_dir(out)
        self.show_page(OverviewPage if self.session.ready else FoldersPage)
        # An output folder made by an older version, or a move that was cut short.
        self.folders.offer_update()

    def new_setup(self) -> None:
        self.session.set_out_dir(None)
        self.show_page(FoldersPage)

    def _scan_new_setup(self) -> None:
        """The setup ends with "Scan my clips", so this scan was asked for."""
        self.show_page(OverviewPage)
        self.overview.scan()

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

    def closeEvent(self, event: QCloseEvent) -> None:
        """Closing while work runs cancels it first: ffmpeg is stopped and partial files are
        removed, exactly as for a Cancel button press."""
        for page in self.pages:
            page.shutdown()
        event.accept()
