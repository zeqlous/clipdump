"""gui/check.py, what the built exe runs to test itself, and the app's icon. The exe itself is
built and checked by tools/build-exe.ps1."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, QSettings, QSize, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core.cancel import Cancelled
from clipdump.gui import app, check, dialogs, theme


@pytest.mark.slow
def test_every_check_passes(qtbot: QtBot, tmp_path: Path) -> None:
    report = tmp_path / "report.txt"
    code = check.run(report)
    lines = report.read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if not line.startswith("ok ")] == []
    assert code == 0 and len(lines) == 7


def test_a_problem_is_reported_and_fails_the_build(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check, "missing_tools", lambda: ["ffprobe"])
    monkeypatch.setattr(theme, "ICONS", tmp_path)  # as if they had not been packed
    report = tmp_path / "report.txt"
    assert check.run(report) == 1
    text = report.read_text(encoding="utf-8")
    assert "FAILED  icons: only 1 icons" in text
    assert "FAILED  ffmpeg: ffprobe not found on PATH" in text
    assert "ok      pages" in text  # one failed check does not stop the others


def test_nothing_stays_in_the_temp_folder(tmp_path: Path) -> None:
    """In a process of its own: Qt writes settings that are not saved yet when the program ends, and
    makes the deleted temp folder again for it. Without ffmpeg nothing saves them earlier."""
    temp, report = tmp_path / "temp", tmp_path / "report.txt"
    temp.mkdir()
    windows = os.environ.get("SYSTEMROOT", "C:\\Windows")
    env = {**os.environ, "TEMP": str(temp), "TMP": str(temp), "PATH": f"{windows}\\System32"}
    command = [sys.executable, "-m", "clipdump.gui", "--check", str(report)]
    assert subprocess.run(command, env=env, timeout=60, check=False).returncode == 1
    assert "not found on PATH" in report.read_text(encoding="utf-8")
    assert list(temp.iterdir()) == []


def test_the_exe_may_not_use_a_python_on_this_pc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "clipdump.exe"))
    with pytest.raises(check.CheckFailed, match="outside the app's folder"):
        check.packed()


def test_an_exe_without_its_version_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "__version__", "0.0.0+unknown")
    with pytest.raises(check.CheckFailed, match="version is missing"):
        check.packed()


def test_ffmpeg_must_start_without_a_console_and_our_dlls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "missing_tools", lambda: [])
    monkeypatch.setattr(check, "own_dll_folder", lambda: "C:/clipdump")
    with pytest.raises(check.CheckFailed, match="DLLs from C:/clipdump"):
        check.ffmpeg_start()
    monkeypatch.setattr(check, "own_dll_folder", lambda: "")
    monkeypatch.setattr(check, "has_console", lambda: True)
    assert check.ffmpeg_start()  # run by Python: a console is fine
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    with pytest.raises(check.CheckFailed, match="console window"):
        check.ffmpeg_start()


def test_a_cancel_that_leaves_a_file_behind_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def encode(_clip: Path, out: Path, *_args: object, **_kwargs: object) -> None:
        out.with_name(out.name + ".partial").write_bytes(b"x")
        raise Cancelled

    monkeypatch.setattr(check, "encode", encode)
    with pytest.raises(check.CheckFailed, match=r"left behind: \['copy\.mp4\.partial'\]"):
        check.cancel(tmp_path / "clip.mp4", tmp_path)


def test_a_clip_that_does_not_play_fails(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check, "PATIENCE", 0.5)
    clip = tmp_path / "broken.mp4"
    clip.write_bytes(b"not a video")
    with pytest.raises(check.CheckFailed, match=r"broken\.mp4 was not opened"):
        check.preview(clip)


def test_checking_does_not_start_the_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It must not touch the settings, the library or the lock of an app that is open."""
    asked: list[Path] = []

    def run(report: Path) -> int:
        asked.append(report)
        return 0

    def refuse(*_args: object) -> None:
        raise AssertionError("the app was started")

    monkeypatch.setattr(check, "run", run)
    monkeypatch.setattr(app, "open_settings", refuse)
    monkeypatch.setattr(app, "OneWindow", refuse)
    private: list[bool] = []
    monkeypatch.setattr(app, "keep_own_dlls_private", lambda: private.append(True))
    assert app.main(["clipdump.exe", "--check", str(tmp_path / "r.txt")]) == 0
    assert asked == [tmp_path / "r.txt"]
    assert private == [True]  # before anything can start ffmpeg


class FakeLock(QObject):
    """Stands in for OneWindow."""

    asked = Signal(object)
    first = True
    made: list[FakeLock]

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path, self.clips, self.released = path, list[Path](), False
        self.made.append(self)

    def is_first(self, clips: list[Path]) -> bool:
        self.clips = clips
        return self.first

    def release(self) -> None:
        self.released = True


class FakeWindow:
    made: list[FakeWindow]

    def __init__(self, _session: object, *, profile: str) -> None:
        self.profile, self.shown = profile, False
        self.opened: list[object] = []
        self.again: list[object] = []
        self.made.append(self)

    def show(self) -> None:
        self.shown = True

    def open_clips(self, clips: object) -> None:
        self.opened.append(clips)

    def started_again(self, clips: object) -> None:
        self.again.append(clips)


@pytest.mark.parametrize(
    ("first", "profile"), [(True, ""), (True, "test"), (False, "")], ids=["usual", "test", "second"]
)
def test_starting_the_app(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: bool, profile: str
) -> None:
    """How `main` ties the one window, the clips it was given and the window together."""
    ini = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    monkeypatch.setattr(app, "open_settings", lambda _profile: ini)
    monkeypatch.setattr(app, "_own_taskbar_button", lambda: None)
    monkeypatch.setattr(app, "missing_tools", lambda: [])
    monkeypatch.setattr(app, "OneWindow", FakeLock)
    monkeypatch.setattr(app, "MainWindow", FakeWindow)
    monkeypatch.setattr(FakeLock, "first", first)
    monkeypatch.setattr(FakeLock, "made", [], raising=False)
    monkeypatch.setattr(FakeWindow, "made", [], raising=False)
    monkeypatch.setattr(theme, "install", lambda *_args: None)
    monkeypatch.setattr(dialogs, "install_excepthook", lambda: None)
    clip, later = tmp_path / "a.mp4", (tmp_path / "b.mp4",)

    def run_app(*_args: object) -> int:
        FakeLock.made[0].asked.emit(later)  # a second start, while the app is open
        return 7

    monkeypatch.setattr(QApplication, "exec", run_app)
    arguments = ["clipdump-gui", *(["--profile", profile] if profile else []), str(clip)]
    code = app.main(arguments)
    (lock,) = FakeLock.made
    assert lock.path == tmp_path / f"window-{profile or 'main'}.lock" and lock.clips == [clip]
    if not first:  # the first window has the clip: no second one
        assert code == 0 and FakeWindow.made == []
        return
    (window,) = FakeWindow.made
    assert code == 7 and window.shown and window.profile == profile
    assert window.opened == [[clip]] and window.again == [later]
    assert lock.released


def test_the_app_icon_has_every_size_windows_asks_for(qtbot: QtBot) -> None:
    icon = QIcon(str(theme.APP_ICON))
    sizes = (16, 20, 24, 32, 40, 48, 64, 128, 256)
    assert {(s.width(), s.height()) for s in icon.availableSizes()} == {(n, n) for n in sizes}
    for size in sizes:
        picture = icon.pixmap(QSize(size, size), 1.0).toImage()
        assert picture.pixelColor(0, 0).alpha() < 128  # the corners are round
        assert picture.pixelColor(size // 2, size // 2).lightness() > 200  # the play sign
