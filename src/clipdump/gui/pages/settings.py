"""Settings page: how the app behaves on this computer. Stored with QSettings, applied at once.

Each group of settings is one card with its own `_..._card` method; new groups (v0.6's config
options) are added to the list in `__init__`."""

from __future__ import annotations

from PySide6.QtWidgets import QApplication, QFrame

from clipdump.gui import theme
from clipdump.gui.controls import Segments, card, row, text
from clipdump.gui.pages.base import Page
from clipdump.gui.session import Session

THEMES: list[tuple[str, object]] = [("System", "system"), ("Light", "light"), ("Dark", "dark")]


class SettingsPage(Page):
    title = "Settings"

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.theme = Segments(THEMES)
        self.theme.choose(session.theme)
        self.theme.changed.connect(self._set_theme)
        self.compose(
            self.title,
            "How clipdump looks on this computer. Changes apply at once.",
            self._appearance_card(),
        )

    def _appearance_card(self) -> QFrame:
        return card(
            text("Theme", "section"),
            row(self.theme, None),
            text("System follows the light or dark setting of Windows.", "small", wrap=True),
        )

    def _set_theme(self, mode: object) -> None:
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        self.session.set_theme(str(mode))
        theme.set_mode(app, str(mode))
