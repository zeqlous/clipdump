"""gui/check.py, what the built exe runs to test itself, and the app's icon. The exe itself is
built and checked by tools/build-exe.ps1."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QSize
from PySide6.QtGui import QIcon
from pytestqt.qtbot import QtBot

from clipdump.gui import app, check, theme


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
    assert app.main(["clipdump.exe", "--check", str(tmp_path / "r.txt")]) == 0
    assert asked == [tmp_path / "r.txt"]


def test_the_app_icon_has_every_size_windows_asks_for(qtbot: QtBot) -> None:
    icon = QIcon(str(theme.APP_ICON))
    sizes = (16, 20, 24, 32, 40, 48, 64, 128, 256)
    assert {(s.width(), s.height()) for s in icon.availableSizes()} == {(n, n) for n in sizes}
    for size in sizes:
        picture = icon.pixmap(QSize(size, size), 1.0).toImage()
        assert picture.pixelColor(0, 0).alpha() < 128  # the corners are round
        assert picture.pixelColor(size // 2, size // 2).lightness() > 200  # the play sign
