"""Cancelling through a CancelToken: same guarantees as Ctrl+C (invariant 3).

Every test checks the two things a cancel must leave behind: no partial file (or temporary
folder), and no ffmpeg/ffprobe process still running. Processes are tracked by recording
every Popen the core starts.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from clipdump.core.analyze import analyze_library
from clipdump.core.batch import BatchHooks, BatchOptions, Status, run_batch
from clipdump.core.cancel import Cancelled, CancelToken, stop_on_cancel
from clipdump.core.compile import compile_clips, plan_compile
from clipdump.core.encoder import EncodeOptions, Progress, run_ffmpeg
from clipdump.core.export import export
from clipdump.core.job import JobHooks
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.trim import trim
from clipdump.core.verify import VerifyOptions, decode_video

FAST = EncodeOptions(get_preset("archive"), Encoder.CPU)
OPTIONS = BatchOptions(encode=FAST, verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0))
# An encode that never ends on its own: synthetic video to nowhere.
ENDLESS = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30", "-f", "null", "-"]


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[str]]:
    """Every process started through subprocess (Popen and run) during the test."""
    started: list[subprocess.Popen[str]] = []
    real = subprocess.Popen

    class Recording(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    return started


def all_ended(procs: list[subprocess.Popen[str]]) -> bool:
    return bool(procs) and all(p.poll() is not None for p in procs)


def debris(folder: Path) -> list[Path]:
    """Partial files and clipdump temp folders anywhere under `folder`."""
    return [
        p
        for p in folder.rglob("*")
        if p.name.endswith(".partial") or p.name.startswith(".clipdump-compile-")
    ]


def cancel_on_first_progress(token: CancelToken) -> Callable[[Progress], None]:
    def on_progress(_update: Progress) -> None:
        token.cancel()

    return on_progress


# --- The token and the process watcher ----------------------------------------------------------


def test_token_starts_clear_and_stays_cancelled() -> None:
    token = CancelToken()
    assert not token.cancelled
    token.raise_if_cancelled()  # no-op
    token.cancel()
    assert token.cancelled
    with pytest.raises(Cancelled):
        token.raise_if_cancelled()


def test_cancelled_is_not_an_ordinary_exception() -> None:
    """Like KeyboardInterrupt, so `except Exception` (one failed file never stops a batch)
    can't swallow it."""
    assert not issubclass(Cancelled, Exception)
    assert issubclass(Cancelled, BaseException)


@pytest.mark.slow
def test_run_ffmpeg_stops_an_endless_encode(spawned: list[subprocess.Popen[str]]) -> None:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    token = CancelToken()
    threading.Timer(0.5, token.cancel).start()
    started = time.monotonic()
    with pytest.raises(Cancelled):
        run_ffmpeg([ffmpeg, "-hide_banner", "-progress", "pipe:1", *ENDLESS], cancel=token)
    assert time.monotonic() - started < 10
    assert all_ended(spawned)


@pytest.mark.slow
def test_a_silent_process_is_stopped_too(spawned: list[subprocess.Popen[str]]) -> None:
    """No progress output at all (like a long verify decode): the watcher still stops it."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    token = CancelToken()
    threading.Timer(0.5, token.cancel).start()
    started = time.monotonic()
    with (
        pytest.raises(Cancelled),
        subprocess.Popen(
            [ffmpeg, "-hide_banner", "-loglevel", "error", *ENDLESS],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc,
        stop_on_cancel(proc, token),
    ):
        proc.communicate()
    assert time.monotonic() - started < 10
    assert all_ended(spawned)


def test_an_ffmpeg_behind_a_launcher_is_stopped_too() -> None:
    """Chocolatey's ffmpeg.exe only starts the real one. Stopping just the launcher would leave
    the real ffmpeg writing, and clipdump waiting for its output."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    launcher = [sys.executable, "-c", "import subprocess, sys; subprocess.call(sys.argv[1:])"]
    # Real time and 20 seconds at most, so that a failure ends by itself instead of hanging.
    endless = ["-re", *ENDLESS[:4], "-t", "20", *ENDLESS[4:]]
    token = CancelToken()
    started = time.monotonic()
    with pytest.raises(Cancelled):
        run_ffmpeg(
            [*launcher, ffmpeg, "-hide_banner", "-progress", "pipe:1", *endless],
            on_progress=cancel_on_first_progress(token),  # so the real ffmpeg is running
            cancel=token,
        )
    assert time.monotonic() - started < 12


@pytest.mark.slow
def test_a_cancel_before_the_process_ends_wins_over_its_result(
    spawned: list[subprocess.Popen[str]], clip_single_audio: Path
) -> None:
    """Even a process that finished fine reports Cancelled if the token was set meanwhile."""
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        decode_video(clip_single_audio, cancel=token)
    assert all_ended(spawned)


@pytest.mark.slow
def test_without_a_token_nothing_changes(clip_single_audio: Path) -> None:
    assert decode_video(clip_single_audio).ok


# --- compress -----------------------------------------------------------------------------------


@pytest.mark.slow
def test_cancelled_compress_during_encode(
    library: Path, tmp_path: Path, spawned: list[subprocess.Popen[str]]
) -> None:
    out = tmp_path / "out"
    token = CancelToken()
    hooks = BatchHooks(on_progress=cancel_on_first_progress(token), cancel=token)

    result = run_batch(library, out, OPTIONS, hooks)

    assert result.interrupted  # exactly what Ctrl+C reports
    # The file being encoded is not reported at all (only the skipped one listed before it).
    assert [r.status for r in result.results] == [Status.SKIPPED]
    assert debris(out) == []
    assert not any(p.suffix == ".mp4" for p in out.rglob("*"))
    assert all_ended(spawned)


@pytest.mark.slow
def test_cancelled_compress_during_verify(
    library: Path, tmp_path: Path, spawned: list[subprocess.Popen[str]]
) -> None:
    out = tmp_path / "out"
    token = CancelToken()
    hooks = BatchHooks(on_verify=lambda _video: token.cancel(), cancel=token)

    result = run_batch(library, out, OPTIONS, hooks)

    assert result.interrupted
    assert debris(out) == []
    assert not any(p.suffix == ".mp4" for p in out.rglob("*"))
    assert all_ended(spawned)


def test_cancel_between_files_stops_before_the_next(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    token = CancelToken()
    hooks = BatchHooks(on_result=lambda _r: token.cancel(), cancel=token)

    result = run_batch(library, out, OPTIONS, hooks)

    assert result.interrupted
    assert len(result.results) == 1  # the first file finished; nothing after it started
    assert debris(out) == []


def test_cancelled_scan_raises_and_writes_nothing(library: Path) -> None:
    token = CancelToken()
    seen: list[int] = []

    def on_file(index: int, _total: int, _video: object) -> None:
        seen.append(index)
        token.cancel()

    with pytest.raises(Cancelled):
        analyze_library(library, get_preset("balanced"), on_file=on_file, cancel=token)
    assert seen == [1]


# --- trim, export, compile ----------------------------------------------------------------------


@pytest.mark.slow
@pytest.mark.parametrize("precise", [False, True], ids=["lossless", "precise"])
def test_cancelled_trim(
    tmp_path: Path,
    clip_keyframes: Path,
    spawned: list[subprocess.Popen[str]],
    precise: bool,
) -> None:
    token = CancelToken()
    hooks = JobHooks(on_progress=cancel_on_first_progress(token), cancel=token)
    final = tmp_path / "cut.mp4"
    with pytest.raises(Cancelled):
        trim(clip_keyframes, final, 1.0, 4.0, precise=FAST if precise else None, hooks=hooks)
    assert not final.exists()
    assert debris(tmp_path) == []
    assert all_ended(spawned)


@pytest.mark.slow
def test_cancelled_export(
    tmp_path: Path, clip_single_audio: Path, spawned: list[subprocess.Popen[str]]
) -> None:
    token = CancelToken()
    hooks = JobHooks(on_progress=cancel_on_first_progress(token), cancel=token)
    final = tmp_path / "small.mp4"
    with pytest.raises(Cancelled):
        export(clip_single_audio, final, 1_000_000, hooks=hooks)
    assert not final.exists()
    assert debris(tmp_path) == []
    assert all_ended(spawned)


@pytest.mark.slow
def test_cancelled_export_during_verify(
    tmp_path: Path, clip_single_audio: Path, spawned: list[subprocess.Popen[str]]
) -> None:
    token = CancelToken()

    def on_stage(label: str, _seconds: float) -> None:
        if label == "verifying":
            token.cancel()  # the stage checkpoint itself raises, before any decode starts

    final = tmp_path / "small.mp4"
    with pytest.raises(Cancelled):
        export(clip_single_audio, final, 1_000_000, hooks=JobHooks(on_stage=on_stage, cancel=token))
    assert not final.exists()
    assert debris(tmp_path) == []
    assert all_ended(spawned)


@pytest.mark.slow
@pytest.mark.parametrize("max_size", [None, 2_000_000], ids=["join", "join-and-export"])
def test_cancelled_compile(
    tmp_path: Path,
    clip_single_audio: Path,
    clip_two_audio: Path,
    spawned: list[subprocess.Popen[str]],
    max_size: int | None,
) -> None:
    token = CancelToken()
    hooks = JobHooks(on_progress=cancel_on_first_progress(token), cancel=token)
    final = tmp_path / "joined.mp4"
    plan = plan_compile([clip_single_audio, clip_two_audio])  # mismatched: re-encode
    with pytest.raises(Cancelled):
        compile_clips(plan, final, FAST, max_size=max_size, hooks=hooks)
    assert not final.exists()
    assert debris(tmp_path) == []
    assert all_ended(spawned)
