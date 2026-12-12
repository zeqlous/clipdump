"""core/lock.py: two runs never share an output folder or a quarantine (review H2)."""

from __future__ import annotations

import dataclasses
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from pathlib import Path

import pytest

from clipdump.core.batch import BatchOptions, Status, run_batch
from clipdump.core.encoder import EncodeOptions
from clipdump.core.lock import LOCK_FILENAME, LockError, folder_lock, lock_path, output_lock
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.quarantine import (
    Candidate,
    ReplacePlan,
    confirm_and_replace,
    confirm_and_set_retention,
    load_retention,
    purge,
    quarantine_root,
    restore,
    retention_preview,
    save_retention,
)
from clipdump.core.sources import resolve_scope, save_layout
from clipdump.core.verify import VerifyOptions

Held = Callable[..., AbstractContextManager[None]]  # the `held_elsewhere` fixture
OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)
# Takes the lock file argv[1], reports its PID, and holds the lock for argv[2] seconds.
HOLDER = """
import os, sys, time
from pathlib import Path
from clipdump.core.lock import folder_lock
path = Path(sys.argv[1])
with folder_lock(path, path.parent, "compress"):
    print(os.getpid(), flush=True)
    time.sleep(float(sys.argv[2]))
"""


@contextmanager
def other_process(lock_file: Path) -> Iterator[int]:
    """A separate Python process that holds `lock_file`. Yields its PID."""
    with subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(lock_file), "120"], stdout=subprocess.PIPE, text=True
    ) as proc:
        assert proc.stdout is not None
        # Not `proc.pid`: in a venv, python.exe is a launcher that starts the real one.
        pid = int(proc.stdout.readline())
        try:
            yield pid
        finally:
            with suppress(OSError):  # already gone if the test killed it
                os.kill(pid, signal.SIGTERM)


def refusal(out: Path) -> str | None:
    """The message a run on this thread gets if it asks for the lock now; None if it is free."""
    try:
        with output_lock(out, "replace"):
            return None
    except LockError as exc:
        return str(exc)


def free(out: Path) -> bool:
    return refusal(out) is None


# --- The lock itself ---


def test_another_process_is_refused_and_named(tmp_path: Path) -> None:
    with other_process(lock_path(tmp_path)) as pid:
        message = refusal(tmp_path)
        assert message is not None
        assert f"another clipdump run is using {tmp_path.resolve()}" in message
        assert f"(compress, PID {pid} on " in message


def test_the_lock_of_a_killed_process_is_taken_over(tmp_path: Path) -> None:
    with other_process(lock_path(tmp_path)) as pid:
        os.kill(pid, signal.SIGTERM)  # no cleanup runs, as in a crash
    assert json.loads(lock_path(tmp_path).read_text(encoding="utf-8"))["pid"] == pid  # left over
    with output_lock(tmp_path, "compress"):
        owner = json.loads(lock_path(tmp_path).read_text(encoding="utf-8"))
        assert owner["pid"] == os.getpid()


@pytest.mark.parametrize("content", ["", "not json", f'{{"pid": {os.getpid()}}}'])
def test_a_leftover_file_is_not_a_lock(tmp_path: Path, content: str) -> None:
    """Whatever it says, even a PID that is running now: only the system's lock counts."""
    lock_path(tmp_path).parent.mkdir()
    lock_path(tmp_path).write_text(content, encoding="utf-8")
    assert free(tmp_path)


def test_another_thread_of_the_app_is_refused(tmp_path: Path, held_elsewhere: Held) -> None:
    with held_elsewhere(tmp_path, "compress"):
        message = refusal(tmp_path)
        assert message is not None
        assert "already working on" in message and "(compress)" in message
        assert free(tmp_path / "another folder")
    assert free(tmp_path)


def test_one_thread_may_take_it_again_and_keeps_it_until_the_outer_end(tmp_path: Path) -> None:
    with output_lock(tmp_path, "compress"):
        with output_lock(tmp_path, "compress"):
            pass
        other = subprocess.run(
            [sys.executable, "-c", HOLDER, str(lock_path(tmp_path)), "0"],
            capture_output=True,
            text=True,
        )
        assert other.returncode != 0 and "another clipdump run is using" in other.stderr
    assert free(tmp_path)


def test_an_error_inside_releases_it(tmp_path: Path) -> None:
    with pytest.raises(KeyboardInterrupt), output_lock(tmp_path, "compress"):
        raise KeyboardInterrupt
    assert free(tmp_path)


def test_relative_and_absolute_names_are_one_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_elsewhere: Held
) -> None:
    monkeypatch.chdir(tmp_path)
    with held_elsewhere(tmp_path / "out"):
        assert not free(Path("out"))


def test_a_lock_file_that_cannot_be_made_is_a_plain_error(tmp_path: Path) -> None:
    (tmp_path / ".clipdump").write_text("a file where the folder goes")
    assert "could not create the lock file" in (refusal(tmp_path) or "")


# --- What takes it in the core ---


def test_compress_is_refused_while_the_output_folder_is_in_use(
    library: Path, tmp_path: Path, held_elsewhere: Held
) -> None:
    out = tmp_path / "out"
    with held_elsewhere(out):
        with pytest.raises(LockError):
            run_batch(library, out, OPTIONS)
        assert [p.name for p in out.rglob("*") if p.is_file()] == [LOCK_FILENAME]
        dry = run_batch(library, out, dataclasses.replace(OPTIONS, dry_run=True))
        assert dry.count(Status.PLANNED) == 3  # only reads, so it is allowed


def test_the_quarantine_is_locked_for_every_output_folder(tmp_path: Path) -> None:
    """Two output folders can share a game, and so its quarantine and manifest. With several
    games, one busy quarantine is enough to leave all of them alone."""
    out = tmp_path / "out"
    games = [(tmp_path / "lib" / name).resolve() for name in ("A", "B")]
    for game in games:
        quarantine_root(game).mkdir(parents=True)
        (game / "clip.mp4").write_bytes(b"x")
    save_layout(resolve_scope(out, tmp_path / "lib").layout)
    save_retention(out, 30)
    preview = retention_preview(out, 1)
    candidates = tuple(
        Candidate(g, g.name, g / "clip.mp4", out / "c.mp4", g / "clip.mp4", g / "q", 1, 1, 1)
        for g in games
    )
    with other_process(quarantine_root(games[1]) / LOCK_FILENAME):
        with pytest.raises(LockError):
            confirm_and_replace(ReplacePlan(out, candidates, ()), confirm=lambda r: r.word)
        with pytest.raises(LockError):
            restore(out, None)
        with pytest.raises(LockError):
            purge(out)
        with pytest.raises(LockError):
            confirm_and_set_retention(out, 1, preview, confirm=None)
        assert load_retention(out) == 30
        assert purge(out, dry_run=True).results == ()  # only reads
        assert all((g / "clip.mp4").read_bytes() == b"x" for g in games)
        with folder_lock(quarantine_root(games[0]) / LOCK_FILENAME, games[0], "test"):
            pass  # the first one was let go again


def test_restore_without_a_quarantine_creates_nothing(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "out").mkdir()
    assert restore(tmp_path / "out", None) == []
    assert list((tmp_path / "lib").iterdir()) == list((tmp_path / "out").iterdir()) == []
