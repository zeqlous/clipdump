"""gui/theme.py: the contrast the design system promises, and following Windows' setting."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.gui import theme

PLAIN = ("page", "surface")
ROWS = (*PLAIN, "soft", "hover")  # what a table row can look like
PROMISES = [  # (color, the backgrounds it is used on, WCAG AA minimum)
    ("text", ROWS, 4.5),
    ("text2", ROWS, 4.5),
    ("accent", (*PLAIN, "soft"), 4.5),
    ("on_accent", ("accent", "accent_hover"), 4.5),
    ("good", (*PLAIN, "soft"), 4.5),
    ("warn", (*PLAIN, "soft", "warn_soft"), 4.5),
    ("error", (*PLAIN, "soft"), 4.5),
    ("control", PLAIN, 3.0),
    ("done", ("surface", "soft"), 3.0),
    ("second", ("surface",), 3.0),
]


@pytest.mark.parametrize("name", ["light", "dark"])
@pytest.mark.parametrize(("token", "backgrounds", "needed"), PROMISES)
def test_contrast(name: str, token: str, backgrounds: tuple[str, ...], needed: float) -> None:
    colors = theme.LIGHT if name == "light" else theme.DARK
    for background in backgrounds:
        ratio = theme.contrast(colors[token], colors[background])
        assert ratio >= needed, f"{token} on {background}: {ratio:.2f}"


def test_contrast_is_the_wcag_formula() -> None:
    assert theme.contrast("#000000", "#FFFFFF") == pytest.approx(21)
    assert theme.contrast("#777777", "#FFFFFF") == pytest.approx(4.48, abs=0.01)


def test_both_themes_have_the_same_tokens_and_icons() -> None:
    assert theme.LIGHT.keys() == theme.DARK.keys()
    for name, colors in (("light", theme.LIGHT), ("dark", theme.DARK)):
        icons = re.findall(r"url\(([^)]+)\)", theme.stylesheet(colors, name))
        assert icons and all(Path(icon).is_file() for icon in icons)


def test_follows_the_light_dark_setting_while_running(qtbot: QtBot) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    theme.install(app)
    changes: list[bool] = []
    theme.signals.changed.connect(lambda: changes.append(theme.is_dark()))
    try:
        app.styleHints().colorSchemeChanged.emit(Qt.ColorScheme.Dark)
        assert theme.is_dark() and changes == [True]
        window = app.palette().color(QPalette.ColorRole.Window)
        assert window.name().upper() == theme.DARK["page"]
        app.styleHints().colorSchemeChanged.emit(Qt.ColorScheme.Light)
        assert not theme.is_dark() and changes == [True, False]
        assert app.style().objectName().lower() in ("fusion", "")  # "" when wrapped by a sheet
    finally:
        theme.apply(app, dark=False)


def test_no_page_sets_colors_or_sizes_of_its_own() -> None:
    """Colors live in theme.py only, so light and dark cannot drift apart."""
    folder = Path(theme.__file__).parent
    allowed = {"theme.py", *OLD}
    for path in folder.rglob("*.py"):
        if path.name in allowed:
            continue
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"#[0-9A-Fa-f]{6}\b", text), path
        assert "setStyleSheet" not in text, path


# Pages not moved to the design system yet (phase 3 empties this).
OLD = ("widgets.py", "player.py", "quarantine.py", "clip_tools.py")
