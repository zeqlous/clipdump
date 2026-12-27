"""Start the GUI: `clipdump-gui` (no console window) or `python -m clipdump.gui`.

`--profile test` starts it with settings of its own (see `session.open_settings`)."""

from __future__ import annotations

import argparse
import re
import sys

from PySide6.QtWidgets import QApplication

from clipdump.core.hwdetect import missing_tools
from clipdump.gui import dialogs, theme
from clipdump.gui.main_window import MainWindow
from clipdump.gui.session import APPLICATION, ORGANIZATION, Session, open_settings


def _profile_name(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9]{0,20}", value):  # it becomes part of a folder's name
        raise argparse.ArgumentTypeError("use up to 20 small letters or digits")
    return value


def read_arguments(argv: list[str]) -> tuple[str, list[str]]:
    """(the profile, "" for the usual one; what is left for Qt)"""
    parser = argparse.ArgumentParser(prog="clipdump-gui", allow_abbrev=False)
    parser.add_argument("--profile", default="", type=_profile_name)
    known, rest = parser.parse_known_args(argv[1:])
    return known.profile, [*argv[:1], *rest]


def main(argv: list[str] | None = None) -> int:
    profile, qt_argv = read_arguments(argv if argv is not None else sys.argv)
    app = QApplication.instance() or QApplication(qt_argv)
    assert isinstance(app, QApplication)
    app.setOrganizationName(ORGANIZATION)
    app.setApplicationName(APPLICATION)
    app.setApplicationDisplayName("clipdump")
    session = Session(open_settings(profile))
    theme.install(app, session.theme)
    dialogs.install_excepthook()

    window = MainWindow(session, profile=profile)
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
    window.offer_unfinished_undo()
    return app.exec()
