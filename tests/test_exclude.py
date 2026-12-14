"""'Don't compress this again': kept in sources.json, obeyed by scan and compress, reversible."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from clipdump import cli
from clipdump.core import overview_cache
from clipdump.core.analyze import analyze_library
from clipdump.core.batch import BatchOptions, Status, run_batch
from clipdump.core.encoder import EncodeOptions
from clipdump.core.exclude import set_excluded
from clipdump.core.journey import journey
from clipdump.core.overview import FileState, build_overview
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.sources import Kind, SourcesError, load_layout, save_layout, sources_path

PRESET = get_preset("archive")
OPTIONS = BatchOptions(encode=EncodeOptions(PRESET, Encoder.CPU), dry_run=True)


@pytest.fixture(scope="module")
def tiny(tmp_path_factory: pytest.TempPathFactory, make_clip: Callable[..., Path]) -> Path:
    return make_clip(tmp_path_factory.mktemp("ex") / "tiny.mp4", duration=1.0, size="160x90")


class Library:
    def __init__(self, tmp_path: Path, clip: Path) -> None:
        self.root, self.out = tmp_path / "lib", tmp_path / "out"
        self.clip = clip
        for name in ("Game/a.mp4", "Game/b.mp4", "Other/c.mp4"):
            self.add(self.root / name)
        save_layout(load_layout(self.out).with_source(self.root, Kind.COLLECTION))

    def add(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.clip, path)
        return path

    def statuses(self) -> dict[str, Status]:
        result = run_batch(None, self.out, OPTIONS)
        return {r.video.relative.as_posix(): r.status for r in result.results}


@pytest.fixture
def lib(tmp_path: Path, tiny: Path) -> Library:
    return Library(tmp_path, tiny)


PLANNED, SKIPPED = Status.PLANNED, Status.SKIPPED


def test_one_clip_and_back(lib: Library) -> None:
    clip = lib.root / "Game" / "a.mp4"
    change = set_excluded(lib.out, [clip], excluded=True)
    assert change.changed == (str(clip),)
    assert lib.statuses() == {
        "Game/a.mp4": SKIPPED,
        "Game/b.mp4": PLANNED,
        "Other/c.mp4": PLANNED,
    }
    assert str(clip) in json.loads(sources_path(lib.out).read_text("utf-8"))["excluded_clips"]
    set_excluded(lib.out, [clip], excluded=False)
    assert set(lib.statuses().values()) == {PLANNED}
    assert "excluded_clips" not in json.loads(sources_path(lib.out).read_text("utf-8"))


def test_a_whole_game_also_covers_clips_and_folders_added_later(
    lib: Library, tmp_path: Path
) -> None:
    set_excluded(lib.out, games=["game"], excluded=True)
    lib.add(lib.root / "Game" / "new.mp4")
    lib.add(tmp_path / "backup" / "Game" / "old.mp4")
    save_layout(load_layout(lib.out).with_source(tmp_path / "backup", Kind.COLLECTION))
    found = lib.statuses()
    assert [found[f"Game/{n}.mp4"] for n in ("a", "b", "new", "old")] == [SKIPPED] * 4
    assert found["Other/c.mp4"] is PLANNED
    set_excluded(lib.out, games=["Game"], excluded=False)
    assert set(lib.statuses().values()) == {PLANNED}


def test_a_renamed_game_stays_excluded(lib: Library) -> None:
    set_excluded(lib.out, games=["Game"], excluded=True)
    save_layout(load_layout(lib.out).named([lib.root / "Game"], "Renamed"))
    assert lib.statuses()["Renamed/a.mp4"] is SKIPPED


def test_what_does_not_make_sense_is_refused_or_said(lib: Library, tmp_path: Path) -> None:
    with pytest.raises(SourcesError, match="no game"):
        set_excluded(lib.out, games=["Nope"], excluded=True)
    with pytest.raises(SourcesError, match="not a clip"):
        set_excluded(lib.out, [tmp_path / "x.mp4"], excluded=True)
    set_excluded(lib.out, games=["Game"], excluded=True)
    change = set_excluded(lib.out, [lib.root / "Game" / "a.mp4"], excluded=False)
    assert not change.changed and "whole game" in change.unchanged[0]


def test_a_compressed_clip_still_counts_as_done(lib: Library) -> None:
    clip = lib.root / "Game" / "a.mp4"
    lib.add(lib.out / "Game" / "a.mp4")
    set_excluded(lib.out, [clip], excluded=True)
    assert lib.statuses()["Game/a.mp4"] is Status.RESUMED


def test_compress_writes_nothing_for_excluded_clips(lib: Library) -> None:
    set_excluded(lib.out, games=["Game", "Other"], excluded=True)
    result = run_batch(None, lib.out, BatchOptions(encode=OPTIONS.encode))
    assert [r.status for r in result.results] == [SKIPPED] * 3
    assert all("asked not to" in r.detail for r in result.results)
    assert not list(lib.out.rglob("*.mp4"))


def test_scan_and_journey(lib: Library, tmp_path: Path) -> None:
    before = build_overview(lib.out, PRESET)
    cache = tmp_path / "scan.json"
    overview_cache.save(cache, before)
    set_excluded(lib.out, games=["Game"], excluded=True)
    layout = load_layout(lib.out)

    after = build_overview(lib.out, PRESET)
    by_game = {g.game: g for g in after.games}
    assert (by_game["Game"].to_do, by_game["Game"].excluded) == (0, 2)
    assert by_game["Game"].estimated_saving == 0 and by_game["Other"].to_do == 1
    # A scan from before the change, shown or loaded again, says the same.
    assert journey(layout, before).compress.to_do == 1
    loaded = overview_cache.load(cache, layout, PRESET)
    assert loaded is not None
    assert [f.state for f in loaded.files].count(FileState.EXCLUDED) == 2

    overview_cache.save(cache, after)
    set_excluded(lib.out, games=["Game"], excluded=False)
    layout = load_layout(lib.out)
    assert journey(layout, after).compress.to_do == 3
    loaded = overview_cache.load(cache, layout, PRESET)
    assert loaded is not None and all(f.state is FileState.TO_DO for f in loaded.files)

    set_excluded(lib.out, [lib.root / "Game" / "a.mp4"], excluded=True)
    skips = [a.skip for a in analyze_library(lib.root, PRESET, layout=load_layout(lib.out))]
    assert sum(1 for s in skips if s and "asked not to" in s) == 1


def test_cli(lib: Library) -> None:
    def run(*args: object) -> tuple[int, str]:
        result = CliRunner().invoke(cli.app, [str(a) for a in args], env={"COLUMNS": "300"})
        return result.exit_code, result.output

    clip = lib.root / "Game" / "a.mp4"
    assert run("exclude", "--out", lib.out)[1].strip() == "Nothing is excluded."
    assert run("exclude", "--out", lib.out, clip, "--game", "Other")[0] == 0
    listed = run("exclude", "--out", lib.out)[1]
    assert "a.mp4" in listed and "Other" in listed
    code, text = run("compress", "--out", lib.out, "--dry-run", "--encoder", "cpu", "--no-vault")
    assert code == 0 and "2 because you asked" in text
    code, text = run("scan", lib.root, "--out", lib.out)
    assert code == 0 and "asked not to" in text
    assert run("include", "--out", lib.out, clip, "--game", "Other")[0] == 0
    assert "Nothing is excluded." in run("exclude", "--out", lib.out)[1]
    assert run("include", "--out", lib.out)[0] == 2
