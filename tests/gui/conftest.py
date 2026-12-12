"""Fixtures for GUI tests (pytest-qt, rendered offscreen; see tests/conftest.py).

Settings go to a temporary INI file, never the user's registry. Every message box is
replaced by a recorder, so a test never blocks on a dialog and can check what was shown.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QWidget

from clipdump.gui import dialogs, theme
from clipdump.gui.session import Session


@dataclass
class Shown:
    """Every dialog a test caused: (kind, title, message)."""

    messages: list[tuple[str, str, str]] = field(default_factory=list)
    errors: list[BaseException] = field(default_factory=list)
    yes_no_answer: bool = False

    def titles(self) -> list[str]:
        return [title for _kind, title, _message in self.messages]


@pytest.fixture(autouse=True)
def shown(monkeypatch: pytest.MonkeyPatch) -> Shown:
    record = Shown()

    def error(_parent: QWidget | None, exc: BaseException) -> None:
        title, message, details = dialogs.describe(exc)
        record.errors.append(exc)
        record.messages.append(("error", title, message + (f"\n{details}" if details else "")))

    def message(kind: str):
        def show(_parent: QWidget | None, title: str, text: str) -> None:
            record.messages.append((kind, title, text))

        return show

    def yes_no(_parent: QWidget | None, title: str, question: str) -> bool:
        record.messages.append(("question", title, question))
        return record.yes_no_answer

    monkeypatch.setattr(dialogs, "show_error", error)
    monkeypatch.setattr(dialogs, "show_info", message("info"))
    monkeypatch.setattr(dialogs, "show_warning", message("warning"))
    monkeypatch.setattr(dialogs, "ask_yes_no", yes_no)
    return record


@pytest.fixture(autouse=True)
def styled(qapp: QApplication) -> None:
    """Every test runs with the app's own look, as `app.main` does."""
    theme.apply(qapp, dark=False)


@pytest.fixture
def session(tmp_path: Path) -> Session:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    return Session(settings)
