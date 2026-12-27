"""Start the GUI: `clipdump-gui` (no console window) or `python -m clipdump.gui`.

Clips given as arguments are opened in Clip editing: that is what Windows does with files dropped
on the desktop shortcut. `--profile test` starts it with settings of its own (see
`session.open_settings`). A second start only brings the first window forward (`gui/single.py`).
`--check <report.txt>` opens nothing: the built exe tests itself (`gui/check.py`)."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from clipdump.core.hwdetect import missing_tools
from clipdump.core.paths import VIDEO_EXTENSIONS
from clipdump.core.proc import keep_own_dlls_private
from clipdump.gui import dialogs, theme
from clipdump.gui.main_window import MainWindow
from clipdump.gui.session import APPLICATION, ORGANIZATION, Session, data_dir, open_settings
from clipdump.gui.single import OneWindow


def _profile_name(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9]{0,20}", value):  # it becomes part of a folder's name
        raise argparse.ArgumentTypeError("use up to 20 small letters or digits")
    return value


def _is_clip(argument: str) -> bool:
    """A clip, rather than an option for Qt or its value (`-style fusion`). A clip that is gone
    counts too, so that the app can say so."""
    path = Path(argument)
    return path.suffix.lower() in VIDEO_EXTENSIONS or path.is_file()


def read_arguments(argv: list[str]) -> tuple[str, list[Path], list[str]]:
    """(the profile, "" for the usual one; the clips to open; what is left for Qt)"""
    parser = argparse.ArgumentParser(prog="clipdump-gui", allow_abbrev=False)
    parser.add_argument("--profile", default="", type=_profile_name)
    known, rest = parser.parse_known_args(argv[1:])
    clips = [Path(a).absolute() for a in rest if _is_clip(a)]
    return known.profile, clips, [*argv[:1], *(a for a in rest if not _is_clip(a))]


def _own_taskbar_button() -> None:
    """Started by Python, the app would share Python's button and icon in the taskbar. The exe needs
    nothing: Windows goes by the program, and an ID would part it from its pinned button."""
    if sys.platform == "win32" and not getattr(sys, "frozen", False):
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("clipdump")


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv
    keep_own_dlls_private()
    if len(argv) == 3 and argv[1] == "--check":
        from clipdump.gui import check  # only needed here

        return check.run(Path(argv[2]))
    _own_taskbar_button()
    profile, clips, qt_argv = read_arguments(argv)
    app = QApplication.instance() or QApplication(qt_argv)
    assert isinstance(app, QApplication)
    app.setOrganizationName(ORGANIZATION)
    app.setApplicationName(APPLICATION)
    app.setApplicationDisplayName("clipdump")
    app.setWindowIcon(QIcon(str(theme.APP_ICON)))
    settings = open_settings(profile)
    only = OneWindow(data_dir(settings) / f"window-{profile or 'main'}.lock")
    if not only.is_first(clips):
        return 0
    session = Session(settings)
    theme.install(app, session.theme)
    dialogs.install_excepthook()

    window = MainWindow(session, profile=profile)
    only.asked.connect(window.started_again)
    window.show()
    if clips:
        window.open_clips(clips)
    missing = missing_tools()
    if missing:
        dialogs.show_warning(
            window,
            "FFmpeg not found",
            f"{' and '.join(missing)} could not be found on PATH. clipdump needs FFmpeg to "
            "read and encode clips. Install FFmpeg (for example `winget install ffmpeg`), "
            "then restart clipdump.",
        )
    code = app.exec()
    only.release()
    return code
