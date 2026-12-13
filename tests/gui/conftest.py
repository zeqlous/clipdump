"""Fixtures for GUI tests (pytest-qt, rendered offscreen; see tests/conftest.py).

Settings go to a temporary INI file, never the user's registry. Every message box is
replaced by a recorder, so a test never blocks on a dialog and can check what was shown.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QWidget

from clipdump.core import setup
from clipdump.core.analyze import judge
from clipdump.core.overview import FileState, FileStatus, LibraryOverview, summarize
from clipdump.core.presets import get_preset
from clipdump.core.probe import MediaInfo, VideoStream
from clipdump.core.scan import VideoFile
from clipdump.core.sources import Kind, Layout, Source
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
