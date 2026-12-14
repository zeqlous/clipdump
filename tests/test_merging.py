"""Tests for clipdump.core.merging. Clips are only names here: nothing needs ffmpeg."""

from __future__ import annotations

from pathlib import Path

from clipdump.core.merging import Merge, keep_apart, merged_layout, preview_merge
from clipdump.core.sources import Kind, Layout, load_layout, save_layout
from clipdump.core.suggest import suggestions


def touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path.resolve()


def library(tmp_path: Path, *names: str) -> Layout:
    for name in names:
        touch(tmp_path / "Captures" / name)
    out = (tmp_path / "out").resolve()
    layout = Layout(out).with_source((tmp_path / "Captures").resolve(), Kind.COLLECTION)
    save_layout(layout)
    return load_layout(out)


def test_a_preview_names_the_clips_that_would_share_a_place(tmp_path: Path) -> None:
    layout = library(tmp_path, "Anno/a.mp4", "Anno/b.mp4", "Anno (PC)/a.mp4")
    [found] = suggestions(layout)
    merge = Merge(found.folders, found.name)
    preview = preview_merge(layout, merge)
    captures = tmp_path.resolve() / "Captures"
    assert {clip for clip, _why in preview.shared} == {
        captures / "Anno" / "a.mp4",
        captures / "Anno (PC)" / "a.mp4",
    }
    assert all("same place" in why for _clip, why in preview.shared)
    assert preview.copies == () and preview.stay == 0
    assert load_layout(layout.out_dir) == layout  # nothing was saved
    merged = merged_layout(layout, [merge])
    assert len(merged.folders_called(found.name)) == 2


def test_kept_apart_games_are_not_suggested_again(tmp_path: Path) -> None:
    layout = library(tmp_path, "Anno/a.mp4", "Anno (PC)/b.mp4")
    [found] = suggestions(layout)
    keep_apart(layout.out_dir, found.folders)
    again = load_layout(layout.out_dir)
    assert suggestions(again) == []
    assert len({again.name_of(f).name for f in found.folders}) == 2
