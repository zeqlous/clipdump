"""Fixtures for GUI tests (pytest-qt, rendered offscreen; see tests/conftest.py).

Settings go to a temporary INI file, never the user's registry. Every dialog entry point of
the app (dialogs, folder_dialogs, confirm, the file pickers) is replaced by a recorder that
answers "cancelled", so a test never blocks on a dialog and can check what was shown. A test
that needs another answer overrides the stub with its own monkeypatch.

Anything that would still open a real modal (QDialog.exec, QMessageBox, QFileDialog, ...) is a
test failure at once: `no_real_modal` makes it raise, and also remembers it, so the test fails
at its end even if a Qt slot or a worker thread swallowed the exception.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QDialog,
    QFileDialog,
    QFontDialog,
    QInputDialog,
    QMenu,
    QMessageBox,
    QWidget,
)

from clipdump.core import setup
from clipdump.core.analyze import judge
from clipdump.core.overview import FileState, FileStatus, LibraryOverview, summarize
from clipdump.core.presets import get_preset
from clipdump.core.probe import MediaInfo, VideoStream
from clipdump.core.scan import VideoFile
from clipdump.core.sources import Kind, Layout, Source
from clipdump.gui import confirm, dialogs, folder_dialogs, merge_dialogs, theme, undo_dialogs
from clipdump.gui.session import Session

# The real folder dialog functions, kept before the stubs below replace them: a test that runs the
# real dialogs (and answers them through `Dialog.exec`) puts these back.
REAL_FOLDER_DIALOGS = {
    name: getattr(folder_dialogs, name) for name in dir(folder_dialogs) if name.startswith("ask_")
}


@dataclass
class Shown:
    """Every dialog a test caused: (kind, title, message)."""

    messages: list[tuple[str, str, str]] = field(default_factory=list)
    calls: list[tuple[str, tuple[object, ...]]] = field(default_factory=list)
    errors: list[BaseException] = field(default_factory=list)
    yes_no_answer: bool = False

    def titles(self) -> list[str]:
        return [title for _kind, title, _message in self.messages]

    def called(self, name: str) -> list[tuple[object, ...]]:
        """The arguments (without the parent widget) of every call to the stub `name`."""
        return [args for called, args in self.calls if called == name]


# The ready-made modal dialogs: their static functions open one and wait for the answer.
_STATIC_DIALOGS: dict[type, tuple[str, ...]] = {
    QMessageBox: ("information", "warning", "critical", "question", "about", "aboutQt"),
    QFileDialog: (
        "getExistingDirectory", "getOpenFileName", "getOpenFileNames", "getSaveFileName",
    ),
    QInputDialog: ("getText", "getInt", "getDouble", "getItem", "getMultiLineText"),
    QColorDialog: ("getColor",),
    QFontDialog: ("getFont",),
}  # fmt: skip


class RealModalOpened(AssertionError):
    """A test reached a dialog that blocks until a person answers it."""


@pytest.fixture(autouse=True)
def no_real_modal(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Make every Qt call that opens a blocking dialog fail the test, with the dialog named.

    Raising alone is not enough: inside a slot or on a worker thread the exception may be
    swallowed or only printed. So each attempt is also written to a list, which is checked
    when the test ends.
    """
    attempts: list[str] = []

    def refuse(what: str):
        def blocked(*args: object, **_kwargs: object) -> None:
            title = ""
            if args and isinstance(args[0], QDialog):
                title = f" {args[0].windowTitle()!r}"
            for arg in args:
                if isinstance(arg, str):
                    title = title or f" {arg!r}"
            message = (
                f"a test opened a real modal dialog ({what}{title}) that nobody can answer; "
                "stub it with monkeypatch (see tests/gui/conftest.py)"
            )
            attempts.append(message)
            raise RealModalOpened(message)

        return blocked

    monkeypatch.setattr(QDialog, "exec", lambda self, *a, **k: refuse(type(self).__name__)(self))
    monkeypatch.setattr(QMenu, "exec", lambda self, *a, **k: refuse("QMenu")(self))
    for owner, names in _STATIC_DIALOGS.items():
        for name in names:
            monkeypatch.setattr(owner, name, refuse(f"{owner.__name__}.{name}"))
    yield attempts
    assert not attempts, "\n".join(attempts)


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

    def recorded(name: str, answer: object):
        def stub(_parent: object, *args: object, **_kwargs: object) -> object:
            record.calls.append((name, args))
            return answer

        return stub

    # Every other entry point answers "cancelled" (or does nothing).
    monkeypatch.setattr(dialogs, "ask_folder", recorded("ask_folder", None))
    monkeypatch.setattr(dialogs, "ask_open_clips", recorded("ask_open_clips", []))
    monkeypatch.setattr(dialogs, "ask_save_path", recorded("ask_save_path", None))
    monkeypatch.setattr(dialogs, "ask_close", recorded("ask_close", False))
    monkeypatch.setattr(dialogs, "run", lambda dialog: record.calls.append(("run", (dialog,))))
    monkeypatch.setattr(
        dialogs, "open_folder", lambda path: record.calls.append(("open_folder", (path,)))
    )
    monkeypatch.setattr(
        dialogs, "open_file", lambda path: record.calls.append(("open_file", (path,)))
    )
    monkeypatch.setattr(confirm, "ask_typed_confirmation", recorded("ask_typed_confirmation", None))
    monkeypatch.setattr(folder_dialogs, "ask_add", recorded("ask_add", None))
    monkeypatch.setattr(folder_dialogs, "ask_other_name", recorded("ask_other_name", None))
    monkeypatch.setattr(folder_dialogs, "ask_rename", recorded("ask_rename", None))
    monkeypatch.setattr(folder_dialogs, "ask_kind", recorded("ask_kind", None))
    monkeypatch.setattr(folder_dialogs, "ask_moves", recorded("ask_moves", False))
    monkeypatch.setattr(
        folder_dialogs,
        "ask_interrupted",
        recorded("ask_interrupted", folder_dialogs.Interrupted.LATER),
    )
    monkeypatch.setattr(folder_dialogs, "ask_separate", recorded("ask_separate", None))
    monkeypatch.setattr(folder_dialogs, "ask_library", recorded("ask_library", None))
    monkeypatch.setattr(merge_dialogs, "ask_merge", recorded("ask_merge", []))
    monkeypatch.setattr(merge_dialogs, "ask_merge_by_hand", recorded("ask_merge_by_hand", None))
    monkeypatch.setattr(undo_dialogs, "ask_undo", recorded("ask_undo", False))
    monkeypatch.setattr(undo_dialogs, "ask_permanent", recorded("ask_permanent", False))
    monkeypatch.setattr(
        undo_dialogs, "ask_unfinished", recorded("ask_unfinished", undo_dialogs.Unfinished.LATER)
    )
    monkeypatch.setattr(dialogs, "show_error", error)
    monkeypatch.setattr(dialogs, "show_info", message("info"))
    monkeypatch.setattr(dialogs, "show_warning", message("warning"))
    monkeypatch.setattr(dialogs, "ask_yes_no", yes_no)
    return record


@pytest.fixture(autouse=True)
def styled(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test runs with the app's own look, as `app.main` does."""
    monkeypatch.setattr(theme, "_mode", "system")
    theme.apply(qapp, dark=False)


@pytest.fixture(autouse=True)
def videos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The suggested output folder starts at the Videos folder: never the user's real one."""
    folder = tmp_path / "Videos"
    folder.mkdir()
    monkeypatch.setattr(setup, "videos_folder", lambda: folder)
    return folder


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    session = Session(settings)
    yield session
    session.shutdown()


@pytest.fixture
def make_overview() -> Callable[[Session], LibraryOverview]:
    """`make_overview(session)`: a large, made-up scan result (no files behind it), with every
    state, long names and large numbers. Deterministic, for layout checks."""

    def make(session: Session) -> LibraryOverview:
        root = Path("C:/Recordings/Captures")
        files = []
        states = list(FileState)
        for g, game in enumerate(GAMES):
            for i in range(24 + 40 * (g % 3)):
                state = states[i % len(states)] if g < 2 else states[i % 3]
                files.append(_made_up(root / game, i, 150_000_000 + 9_000_000 * (i % 13), state))
        layout = Layout(session.out_dir or Path("C:/out"), (Source(root, Kind.COLLECTION),))
        overview = LibraryOverview(
            layout, layout.out_dir, tuple(files), tuple(summarize(files)),
            scanned_at=datetime.now().astimezone(),
        )  # fmt: skip
        session.set_overview(overview)
        return overview

    return make


GAMES = (
    "Anno 1800", "Counter-Strike 2", "Call of Duty Modern Warfare III", "Overwatch 2",
    "Tom Clancy's Rainbow Six Siege", "Escape from Tarkov", "Helldivers 2", "Fortnite",
    "Rocket League", "Valorant", "Halo Infinite", "Elden Ring", "Baldur's Gate 3",
)  # fmt: skip


def _made_up(folder: Path, index: int, size: int, state: FileState) -> FileStatus:
    path = folder / f"{folder.name}_replay_2026.{index % 12 + 1:02d}-{index % 28 + 1:02d}.mp4"
    stream = VideoStream(0, "h264", 2560, 1440, 120.0, 30_100_000, "yuv420p", None)
    info = MediaInfo(path, "mov,mp4", size * 8 / 30_300_000, size, 30_300_000, (stream,), (), {})
    video = VideoFile(path, folder, size, 1_790_000_000_000_000_000 + index)
    analysis = judge(video, info, get_preset("balanced"))
    copy = int(size * 0.6)
    if state is FileState.COMPRESSED:
        return FileStatus(analysis, state, "verified", Path("C:/out/x.mp4"), copy)
    if state is FileState.REPLACED:
        return FileStatus(analysis, state, "held", original_bytes=int(size * 1.7))
    return FileStatus(analysis, state, "a reason")
