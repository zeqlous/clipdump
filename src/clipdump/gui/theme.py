"""The design system (docs/ux/design-system.md): every color, font size and spacing step, for
light and dark. No page sets a color, a font size or a margin of its own.

One Qt style (Fusion) on every PC plus our palette and stylesheet, so contrast can be promised.
The theme is light, dark, or "system" (the default): then the palette follows Windows'
light/dark setting, also while the app runs. `set_mode` changes it at any time.

Widgets pick their look with dynamic properties (`role="title"`, `tone="warn"`) that the
stylesheet matches, and painted widgets ask `color(token)` while painting. Both follow a theme
change without any widget being rebuilt.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPalette
from PySide6.QtWidgets import QApplication

ICONS = Path(__file__).with_name("icons")
APP_ICON = ICONS / "clipdump.ico"  # made from clipdump.svg by tools/make-icon.py

LIGHT: Mapping[str, str] = {
    "page": "#F4F6F7",
    "surface": "#FFFFFF",
    "hover": "#EDF1F2",
    "sunken": "#E3E8EA",
    "border": "#D3D9DC",
    "grid": "#E1E6E8",
    "control": "#79838A",
    "text": "#15191B",
    "text2": "#525B61",
    "disabled": "#8A9399",
    "accent": "#0B706B",
    "accent_hover": "#095D59",
    "on_accent": "#FFFFFF",
    "soft": "#D6EDEA",
    "good": "#1A6B3A",
    "warn": "#855000",
    "error": "#B3261E",
    "warn_soft": "#FBF0DC",
    "done": "#008C78",
    "rest": "#B4BEC3",
    "second": "#E06320",
}
DARK: Mapping[str, str] = {
    "page": "#15181A",
    "surface": "#1E2326",
    "hover": "#282E32",
    "sunken": "#343C40",
    "border": "#363E43",
    "grid": "#2E3539",
    "control": "#7D888E",
    "text": "#F0F3F4",
    "text2": "#AAB4B9",
    "disabled": "#6F7A80",
    "accent": "#55CFC3",
    "accent_hover": "#78DDD3",
    "on_accent": "#06211F",
    "soft": "#17423F",
    "good": "#6FCF8E",
    "warn": "#F2B65C",
    "error": "#FF8F85",
    "warn_soft": "#3A2F1B",
    "done": "#1FA59A",
    "rest": "#59646A",
    "second": "#E76624",
}

# Spacing steps (an 8 px grid with a 4 and a 12).
XS, S, M, L, XL, XXL = 4, 8, 12, 16, 24, 32

# role: (pixel size, weight)
TYPE: Mapping[str, tuple[int, int]] = {
    "title": (24, 600),
    "figure": (24, 600),
    "section": (16, 600),
    "strong": (14, 600),
    "body": (14, 400),
    "small": (12, 400),
    "heading": (12, 600),  # table headings
}

_current: Mapping[str, str] = LIGHT
_mode = "system"
_SCHEMES = {
    "system": Qt.ColorScheme.Unknown,
    "light": Qt.ColorScheme.Light,
    "dark": Qt.ColorScheme.Dark,
}


class _Signals(QObject):
    changed = Signal()


signals = _Signals()


def is_dark() -> bool:
    return _current is DARK


def color(token: str) -> QColor:
    """The color of a token in the theme shown now. Ask while painting, never store it."""
    return QColor(_current[token])


def font(role: str = "body") -> QFont:
    size, weight = TYPE[role]
    result = QFont("Segoe UI")
    result.setPixelSize(size)
    result.setWeight(QFont.Weight(weight))
    return result


def icon(name: str) -> QIcon:
    """An icon of the app, drawn for the theme in use."""
    return QIcon(str(ICONS / f"{name}-{'dark' if is_dark() else 'light'}.svg"))


def install(app: QApplication, mode: str = "system") -> None:
    """Style the app. In "system" mode it keeps following Windows' light/dark setting."""
    app.setStyle("Fusion")
    app.setFont(font())

    def windows_changed(scheme: Qt.ColorScheme) -> None:
        if _mode == "system":
            apply(app, dark=scheme == Qt.ColorScheme.Dark)

    if not app.property("followsWindows"):  # connect once, however often it is installed
        app.setProperty("followsWindows", True)
        app.styleHints().colorSchemeChanged.connect(windows_changed)
    set_mode(app, mode)


def set_mode(app: QApplication, mode: str) -> None:
    """Show "light", "dark" or "system" from now on."""
    global _mode
    _mode = mode if mode in _SCHEMES else "system"
    hints = app.styleHints()
    # Qt 6.8 and later: also gives the window's title bar the same colors.
    tell_qt = getattr(hints, "setColorScheme", None)
    if tell_qt is not None:
        tell_qt(_SCHEMES[_mode])
    system_dark = hints.colorScheme() == Qt.ColorScheme.Dark
    apply(app, dark=_mode == "dark" or (_mode == "system" and system_dark))


def apply(app: QApplication, *, dark: bool) -> None:
    global _current
    _current = DARK if dark else LIGHT
    app.setPalette(_palette(_current))
    app.setStyleSheet(stylesheet(_current, "dark" if dark else "light"))
    signals.changed.emit()
    for widget in app.allWidgets():
        widget.update()


def _palette(t: Mapping[str, str]) -> QPalette:
    role = QPalette.ColorRole
    palette = QPalette()
    for target, token in {
        role.Window: "page",
        role.Base: "surface",
        role.AlternateBase: "surface",
        role.Button: "surface",
        role.ToolTipBase: "surface",
        role.WindowText: "text",
        role.Text: "text",
        role.ButtonText: "text",
        role.ToolTipText: "text",
        role.PlaceholderText: "text2",
        role.Highlight: "soft",
        role.HighlightedText: "text",
        role.Accent: "accent",
        role.Link: "accent",
    }.items():
        palette.setColor(target, QColor(t[token]))
    for target in (role.WindowText, role.Text, role.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, target, QColor(t["disabled"]))
    return palette


def stylesheet(t: Mapping[str, str], name: str) -> str:
    def icon(which: str) -> str:
        return f"url({(ICONS / f'{which}-{name}.svg').as_posix()})"

    roles = "\n".join(
        f'QLabel[role="{role}"] {{ font-size: {size}px; font-weight: {weight}; }}'
        for role, (size, weight) in TYPE.items()
    )
    tones = "\n".join(
        f'QLabel[tone="{tone}"] {{ color: {t[tone]}; }}'
        for tone in ("text", "text2", "good", "warn", "error", "accent", "disabled")
    )
    return f"""
    QWidget {{ color: {t["text"]}; font-family: "Segoe UI"; font-size: 14px; }}
    QWidget:disabled {{ color: {t["disabled"]}; }}
    QLabel {{ background: transparent; }}
    {roles}
    {tones}
    QMainWindow, QDialog, QMessageBox {{ background: {t["page"]}; }}
    QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: 0; }}
    QToolTip {{ background: {t["surface"]}; color: {t["text"]}; border: 1px solid {t["control"]};
        padding: 4px 8px; }}

    QFrame[look="sidebar"] {{ background: {t["surface"]}; border: 0;
        border-right: 1px solid {t["border"]}; }}
    QFrame[look="card"] {{ background: {t["surface"]}; border: 1px solid {t["border"]};
        border-radius: 8px; }}
    QFrame[look="choice"] {{ background: {t["surface"]}; border: 1px solid {t["border"]};
        border-radius: 8px; padding: 1px; }}
    QFrame[look="choice"][on="true"] {{ background: {t["soft"]}; border: 2px solid {t["accent"]};
        padding: 0; }}
    QFrame[look="notice"] {{ background: {t["warn_soft"]}; border: 1px solid {t["warn"]};
        border-radius: 8px; }}
    QFrame[look="well"] {{ background: {t["page"]}; border: 0; border-radius: 6px; }}
    QFrame[look="bar"] {{ background: {t["surface"]}; border: 0;
        border-top: 1px solid {t["border"]}; }}
    QFrame[look="screen"], QGraphicsView[look="screen"] {{ background: #000000; border: 0; }}
    QFrame[look="rule"] {{ background: {t["border"]}; border: 0; }}
    QFrame[look="segments"] {{ background: {t["sunken"]}; border: 0; border-radius: 8px; }}

    QPushButton {{ min-height: 28px; padding: 1px 16px; border: 1px solid {t["control"]};
        border-radius: 6px; background: {t["surface"]}; }}
    QPushButton:hover {{ background: {t["hover"]}; }}
    QPushButton:focus {{ border: 2px solid {t["accent"]}; padding: 0 15px; }}
    QPushButton:disabled {{ color: {t["disabled"]}; border-color: {t["border"]}; }}
    QPushButton[kind="primary"], QPushButton:default[kind="primary"] {{ background: {t["accent"]};
        border-color: {t["accent"]}; color: {t["on_accent"]}; font-weight: 600; }}
    QPushButton[kind="primary"]:hover {{ background: {t["accent_hover"]}; }}
    QPushButton[kind="primary"]:focus {{ border-color: {t["text"]}; }}
    QPushButton[kind="primary"]:disabled {{ background: {t["sunken"]};
        border-color: {t["sunken"]}; color: {t["disabled"]}; }}
    QPushButton[kind="link"] {{ border: 0; background: transparent; color: {t["accent"]};
        padding: 2px 4px; }}
    QPushButton[kind="link"]:hover {{ text-decoration: underline; }}
    QPushButton[kind="link"]:focus {{ border: 2px solid {t["accent"]}; padding: 0 2px; }}
    QPushButton[kind="link"]:disabled {{ color: {t["disabled"]}; }}
    QPushButton[kind="compact"] {{ padding: 1px 8px; }}
    QPushButton[kind="compact"]:focus {{ padding: 0 7px; }}
    QPushButton[kind="segment"] {{ border: 1px solid transparent; border-radius: 5px;
        background: transparent; padding: 1px 13px; min-height: 24px; }}
    QPushButton[kind="segment"]:hover {{ background: {t["hover"]}; }}
    QPushButton[kind="segment"]:checked {{ background: {t["surface"]}; font-weight: 600;
        border-color: {t["control"]}; }}
    QPushButton[kind="segment"]:focus {{ border: 2px solid {t["accent"]}; padding: 0 12px; }}
    QPushButton[kind="play"] {{ min-width: 38px; max-width: 38px; min-height: 38px; padding: 0;
        border-radius: 20px; }}
    QPushButton[kind="switch"], QPushButton[kind="switch"]:focus {{ padding: 0;
        min-height: 52px; }}
    QPushButton[kind="nav"] {{ text-align: left; padding: 2px 12px; border: 0; border-radius: 6px;
        min-height: 36px; background: transparent; }}
    QPushButton[kind="nav"][step="true"] {{ min-height: 44px; }}
    QPushButton[kind="nav"]:hover {{ background: {t["hover"]}; }}
    QPushButton[kind="nav"]:checked {{ background: {t["soft"]}; font-weight: 600; }}
    QPushButton[kind="nav"][ring="true"] {{ border: 2px solid {t["accent"]}; padding: 0 10px; }}

    QLineEdit, QComboBox, QAbstractSpinBox {{ min-height: 28px; padding: 1px 10px;
        border: 1px solid {t["control"]}; border-radius: 6px; background: {t["surface"]};
        selection-background-color: {t["accent"]}; selection-color: {t["on_accent"]}; }}
    QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus {{ border: 2px solid {t["accent"]};
        padding: 0 9px; }}
    QLineEdit:disabled, QComboBox:disabled, QAbstractSpinBox:disabled {{
        border-color: {t["border"]}; color: {t["disabled"]}; }}
    /* A plain list, not Fusion's menu-like popup: that one ignores the item height below. */
    QComboBox {{ combobox-popup: 0; }}
    QComboBox::drop-down {{ border: 0; width: 28px; }}
    QComboBox::down-arrow {{ image: {icon("down")}; width: 16px; height: 16px; }}
    QComboBox QAbstractItemView {{ background: {t["surface"]}; border: 1px solid {t["control"]};
        selection-background-color: {t["soft"]}; selection-color: {t["text"]}; outline: 0; }}
    QComboBox QAbstractItemView::item {{ min-height: 32px; padding: 0 10px; }}

    QCheckBox, QRadioButton {{ spacing: 8px; min-height: 32px; background: transparent; }}
    QCheckBox::indicator, QRadioButton::indicator {{ width: 16px; height: 16px;
        border: 1px solid {t["control"]}; background: {t["surface"]}; }}
    QCheckBox::indicator {{ border-radius: 4px; }}
    QRadioButton::indicator {{ border-radius: 9px; }}
    QCheckBox::indicator:focus, QRadioButton::indicator:focus {{
        border: 2px solid {t["accent"]}; width: 14px; height: 14px; }}
    QCheckBox::indicator:checked, QRadioButton::indicator:checked,
    QCheckBox::indicator:indeterminate {{ background: {t["accent"]};
        border-color: {t["accent"]}; }}
    QCheckBox::indicator:checked {{ image: {icon("check")}; }}
    QCheckBox::indicator:indeterminate {{ image: {icon("dash")}; }}
    QRadioButton::indicator:checked {{ image: {icon("dot")}; }}
    QCheckBox::indicator:disabled {{ border-color: {t["border"]}; }}

    QMenu {{ background: {t["surface"]}; border: 1px solid {t["control"]}; padding: 4px; }}
    QMenu::item {{ padding: 4px 24px 4px 12px; border-radius: 4px; }}
    QMenu::item:selected {{ background: {t["soft"]}; }}
    QMenu::item:disabled {{ color: {t["disabled"]}; }}
    QMenu::separator {{ height: 1px; background: {t["border"]}; margin: 4px 8px; }}

    QProgressBar {{ border: 0; border-radius: 4px; background: {t["sunken"]};
        min-height: 8px; max-height: 8px; }}
    QProgressBar::chunk {{ border-radius: 4px; background: {t["done"]}; }}

    QTableView {{ border: 0; background: {t["surface"]}; outline: 0; }}
    QHeaderView, QHeaderView::section {{ background: {t["surface"]}; border: 0; }}
    QScrollBar:vertical {{ width: 12px; background: transparent; margin: 0; }}
    QScrollBar::handle:vertical {{ background: {t["rest"]}; border-radius: 4px;
        min-height: 40px; margin: 0 2px; }}
    QScrollBar::handle:vertical:hover {{ background: {t["control"]}; }}
    QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{
        height: 0; background: transparent; }}
    """


# --- Contrast (WCAG), so a test can keep the promise ------------------------------------------


def _luminance(hex_color: str) -> float:
    parts = [int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    """The WCAG contrast ratio of two colors, 1 to 21."""
    low, high = sorted((_luminance(a), _luminance(b)))
    return (high + 0.05) / (low + 0.05)
