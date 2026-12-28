"""Every message box the app shows goes through here, so errors always become readable
dialogs (never tracebacks) and tests can replace the dialogs with recorders."""

from __future__ import annotations

import sys
import traceback
from pathlib import Path
from types import TracebackType

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices, QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from clipdump.core.batch import BatchError
from clipdump.core.hwdetect import EncoderUnavailableError
from clipdump.core.job import JobError, JobFailed
from clipdump.core.lock import LockError
from clipdump.core.migrate import MigrationError
from clipdump.core.probe import ProbeError
from clipdump.core.quarantine import PurgeRefused, QuarantineError, ReplaceRefused
from clipdump.core.scan import ScanError
from clipdump.core.sources import SourcesError
from clipdump.core.stats import StatsError
from clipdump.core.undo import UndoError
from clipdump.core.vault import VaultError
from clipdump.gui.controls import Item, button, column, row, text
from clipdump.gui.theme import XL, XS, L, S

# Errors the core raises on purpose, with a message written for the user.
_EXPECTED: tuple[type[BaseException], ...] = (
    BatchError,
    SourcesError,
    MigrationError,
    ScanError,
    JobError,
    QuarantineError,
    VaultError,
    EncoderUnavailableError,
    StatsError,
    ProbeError,
    UndoError,
    OSError,
    ValueError,
)


def describe(exc: BaseException) -> tuple[str, str, str | None]:
    """(title, message, technical details or None) for an exception."""
    if isinstance(exc, ReplaceRefused | PurgeRefused):
        return "Nothing was changed", _sentence(str(exc)), None
    if isinstance(exc, LockError):
        return "That folder is in use", _sentence(str(exc)), None
    if isinstance(exc, JobFailed):
        return "The output failed and was not kept", _sentence(str(exc)), None
    if isinstance(exc, VaultError):
        message = (
            f"{_sentence(str(exc))}\n\nThe vault only holds a cache and a log: deleting the "
            "vault file is safe and does not change what counts as compressed."
        )
        return "The vault could not be opened", message, None
    if isinstance(exc, _EXPECTED):
        return "Could not do that", _sentence(str(exc)), None
    details = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    message = (
        f"Something unexpected went wrong: {type(exc).__name__}: {exc}\n\n"
        "Your files were not changed by this error. The details below help with a bug report."
    )
    return "Unexpected error", message, details


def _sentence(words: str) -> str:
    words = words.strip()
    return words[:1].upper() + words[1:] if words else "Unknown error."


def show_error(parent: QWidget | None, exc: BaseException) -> None:
    title, message, details = describe(exc)
    box = QMessageBox(QMessageBox.Icon.Warning, title, message, QMessageBox.StandardButton.Ok)
    box.setParent(parent, box.windowFlags())
    if details is not None:
        box.setDetailedText(details)
    box.exec()


def show_info(parent: QWidget | None, title: str, message: str) -> None:
    QMessageBox.information(parent, title, message)


def show_warning(parent: QWidget | None, title: str, message: str) -> None:
    QMessageBox.warning(parent, title, message)


def ask_yes_no(parent: QWidget | None, title: str, question: str) -> bool:
    """A plain yes/no question (never used for replacing or purging: see confirm.py)."""
    answer = QMessageBox.question(
        parent,
        title,
        question,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


def ask_folder(parent: QWidget | None, caption: str, start: Path | None = None) -> Path | None:
    name = QFileDialog.getExistingDirectory(parent, caption, str(start or ""))
    return Path(name) if name else None


def open_folder(path: Path) -> None:
    """Show a folder (or the folder of a file) in the file manager."""
    folder = path if path.is_dir() else path.parent
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


def open_file(path: Path) -> None:
    """Open a file in the app Windows uses for it."""
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


VIDEO_FILTER = "Videos (*.mp4 *.mkv *.mov *.m4v *.avi *.webm *.flv *.ts *.wmv);;All files (*)"
OUTPUT_FILTER = "MP4 (*.mp4);;Matroska (*.mkv);;QuickTime (*.mov);;M4V (*.m4v)"


def ask_open_clips(parent: QWidget | None, start: Path | None, *, many: bool) -> list[Path]:
    """Pick one clip (or several). Empty if cancelled."""
    folder = str(start or "")
    if many:
        names, _ = QFileDialog.getOpenFileNames(parent, "Add clips", folder, VIDEO_FILTER)
        return [Path(n) for n in names]
    name, _ = QFileDialog.getOpenFileName(parent, "Open a clip", folder, VIDEO_FILTER)
    return [Path(name)] if name else []


def ask_save_path(parent: QWidget | None, caption: str, suggestion: Path) -> Path | None:
    """Choose where a new file goes. The dialog does not offer to overwrite: clipdump never
    overwrites, so an existing name is refused by the core with a clear message."""
    name, _ = QFileDialog.getSaveFileName(
        parent,
        caption,
        str(suggestion),
        OUTPUT_FILTER,
        options=QFileDialog.Option.DontConfirmOverwrite,
    )
    return Path(name) if name else None


def install_excepthook() -> None:
    """A bug in a slot shows a dialog instead of killing the app with a traceback."""
    previous = sys.excepthook

    def hook(kind: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
        if issubclass(kind, KeyboardInterrupt):
            previous(kind, exc, tb)
            return
        exc.__traceback__ = tb
        try:
            show_error(None, exc)
        except Exception:
            previous(kind, exc, tb)

    sys.excepthook = hook


class Dialog(QDialog):
    """The frame of every dialog: title, content, buttons at the bottom right. Esc cancels."""

    def __init__(
        self, title: str, *content: Item, buttons: tuple[QPushButton, ...], width: int = 640,
        parent: QWidget | None = None,
    ) -> None:  # fmt: skip
        super().__init__(parent)
        self.setWindowTitle("clipdump")
        self.setModal(True)
        self.setFixedWidth(width)
        self.title_label = text(title, "title", wrap=True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(
            column(
                self.title_label, *content, S, row(None, *buttons, gap=S), gap=L, margin=XL
            )
        )  # fmt: skip

    def fit(self) -> None:
        """Just high enough for the content. Qt guesses the height of wrapped text too high."""
        layout = self.layout()
        if layout is not None:
            layout.activate()
            self.setFixedHeight(layout.totalHeightForWidth(self.width()))

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.fit()


class CloseDialog(Dialog):
    """Asked before the app closes while something runs. Enter and Esc both keep it running."""

    def __init__(
        self, running: list[str], parent: QWidget | None = None, *, undoing: bool = False
    ) -> None:
        waits = "An Undo is not stopped but finished first, so closing can take a moment."
        self.keep_button = button("Keep running", kind="primary")
        self.close_button = button("Close anyway")
        super().__init__(
            "Close while clipdump is working?",
            column(*(text(line, "strong", wrap=True) for line in running), gap=XS),
            text(
                "Closing stops it. What is finished stays, an unfinished file is removed, and "
                "your originals are safe. You can start it again later.",
                wrap=True,
            ),
            *([text(waits, wrap=True)] if undoing else []),
            buttons=(self.close_button, self.keep_button),
            parent=parent,
        )
        self.keep_button.clicked.connect(self.reject)
        self.keep_button.setDefault(True)
        self.close_button.clicked.connect(self.accept)


def ask_close(parent: QWidget | None, running: list[str], *, undoing: bool = False) -> bool:
    """`running`: a line for each thing that runs. True: close and stop them. `undoing`: an Undo is
    one of them, which closing waits for."""
    return CloseDialog(running, parent, undoing=undoing).exec() == QDialog.DialogCode.Accepted


def run(dialog: QDialog) -> None:
    """Show a dialog that only informs."""
    dialog.exec()
