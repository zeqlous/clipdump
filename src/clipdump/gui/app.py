"""Start the GUI: `clipdump-gui` (no console window) or `python -m clipdump.gui`."""

from __future__ import annotations

import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from clipdump.core.hwdetect import missing_tools
from clipdump.gui import dialogs, theme
from clipdump.gui.main_window import MainWindow
from clipdump.gui.session import APPLICATION, ORGANIZATION, Session


def main(argv: list[str] | None = None) -> int:
    app = QApplication.instance() or QApplication(argv if argv is not None else sys.argv)
    assert isinstance(app, QApplication)
    app.setOrganizationName(ORGANIZATION)
    app.setApplicationName(APPLICATION)
    app.setApplicationDisplayName("clipdump")
    session = Session()
    theme.install(app, session.theme)
    dialogs.install_excepthook()

    window = MainWindow(session)
    window.show()
    missing = missing_tools()
    if missing:
        dialogs.show_warning(
            window,
            "FFmpeg not found",
            f"{' and '.join(missing)} could not be found on PATH. clipdump needs FFmpeg to "
            "read and encode clips. Install FFmpeg (for example `winget install ffmpeg`), "
            "then restart clipdump.",
        )
    # An output folder made by an older version, or a move that was cut short: ask once the
    # window is there.
    QTimer.singleShot(0, window.folders.offer_update)
    return app.exec()
