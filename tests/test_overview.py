"""The library overview behind the GUI's Library page: per-file status and per-game totals."""

from __future__ import annotations

import dataclasses
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from clipdump.core import batch as batch_module
from clipdump.core import hwdetect
from clipdump.core import overview as overview_module
from clipdump.core import probe as probe_module
from clipdump.core.analyze import FileAnalysis, judge
from clipdump.core.batch import BatchError, BatchOptions, FileResult, Status, run_batch
from clipdump.core.cancel import Cancelled, CancelToken
from clipdump.core.encoder import EncodeOptions
from clipdump.core.overview import (
    FileState,
    FileStatus,
    Work,
    build_overview,
    decide,
    for_preset,
    summarize,
    work_in,
)
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.probe import MediaInfo, VideoStream
from clipdump.core.quarantine import Entry, State
from clipdump.core.scan import VideoFile, output_path
from clipdump.core.sources import Layout, resolve_scope, save_layout
from clipdump.core.vault import Fingerprint, LastOutcome, Vault, default_vault_path, path_key
from clipdump.core.verify import VerifyOptions

OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)
BALANCED = get_preset("balanced")
WHEN = datetime(2026, 12, 1, tzinfo=UTC)


def video(name: str = "Game/a.mp4", size: int = 1000) -> VideoFile:
    return VideoFile(Path("/lib") / name, Path("/lib") / name.split("/")[0], size, 5)


def layout_of(library: Path, out: Path) -> Layout:
    """What the app has once the folder was added (nothing written yet)."""
    return resolve_scope(out, library).layout


HELD = Entry("1", "o", "q", "r", "c", 5000, 1000, 5, "2026-12-01T00:00:00+00:00", State.REPLACED)


def analysis(**kwargs: object) -> FileAnalysis:
    return FileAnalysis(video(), **kwargs)  # type: ignore[arg-type]


def last(status: str, *, size: int = 1000, mtime: int = 5) -> LastOutcome:
    fp = Fingerprint(path_key(video().path), size, mtime)
    return LastOutcome(fp, status, "ffmpeg broke", "archive", "qsv", WHEN)


def test_a_relative_output_folder_is_made_absolute(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_layout(layout_of(library, tmp_path / "out"))
    monkeypatch.chdir(tmp_path)
    overview = build_overview("out", BALANCED)
    assert overview.out_dir == (tmp_path / "out").resolve()
    assert len(overview.files) == 4


# --- decide (pure) ------------------------------------------------------------------------------


def test_replaced_wins_over_everything() -> None:
    status = decide(analysis(error="bad"), replaced=HELD, existing=None, last=last("failed"))
    assert status.state is FileState.REPLACED
    assert (status.saved_bytes, status.original_deleted) == (4000, False)
    purged = dataclasses.replace(HELD, state=State.PURGED)
    assert decide(analysis(), replaced=purged, existing=None, last=None).original_deleted


def test_the_filesystem_decides_compressed_not_the_vault() -> None:
    done = FileResult(video(), Status.RESUMED, output=Path("/out/a.mp4"), output_bytes=400)
    status = decide(analysis(), replaced=None, existing=done, last=last("failed"))
    assert (status.state, status.output_bytes) == (FileState.COMPRESSED, 400)
    # The vault saying "compressed" without an output on disk counts for nothing.
    status = decide(analysis(), replaced=None, existing=None, last=last("compressed"))
    assert status.state is FileState.TO_DO


def test_conflicts_and_unreadable_sources() -> None:
    clash = FileResult(video(), Status.CONFLICT, "another file is there")
    assert decide(analysis(), replaced=None, existing=clash, last=None).state is (
        FileState.CONFLICT
    )
    unreadable = decide(analysis(error="bad"), replaced=None, existing=None, last=None)
    assert (unreadable.state, unreadable.detail) == (FileState.UNREADABLE, "bad")


def test_skip_then_vault_history() -> None:
    skipped = decide(analysis(skip="already HEVC"), replaced=None, existing=None, last=None)
    assert skipped.state is FileState.SKIPPED
    larger = decide(analysis(), replaced=None, existing=None, last=last("larger"))
    assert larger.state is FileState.LARGER and "archive/qsv" in larger.detail
    failed = decide(analysis(), replaced=None, existing=None, last=last("failed"))
    assert failed.state is FileState.FAILED and "ffmpeg broke" in failed.detail


def test_history_of_another_file_version_is_ignored() -> None:
    edited = last("larger", mtime=99)  # the file changed since that attempt
    assert decide(analysis(), replaced=None, existing=None, last=edited).state is FileState.TO_DO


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


def test_folders_of_one_game_are_one_row() -> None:
    """Their capitals can differ. A folder without a usable name only happens to show that one:
    it is no part of the game."""
    files = []
    for drive, name in (("a", "Rust"), ("b", "rust"), ("c", "Rust")):
        folder = Path("/", drive, name)
        clip = VideoFile(folder / "x.mp4", folder, 100, 5, name)
        files.append(FileStatus(FileAnalysis(clip), FileState.TO_DO))
    a, b, c = (f.video.game_folder for f in files)
    game, alone = summarize(files, [c])
    assert (game.game, game.folders, game.files, game.size_bytes) == ("Rust", (a, b), 2, 200)
    assert alone.folders == (c,)


# --- build_overview (real files) ----------------------------------------------------------------


def tree(folder: Path) -> dict[str, int]:
    return {p.relative_to(folder).as_posix(): p.stat().st_mtime_ns for p in folder.rglob("*")}


@pytest.mark.slow
def test_overview_of_a_partly_compressed_library(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:
        run_batch(library, out, OPTIONS, vault=vault, only=[library / "Game One" / "clip a.mp4"])
    # Something else sits where another file's output would go.
    clash = output_path(
        VideoFile(library / "Game One" / "clip b.mp4", library / "Game One", 0, 0), out
    )
    clash.write_bytes(b"not this clip's output")
    before_lib, before_out = tree(library), tree(out)

    vault = Vault.open_readonly(default_vault_path(out))
    assert vault is not None
    with vault:
        overview = build_overview(out, BALANCED, vault=vault)

    states = {f.video.relative.as_posix(): f.state for f in overview.files}
    assert states == {
        "Already Small/tiny hevc.mp4": FileState.SKIPPED,
        "Game One/clip a.mp4": FileState.COMPRESSED,
        "Game One/clip b.mp4": FileState.CONFLICT,
        "Ünïcode Game/клип 剪辑.mp4": FileState.TO_DO,
    }
    game_one = next(g for g in overview.games if g.game == "Game One")
    assert (game_one.files, game_one.compressed, game_one.failed) == (2, 1, 1)
    first = overview.files_of(game_one)[0]
    assert first.codec == "h264" and first.bitrate is not None and first.output is not None
    assert [s.path for s in overview.layout.sources] == [library.resolve()]
    assert game_one.saved_bytes == first.video.size_bytes - (first.output_bytes or 0) > 0
    assert overview.vault_warning is None
    assert (tree(library), tree(out)) == (before_lib, before_out)  # wrote nothing


def test_overview_without_a_vault_or_output_folder(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "never-created"
    overview = build_overview(out, BALANCED, layout=layout_of(library, out))
    assert {f.state for f in overview.files} == {FileState.TO_DO, FileState.SKIPPED}
    assert not out.exists()  # not even the list of folders
    assert sum(g.estimated_saving for g in overview.games) > 0


def test_overview_reports_a_damaged_list_of_folders(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    save_layout(layout_of(library, out))
    (out / ".clipdump" / "sources.json").write_text("{", encoding="utf-8")
    with pytest.raises(BatchError, match="damaged"):
        build_overview(out, BALANCED)


def test_overview_can_be_cancelled(library: Path, tmp_path: Path) -> None:
    token = CancelToken()
    with pytest.raises(Cancelled):
        build_overview(
            tmp_path / "out",
            BALANCED,
            layout=layout_of(library, tmp_path / "out"),
            on_file=lambda *_: token.cancel(),
            cancel=token,
        )


def test_latest_outcomes_keeps_the_newest_compress_result_per_file(tmp_path: Path) -> None:
    from clipdump.core.vault import Outcome

    fp = Fingerprint("c:/lib/game/a.mp4", 1000, 5)

    def outcome(status: str) -> Outcome:
        return Outcome(fp, "Game", "Game/a.mp4", status, "archive", "cpu", "k", detail=status)

    with Vault.open(tmp_path / "v.db") as vault:
        run = vault.start_run(out_dir="c:/out", preset="archive",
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


@pytest.mark.slow
def test_stale_output_mtime_is_a_conflict(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    run_batch(library, out, OPTIONS, only=[library / "Game One" / "clip a.mp4"])
    folder = library / "Game One"
    target = output_path(VideoFile(folder / "clip a.mp4", folder, 0, 0), out)
    os.utime(target, (1_800_000_000, 1_800_000_000))
    overview = build_overview(out, BALANCED)
    states = {f.video.path.name: f.state for f in overview.files}
    assert states["clip a.mp4"] is FileState.CONFLICT


def test_another_preset_is_judged_without_reading_the_clips_again(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, layout = tmp_path / "out", layout_of(library, tmp_path / "out")
    by_preset = {
        name: build_overview(out, get_preset(name), layout=layout)
        for name in ("archive", "balanced", "quality")
    }
    monkeypatch.setattr("clipdump.core.analyze.probe", None)  # a probe would crash
    for name, expected in by_preset.items():
        got = by_preset["balanced"].for_preset(get_preset(name))
        assert (got.files, got.games) == (expected.files, expected.games), name
    savings = [sum(g.estimated_saving for g in o.games) for o in by_preset.values()]
    assert savings == sorted(savings, reverse=True) and savings[0] > savings[-1] > 0


def test_the_skip_rule_follows_the_preset() -> None:
    skipped = FileStatus(analysis(info=info(bitrate=9_000_000)), FileState.SKIPPED, "already hevc")
    limits = {name: get_preset(name).skip_bitrate for name in ("archive", "quality")}
    assert limits["archive"] < 9_000_000 < limits["quality"]
    (archive,) = for_preset([skipped], get_preset("archive"))
    (quality,) = for_preset([archive], get_preset("quality"))
    assert (archive.state, archive.detail) == (FileState.TO_DO, "")
    assert quality.state is FileState.SKIPPED and "already hevc" in quality.detail
    failed = dataclasses.replace(skipped, state=FileState.FAILED, detail="ffmpeg broke")
    (again,) = for_preset([failed], get_preset("archive"))
    assert (again.state, again.detail) == (FileState.FAILED, "ffmpeg broke")


def info(bitrate: int) -> MediaInfo:
    seconds = 10
    size = bitrate * seconds // 8
    stream = VideoStream(0, "hevc", 1920, 1080, 60.0, bitrate, "yuv420p", None)
    return MediaInfo(video().path, "mov,mp4", float(seconds), size, bitrate, (stream,), (), {})


def test_a_rescan_only_reads_what_changed(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, layout = tmp_path / "out", layout_of(library, tmp_path / "out")
    first = build_overview(out, BALANCED, layout=layout)
    assert first.scanned_at is not None
    changed = library / "Game One" / "clip a.mp4"
    os.utime(changed, ns=(1, 1_600_000_000_000_000_000))
    read: list[Path] = []
    real = overview_module.analyze_file

    def recording(clip: VideoFile, *args: object, **kwargs: object) -> FileAnalysis:
        read.append(clip.path)
        return real(clip, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(overview_module, "analyze_file", recording)
    again = build_overview(out, BALANCED, layout=layout, known=first)
    assert read == [changed.resolve()]
    assert [f.state for f in again.files] == [f.state for f in first.files]


def test_a_scan_probes_each_clip_once_and_a_rescan_only_the_copies(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, layout = (tmp_path / "out").resolve(), layout_of(library, tmp_path / "out")
    clip = (library / "Game One" / "clip a.mp4").resolve()
    copy = out / "Game One" / "clip a.mp4"
    copy.parent.mkdir(parents=True)
    shutil.copy2(clip, copy)
    probed: list[Path] = []
    real = probe_module.run_ffprobe

    def recording(path: Path | str, **kwargs: object) -> dict[str, Any]:
        probed.append(Path(path))
        return real(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(probe_module, "run_ffprobe", recording)
    monkeypatch.setattr(batch_module, "run_ffprobe", recording)
    first = build_overview(out, BALANCED, layout=layout)
    assert probed.count(clip) == 1 and probed.count(copy) == 1
    assert {f.video.path: f.state for f in first.files}[clip] is FileState.COMPRESSED
    probed.clear()
    again = build_overview(out, BALANCED, layout=layout, known=first)
    assert probed == [copy]  # what counts as done is checked on the disk every time
    assert [f.state for f in again.files] == [f.state for f in first.files]


def test_the_work_in_a_selection(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    overview = build_overview(out, BALANCED, layout=layout_of(library, out))
    game = next(g for g in overview.games if g.game == "Game One")
    picked = overview.pick([game.folder])
    assert work_in(picked) == Work(2, game.size_bytes, game.estimated_saving)
    one = picked[0]
    assert overview.pick([one.video.path, Path("/not/there")]) == [one]
    small = next(g for g in overview.games if g.game == "Already Small")
    assert work_in(overview.pick([small.folder])) == Work(0, 0, 0)
    failed = dataclasses.replace(one, state=FileState.FAILED)
    larger = dataclasses.replace(one, state=FileState.LARGER)
    assert work_in([failed, larger]).clips == 1  # a failed clip gets another try
    assert work_in([failed, larger], retry_larger=True).clips == 2


def test_an_excluded_clip_has_a_state_of_its_own() -> None:
    """Not "already small enough": and taking the exclusion back gives the old state again."""
    preset = get_preset("balanced")
    stream = VideoStream(0, "h264", 2560, 1440, 60.0, 30_000_000, "yuv420p", None)
    info = MediaInfo(Path("a.mp4"), "mov", 60.0, 225_000_000, 30_000_000, (stream,), (), {})
    video = VideoFile(Path("G/a.mp4"), Path("G"), 225_000_000, 1)
    kept = dataclasses.replace(video, excluded="you excluded it")
    status = decide(judge(kept, info, preset), replaced=None, existing=None, last=None)
    assert status.state is FileState.EXCLUDED and status.detail == "you excluded it"
    [game] = summarize([status])
    assert game.excluded == 1 and game.skipped == 0 and game.to_do == 0
    back = dataclasses.replace(status, analysis=judge(video, info, preset))
    assert for_preset([back], preset)[0].state is FileState.TO_DO
