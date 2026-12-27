"""`clipdump.exe --check report.txt`: the built app tests itself, without opening a window.

The test suite runs in Python, so it cannot notice what goes wrong only in the exe: a file or a Qt
plugin that was not packed, a console window for every ffmpeg, a Cancel that leaves ffmpeg behind.
`tools/build-exe.ps1` runs this after every build. It works in a temp folder, with settings of its
own: never the user's library, settings or window lock.
"""

from __future__ import annotations

import sys
import tempfile
import time
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QEventLoop, QSettings
from PySide6.QtGui import QIcon
from PySide6.QtMultimedia import QVideoFrame
from PySide6.QtWidgets import QApplication

from clipdump import __version__
from clipdump.core.cancel import Cancelled, CancelToken
from clipdump.core.encoder import EncodeOptions, encode
from clipdump.core.hwdetect import missing_tools
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.proc import has_console, own_dll_folder, run_process
from clipdump.gui import theme
from clipdump.gui.main_window import MainWindow
from clipdump.gui.player import ClipPlayer
from clipdump.gui.session import Session

PATIENCE = 20.0  # seconds for each thing that is waited for


class CheckFailed(Exception):
    pass


def _need(condition: object, problem: str) -> None:
    if not condition:
        raise CheckFailed(problem)


def _wait(done: Callable[[], bool], problem: str) -> None:
    """Let Qt work until `done()`."""
    until = time.monotonic() + PATIENCE
    while not done():
        _need(time.monotonic() < until, problem)
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        time.sleep(0.005)


def packed() -> str:
    """Nothing is loaded from a Python on this PC, and the version is known (it is written into
    every file clipdump makes)."""
    _need(not __version__.startswith("0.0.0"), "the version is missing")
    if not getattr(sys, "frozen", False):
        return f"version {__version__}, run by Python (not the exe)"
    home = Path(sys.executable).parent.resolve()
    files = [Path(getattr(m, "__file__", None) or "") for m in list(sys.modules.values())]
    # A relative name is a module inside the exe itself.
    outside = [str(f) for f in files if f.is_absolute() and not f.resolve().is_relative_to(home)]
    _need(not outside, f"loaded from outside the app's folder: {outside[:3]}")
    return f"version {__version__}, everything comes from {home}"


def icons() -> str:
    found = [*theme.ICONS.glob("*.svg"), theme.APP_ICON]
    _need(len(found) > 20, f"only {len(found)} icons in {theme.ICONS}")
    broken = [f.name for f in found if QIcon(str(f)).pixmap(32, 32).isNull()]
    _need(not broken, f"cannot be drawn: {broken}")
    return f"{len(found)} icons"


def pages(folder: Path) -> str:
    """Every page can be made. The window is never shown."""
    settings = QSettings(str(folder / "settings.ini"), QSettings.Format.IniFormat)
    window = MainWindow(Session(settings))
    _wait(lambda: not window.session.reading_steps, "the steps were never read")
    count = len(window.pages)
    window.close()
    settings.sync()  # written now: later, it would bring the deleted temp folder back
    return f"{count} pages"


def ffmpeg_start() -> str:
    """ffmpeg is there, and starts without a console window and without our DLLs."""
    missing = missing_tools()
    _need(not missing, f"{' and '.join(missing)} not found on PATH")
    if getattr(sys, "frozen", False):
        _need(not has_console(), "the app has a console window")
    _need(not own_dll_folder(), f"ffmpeg would load DLLs from {own_dll_folder()}")
    return "found on PATH"


def _make_clip(path: Path, seconds: int, codec: list[str]) -> Path:
    made = run_process(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=60:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=duration={seconds}",
            *codec, "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
    )  # fmt: skip
    _need(made.returncode == 0, f"ffmpeg could not make a test clip: {made.stderr.strip()}")
    return path


def preview(clip: Path) -> str:
    """The clip plays in the app's own player: pictures arrive and the time moves on."""
    player = ClipPlayer()
    player.audio.setMuted(True)
    pictures: list[bool] = []

    def arrived(frame: QVideoFrame) -> None:
        if frame.isValid() and len(pictures) < 10:
            pictures.append(not frame.toImage().isNull())

    player.video.item.videoSink().videoFrameChanged.connect(arrived)
    player.load(clip, Fraction(60))
    _wait(lambda: player.duration > 0, f"{clip.name} was not opened")
    player.player.play()
    _wait(
        lambda: len(pictures) == 10 and player.position > 0.3,
        f"{clip.name} does not play ({len(pictures)} pictures, at {player.position:.1f} s)",
    )
    player.unload()
    _need(all(pictures), f"{clip.name}: pictures arrive but cannot be read")
    return f"{clip.name} plays"


def cancel(clip: Path, folder: Path) -> str:
    """Cancel stops ffmpeg. The partial file proves it: Windows does not delete a file that a
    program still writes to."""
    token = CancelToken()
    options = EncodeOptions(get_preset("archive"), Encoder.CPU)
    started = 0.0

    def stop(_progress: object) -> None:
        nonlocal started
        started = started or time.monotonic()
        token.cancel()

    try:
        encode(clip, folder / "copy.mp4", options, on_progress=stop, cancel=token)
    except Cancelled:
        took = time.monotonic() - started
    else:
        raise CheckFailed("the encode finished although it was cancelled")
    left = [f.name for f in folder.glob("copy*")]
    _need(not left, f"left behind: {left}")
    return f"stopped after {took:.1f} s, nothing left behind"


def run(report: Path) -> int:
    """Run every check and write one line for each. 0 if all of them passed."""
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    theme.install(app)
    lines: list[str] = []

    def check(name: str, what: Callable[[], str]) -> bool:
        try:
            lines.append(f"ok      {name}: {what()}")
        except Exception as exc:  # whatever goes wrong is what the report is for
            lines.append(f"FAILED  {name}: {exc if isinstance(exc, CheckFailed) else repr(exc)}")
        return lines[-1].startswith("ok")

    # ignore_cleanup_errors: a player can hold its clip open for a moment longer.
    with tempfile.TemporaryDirectory(prefix="clipdump-check-", ignore_cleanup_errors=True) as temp:
        folder = Path(temp)
        h264, hevc = folder / "h264.mp4", folder / "hevc.mp4"
        good = check("packed", packed)
        good &= check("icons", icons)
        good &= check("pages", lambda: pages(folder))
        if check("ffmpeg", ffmpeg_start):
            fast = ["-preset", "ultrafast"]
            good &= check(
                "preview (H.264)",
                lambda: preview(_make_clip(h264, 20, ["-c:v", "libx264", *fast])),
            )
            good &= check(
                "preview (HEVC)",
                lambda: preview(_make_clip(hevc, 3, ["-c:v", "libx265", *fast, "-tag:v", "hvc1"])),
            )
            good &= check("cancel", lambda: cancel(h264, folder))
        else:
            good = False
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if good else 1
