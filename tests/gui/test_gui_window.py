"""The whole window: every page at the smallest size, and pages that follow each other's runs."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core.overview import LibraryOverview
from clipdump.core.sources import Kind, Layout, save_layout
from clipdump.gui import theme
from clipdump.gui.main_window import MainWindow
from clipdump.gui.session import Session

from .conftest import Shown
from .support import cut_texts, settle


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_no_page_cuts_text_or_scrolls_sideways_at_the_smallest_size(
    qtbot: QtBot,
    qapp: QApplication,
    session: Session,
    tmp_path: Path,
    make_overview: Callable[[Session], LibraryOverview],
    shown: Shown,
    dark: bool,
) -> None:
    theme.apply(qapp, dark=dark)
    clips, out = tmp_path / "Captures", tmp_path / "out"
    clips.mkdir()
    save_layout(Layout(out).with_source(clips, Kind.COLLECTION))
    session.set_out_dir(out)
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.resize(window.minimumSize())
    window.show()
    settle(qtbot, window.overview)
    make_overview(session)
    for index, page in enumerate(window.pages):
        window._show(index)
        settle(qtbot, page)
        qtbot.wait(20)
        assert cut_texts(window) == [], page.title
        body = page.scroller.widget()
        assert body is not None
        assert body.minimumSizeHint().width() <= page.scroller.viewport().width(), page.title
    assert window.size() == window.minimumSize()  # no page forced it wider
    assert shown.errors == []
    window.close()
