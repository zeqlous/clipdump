"""Shared pytest fixtures: tiny synthetic clips generated with FFmpeg.

Nothing here is checked into git. Clips are generated once per test session into
pytest's temp directory, so the repo stays small and every run is reproducible.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import pytest

from clipdump.core.lock import output_lock

# GUI tests render offscreen: no windows pop up, and CI has no display. Set before Qt loads.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# The offscreen platform has no fonts of its own: without this every letter is a wide box, and
# the tests that check that no text is cut off would measure those.
_FONTS = Path(os.environ.get("WINDIR", "C:\\Windows")) / "Fonts"
if _FONTS.is_dir():
    os.environ.setdefault("QT_QPA_FONTDIR", str(_FONTS))


class _NoInput(io.StringIO):
    """stdin for tests: reading it would wait for a person, so it fails at once instead."""

    def read(self, size: int | None = -1, /) -> str:
        raise AssertionError("a test read from stdin; give it an answer (monkeypatch input)")

    def readline(self, size: int | None = -1, /) -> str:
        raise AssertionError("a test read from stdin; give it an answer (monkeypatch input)")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Tests that change something outside pytest's temp folder run only when asked for by
    marker. A plain `-m "not slow"` must not count as asking, so the name is looked for."""
    asked = str(config.getoption("-m"))
    if "recycle_bin" in asked and "not recycle_bin" not in asked:
        return
    skip = pytest.mark.skip(reason="uses the real Recycle Bin; run with -m recycle_bin")
    for item in items:
        if item.get_closest_marker("recycle_bin") is not None:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def no_waiting_for_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """`input()` reads stdin, so stdin never waits for a person. A test that needs an answer
    patches `input` or `sys.stdin` itself (a later monkeypatch wins; Typer's CliRunner swaps
    stdin for its own `input=` while it runs)."""
    monkeypatch.setattr(sys, "stdin", _NoInput())


# 2024-01-15 12:00:00 UTC. Deliberately old, so tests can tell "mtime preserved"
# apart from "mtime is now".
FIXTURE_MTIME = 1_705_320_000.0

# Typical "gameplay source" stand-in: H.264, high quality (CRF 18).
H264_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"]

# Already-compressed HEVC at a low bitrate, for the skip-smart tests.
HEVC_LOW_ARGS = [
    "-c:v", "libx265", "-preset", "ultrafast", "-crf", "38", "-pix_fmt", "yuv420p",
    "-x265-params", "log-level=error",
]  # fmt: skip

# Distinct language tags per audio track, so tests can prove stream order and
# metadata survived an encode.
AUDIO_LANGUAGES = ["eng", "jpn", "fra"]


def require_tool(name: str) -> str:
    """Return the full path of an executable, or fail loudly if it is missing."""
    path = shutil.which(name)
    if path is None:
        raise RuntimeError(f"{name} was not found on PATH; the clipdump tests need FFmpeg.")
    return path


def _make_clip(
    path: Path,
    *,
    duration: float = 3.0,
    video_args: Sequence[str] = H264_ARGS,
    audio_tracks: int = 1,
    size: str = "640x360",
    fps: int = 30,
    drop_frames: str | None = None,
    video_delay: float | None = None,
    output_args: Sequence[str] = (),
) -> Path:
    """Generate a synthetic clip (testsrc2 video + sine-wave audio) at `path`.

    `drop_frames` is an ffmpeg `select` expression over the frame number `n` naming frames
    to leave out, which makes a variable-frame-rate clip like a recorder that dropped frames.
    `video_delay` starts the video that many seconds after the audio. `output_args` go just
    before the output path (for example `-output_ts_offset 10`).
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [require_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y"]
    if video_delay is not None:
        cmd.extend(["-itsoffset", str(video_delay)])
    cmd.extend(["-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}:duration={duration}"])
    for i in range(audio_tracks):
        tone = f"sine=frequency={440 * (i + 1)}:sample_rate=48000:duration={duration}"
        cmd.extend(["-f", "lavfi", "-i", tone])

    cmd.extend(["-map", "0:v"])
    for i in range(audio_tracks):
        cmd.extend(["-map", f"{i + 1}:a"])

    if drop_frames is not None:
        # passthrough keeps each frame's original timestamp, so the dropped ones leave gaps.
        cmd.extend(["-vf", f"select='not({drop_frames})'", "-fps_mode", "passthrough"])
    cmd.extend(video_args)
    cmd.extend(["-c:a", "aac", "-b:a", "96k"])
    for i in range(audio_tracks):
        cmd.extend([f"-metadata:s:a:{i}", f"language={AUDIO_LANGUAGES[i]}"])
    cmd.extend(["-metadata", "title=clipdump fixture"])
    cmd.extend(output_args)
    cmd.append(str(path))

    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        raise RuntimeError(f"Fixture generation failed:\n{' '.join(cmd)}\n{result.stderr}")

    os.utime(path, (FIXTURE_MTIME, FIXTURE_MTIME))
    return path


@contextmanager
def _held_elsewhere(out_dir: Path, action: str = "compress") -> Iterator[None]:
    """While the block runs, another thread holds the output folder's lock, as a second page of
    the app (or, to the code under test, a second clipdump) would."""
    ready, finish = threading.Event(), threading.Event()

    def hold() -> None:
        with output_lock(out_dir, action):
            ready.set()
            finish.wait(60)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert ready.wait(10)
        yield
    finally:
        finish.set()
        thread.join()


@pytest.fixture(scope="session")
def held_elsewhere() -> Callable[..., AbstractContextManager[None]]:
    """`with held_elsewhere(out, "compress"):` another run is using that output folder."""
    return _held_elsewhere


@pytest.fixture(scope="session")
def fixture_mtime() -> float:
    """The mtime every generated fixture clip is stamped with."""
    return FIXTURE_MTIME


@pytest.fixture(scope="session")
def make_clip() -> Callable[..., Path]:
    """Factory for tests that need a custom clip: make_clip(path, duration=2, ...)."""
    return _make_clip


@pytest.fixture
def codec_tag() -> Callable[[Path], str]:
    """The tag (fourcc) of a file's video, such as hvc1 or hev1."""

    def read(path: Path) -> str:
        cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0"]
        cmd += ["-show_entries", "stream=codec_tag_string", "-of", "default=nk=1:nw=1", str(path)]
        done = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        return done.stdout.strip()

    return read


@pytest.fixture(scope="session")
def clip_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Session-wide scratch directory holding the generated master clips."""
    return tmp_path_factory.mktemp("clips")


@pytest.fixture(scope="session")
def clip_single_audio(clip_dir: Path) -> Path:
    """3 s H.264 clip with one audio track (90 frames at 30 fps)."""
    return _make_clip(clip_dir / "single_audio.mp4", duration=3.0)


@pytest.fixture(scope="session")
def clip_two_audio(clip_dir: Path) -> Path:
    """4 s H.264 clip with two audio tracks (game + mic, as OBS records them)."""
    return _make_clip(clip_dir / "two_audio.mp4", duration=4.0, audio_tracks=2)


@pytest.fixture(scope="session")
def clip_hevc_low(clip_dir: Path) -> Path:
    """2 s HEVC clip at a low bitrate: should be skipped by skip-smart logic."""
    return _make_clip(clip_dir / "hevc_low.mp4", duration=2.0, video_args=HEVC_LOW_ARGS)


# Frames left out of the VFR fixture (60 fps, 1 s, frames 0..59), so there are gaps at both
# edges: the first 4 frames are missing (video starts after the audio), then a 4-frame gap
# right after the first kept frame, a 4-frame gap right before the last kept frame, and the
# last 5 frames are missing. 60 - 17 = 43 frames are kept.
VFR_DROPPED = "between(n,0,3)+between(n,5,8)+between(n,50,53)+between(n,55,59)"
VFR_FRAMES = 43
# Converted to constant 60 fps, ffmpeg fills every gap from the file's start (0, where the
# audio starts) to the end of the last kept frame (frame 54 ends at 55/60 s): 55 frames.
VFR_CFR_FRAMES = 55


@pytest.fixture(scope="session")
def clip_vfr_gaps(clip_dir: Path) -> Path:
    """1 s 60 fps H.264 clip with dropped frames at the very start and very end."""
    return _make_clip(
        clip_dir / "vfr_gaps.mp4", duration=1.0, size="320x180", fps=60, drop_frames=VFR_DROPPED
    )


@pytest.fixture
def library(
    tmp_path: Path,
    clip_single_audio: Path,
    clip_two_audio: Path,
    clip_hevc_low: Path,
) -> Path:
    """A small fake clip library, rebuilt fresh for every test that asks for it.

    Includes spaces, non-ASCII folder and file names, and a non-video file, since
    Windows paths like these are exactly where subprocess code tends to break.
    """
    root = tmp_path / "Clips Library"
    layout = {
        "Game One/clip a.mp4": clip_single_audio,
        "Game One/clip b.mp4": clip_two_audio,
        "Ünïcode Game/клип 剪辑.mp4": clip_single_audio,
        "Already Small/tiny hevc.mp4": clip_hevc_low,
    }
    for relative, master in layout.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(master, target)  # copy2 keeps the fixed mtime

    (root / "Game One" / "notes.txt").write_text("not a video\n", encoding="utf-8")
    return root


# H.264 with a keyframe every second (30 fps), so a lossless trim has somewhere to snap to.
H264_GOP30_ARGS = [*H264_ARGS, "-g", "30", "-keyint_min", "30", "-sc_threshold", "0"]


@pytest.fixture(scope="session")
def clip_keyframes(clip_dir: Path) -> Path:
    """6 s H.264 clip, two audio tracks, keyframes at 0, 1, 2, ... s (180 frames at 30 fps)."""
    return _make_clip(
        clip_dir / "keyframes.mp4", duration=6.0, audio_tracks=2, video_args=H264_GOP30_ARGS
    )
