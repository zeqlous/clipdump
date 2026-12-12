"""The library overview behind the GUI's Library page: per-file status and per-game totals."""

from __future__ import annotations

import dataclasses
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from clipdump.core import hwdetect
from clipdump.core.analyze import FileAnalysis
from clipdump.core.batch import BatchError, BatchOptions, FileResult, Status, run_batch
from clipdump.core.cancel import Cancelled, CancelToken
from clipdump.core.encoder import EncodeOptions
from clipdump.core.overview import FileState, FileStatus, build_overview, decide, summarize
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.scan import VideoFile, output_path
from clipdump.core.vault import Fingerprint, LastOutcome, Vault, default_vault_path, path_key
from clipdump.core.verify import VerifyOptions

OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)
BALANCED = get_preset("balanced")
WHEN = datetime(2026, 12, 1, tzinfo=UTC)


def video(name: str = "Game/a.mp4", size: int = 1000) -> VideoFile:
    return VideoFile(Path("/lib") / name, Path("/lib"), size, 5)


def analysis(**kwargs: object) -> FileAnalysis:
    return FileAnalysis(video(), **kwargs)  # type: ignore[arg-type]


def last(status: str, *, size: int = 1000, mtime: int = 5) -> LastOutcome:
    fp = Fingerprint(path_key(video().path), size, mtime)
    return LastOutcome(fp, status, "ffmpeg broke", "archive", "qsv", WHEN)


def test_a_relative_output_folder_is_made_absolute(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert build_overview(library, "out", BALANCED).out_dir == (tmp_path / "out").resolve()


# --- decide (pure) ------------------------------------------------------------------------------


def test_replaced_wins_over_everything() -> None:
    status = decide(analysis(error="bad"), replaced=True, existing=None, last=last("failed"))
    assert status.state is FileState.REPLACED


def test_the_filesystem_decides_compressed_not_the_vault() -> None:
    done = FileResult(video(), Status.RESUMED, output=Path("/out/a.mp4"), output_bytes=400)
    status = decide(analysis(), replaced=False, existing=done, last=last("failed"))
    assert (status.state, status.output_bytes) == (FileState.COMPRESSED, 400)
    # The vault saying "compressed" without an output on disk counts for nothing.
    status = decide(analysis(), replaced=False, existing=None, last=last("compressed"))
    assert status.state is FileState.TO_DO


def test_conflicts_and_unreadable_sources() -> None:
    clash = FileResult(video(), Status.CONFLICT, "another file is there")
    assert decide(analysis(), replaced=False, existing=clash, last=None).state is (
        FileState.CONFLICT
    )
    unreadable = decide(analysis(error="bad"), replaced=False, existing=None, last=None)
    assert (unreadable.state, unreadable.detail) == (FileState.UNREADABLE, "bad")


def test_skip_then_vault_history() -> None:
    skipped = decide(analysis(skip="already HEVC"), replaced=False, existing=None, last=None)
    assert skipped.state is FileState.SKIPPED
    larger = decide(analysis(), replaced=False, existing=None, last=last("larger"))
    assert larger.state is FileState.LARGER and "archive/qsv" in larger.detail
    failed = decide(analysis(), replaced=False, existing=None, last=last("failed"))
    assert failed.state is FileState.FAILED and "ffmpeg broke" in failed.detail


def test_history_of_another_file_version_is_ignored() -> None:
    edited = last("larger", mtime=99)  # the file changed since that attempt
    assert decide(analysis(), replaced=False, existing=None, last=edited).state is FileState.TO_DO


def test_summarize_counts_states_and_sizes_per_game() -> None:
    def status(name: str, size: int, state: FileState, saving: int = 0) -> FileStatus:
        a = FileAnalysis(video(name, size), estimated_bytes=size - saving)
        return FileStatus(a, state)

    rows = summarize(
        [
            status("A/1.mp4", 100, FileState.COMPRESSED),
            status("A/2.mp4", 300, FileState.TO_DO, saving=120),
            status("A/3.mp4", 50, FileState.LARGER, saving=10),  # no saving counted
            status("B/1.mp4", 200, FileState.REPLACED),
            status("B/2.mp4", 10, FileState.CONFLICT),
            status("B/3.mp4", 10, FileState.UNREADABLE),
            status("B/4.mp4", 10, FileState.SKIPPED),
        ]
    )
    a, b = rows
    assert (a.game, a.files, a.size_bytes, a.estimated_saving) == ("A", 3, 450, 120)
    assert (a.compressed, a.compressed_bytes, a.to_do, a.larger) == (1, 100, 1, 1)
    assert a.compressed_share == pytest.approx(100 / 450)
    assert (b.compressed, b.compressed_bytes, b.failed, b.skipped) == (1, 200, 2, 1)


# --- build_overview (real files) ----------------------------------------------------------------


def tree(folder: Path) -> dict[str, int]:
    return {p.relative_to(folder).as_posix(): p.stat().st_mtime_ns for p in folder.rglob("*")}


def test_overview_of_a_partly_compressed_library(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:
        run_batch(library, out, OPTIONS, vault=vault, only=[library / "Game One" / "clip a.mp4"])
    # Something else sits where another file's output would go.
    clash = output_path(VideoFile(library / "Game One" / "clip b.mp4", library, 0, 0), out)
    clash.write_bytes(b"not this clip's output")
    before_lib, before_out = tree(library), tree(out)

    vault = Vault.open_readonly(default_vault_path(out))
    assert vault is not None
    with vault:
        overview = build_overview(library, out, BALANCED, vault=vault)

    states = {f.video.relative.as_posix(): f.state for f in overview.files}
    assert states == {
        "Already Small/tiny hevc.mp4": FileState.SKIPPED,
        "Game One/clip a.mp4": FileState.COMPRESSED,
        "Game One/clip b.mp4": FileState.CONFLICT,
        "Ünïcode Game/клип 剪辑.mp4": FileState.TO_DO,
    }
    game_one = next(g for g in overview.games if g.game == "Game One")
    assert (game_one.files, game_one.compressed, game_one.failed) == (2, 1, 1)
    first = overview.files_of("Game One")[0]
    assert first.codec == "h264" and first.bitrate is not None and first.output is not None
    assert overview.library_root == library.resolve()
    assert overview.vault_warning is None
    assert (tree(library), tree(out)) == (before_lib, before_out)  # wrote nothing


def test_overview_without_a_vault_or_output_folder(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "never-created"
    overview = build_overview(library, out, BALANCED)
    assert {f.state for f in overview.files} == {FileState.TO_DO, FileState.SKIPPED}
    assert not out.exists()  # not even the library-root marker
    assert sum(g.estimated_saving for g in overview.games) > 0


def test_overview_rejects_bad_paths(library: Path) -> None:
    with pytest.raises(BatchError, match="different"):
        build_overview(library, library, BALANCED)


def test_overview_can_be_cancelled(library: Path, tmp_path: Path) -> None:
    token = CancelToken()
    with pytest.raises(Cancelled):
        build_overview(
            library, tmp_path / "out", BALANCED, on_file=lambda *_: token.cancel(), cancel=token
        )


def test_latest_outcomes_keeps_the_newest_compress_result_per_file(tmp_path: Path) -> None:
    from clipdump.core.vault import Outcome

    fp = Fingerprint("c:/lib/game/a.mp4", 1000, 5)

    def outcome(status: str) -> Outcome:
        return Outcome(fp, "Game", "Game/a.mp4", status, "archive", "cpu", "k", detail=status)

    with Vault.open(tmp_path / "v.db") as vault:
        run = vault.start_run(source_root="c:/lib", out_dir="c:/out", preset="archive",
                              encoder="cpu", audio="all")  # fmt: skip
        vault.record_outcome(run, outcome("failed"))
        vault.record_outcome(run, outcome("larger"))
        vault.record_outcome(run, dataclasses.replace(outcome("replaced"), preset="replace"))
        latest = vault.latest_outcomes()
    assert list(latest) == ["c:/lib/game/a.mp4"]
    assert latest["c:/lib/game/a.mp4"].status == "larger"  # the quarantine log is left out


def test_missing_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hwdetect.shutil, "which", lambda name: None if name == "ffprobe" else name)
    assert hwdetect.missing_tools() == ["ffprobe"]
    monkeypatch.setattr(hwdetect.shutil, "which", lambda name: name)
    assert hwdetect.missing_tools() == []


def test_stale_output_mtime_is_a_conflict(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    run_batch(library, out, OPTIONS, only=[library / "Game One" / "clip a.mp4"])
    target = output_path(VideoFile(library / "Game One" / "clip a.mp4", library, 0, 0), out)
    os.utime(target, (1_800_000_000, 1_800_000_000))
    overview = build_overview(library, out, BALANCED)
    states = {f.video.path.name: f.state for f in overview.files}
    assert states["clip a.mp4"] is FileState.CONFLICT
