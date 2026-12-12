"""The main window: a sidebar of pages and the page area."""

from __future__ import annotations

from PySide6.QtCore import QSize
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QStackedWidget,
    QWidget,
)

from clipdump import __version__
from clipdump.gui.pages.base import Page
from clipdump.gui.pages.clip_tools import ClipToolsPage
from clipdump.gui.pages.compress import CompressPage
from clipdump.gui.pages.library import LibraryPage
from clipdump.gui.pages.quarantine import QuarantinePage
from clipdump.gui.pages.stats import StatsPage
from clipdump.gui.session import Session


class MainWindow(QMainWindow):
    def __init__(self, session: Session | None = None) -> None:
        super().__init__()
        self.session = session or Session()
        self.setWindowTitle(f"clipdump {__version__}")
        self.resize(1280, 800)

        self.pages: list[Page] = [
            LibraryPage(self.session),
            CompressPage(self.session),
            ClipToolsPage(self.session),
            QuarantinePage(self.session),
            StatsPage(self.session),
        ]
        self.sidebar = QListWidget()
        self.sidebar.setFixedWidth(150)
        self.sidebar.setIconSize(QSize(0, 0))
        self.stack = QStackedWidget()
        for page in self.pages:
            QListWidgetItem(page.title, self.sidebar)
            self.stack.addWidget(page)
        self.sidebar.currentRowChanged.connect(self._show_page)

        central = QWidget()
        layout = QHBoxLayout(central)
        layout.addWidget(self.sidebar)
        layout.addWidget(self.stack, 1)
        self.setCentralWidget(central)
        self.sidebar.setCurrentRow(0)

    def page(self, kind: type[Page]) -> Page:
        return next(p for p in self.pages if isinstance(p, kind))

    def show_page(self, kind: type[Page]) -> None:
        self.sidebar.setCurrentRow(self.pages.index(self.page(kind)))

    def _show_page(self, row: int) -> None:
        if 0 <= row < len(self.pages):
            self.stack.setCurrentIndex(row)
            self.pages[row].refresh()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Closing while work runs cancels it first: ffmpeg is stopped and partial files are
        removed, exactly as for a Cancel button press."""
        for page in self.pages:
            page.shutdown()
        event.accept()
