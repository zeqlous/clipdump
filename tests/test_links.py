"""Linked folders (junctions, symbolic links) are never looked into (invariant 13).

The links are real junctions, which Windows lets anyone make. Clips are placeholders, except in
the slow tests.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from clipdump.cli import app
from clipdump.core import quarantine as q
from clipdump.core.batch import BatchOptions, Status, run_batch
from clipdump.core.encoder import EncodeOptions
from clipdump.core.paths import walk_videos
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.scan import SkippedLink, scan, scan_layout, skipped_links
from clipdump.core.sources import Game, Kind, Layout, count_clips, detect_kind, save_layout
from clipdump.core.verify import VerifyOptions

pytestmark = pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows thing")
OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)


def touch(root: Path, *names: str) -> Path:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    return root.resolve()


def junction(link: Path, target: Path) -> Path:
    command = ["cmd", "/c", "mklink", "/J", str(link), str(target)]
    subprocess.run(command, check=True, capture_output=True)
    return link


def found(layout: Layout, root: Path) -> tuple[list[str], list[SkippedLink]]:
    links: list[SkippedLink] = []
    clips = scan_layout(layout, on_link=links.append)
    return [c.path.relative_to(root).as_posix() for c in clips], links


def test_a_clip_is_found_once_however_many_links_lead_to_it(tmp_path: Path) -> None:
    root = touch(tmp_path, "Captures/Celeste/a.mp4", "Captures/Hades/b.mp4")
    captures = root / "Captures"
    junction(captures / "Linked", captures / "Celeste")
    junction(captures / "Hades" / "more", captures / "Celeste")
    layout = Layout(root / "out").with_source(captures, Kind.COLLECTION)
    clips, links = found(layout, captures)
    assert clips == ["Celeste/a.mp4", "Hades/b.mp4"]
    assert links == []  # nothing is missing: the real folder is in the list
    assert [f.name for f in layout.game_folders()] == ["Celeste", "Hades"]
    assert count_clips(layout, captures / "Hades") == 1


def test_links_that_lead_back_up_do_not_go_round(tmp_path: Path) -> None:
    """Two of them were enough for a scan that never ended."""
    root = touch(tmp_path, "Captures/A/a.mp4", "Captures/B/b.mp4")
    captures = root / "Captures"
    for name in ("A", "B"):
        junction(captures / name / "up", captures)
    links: list[Path] = []
    for step, _ in enumerate(walk_videos(captures, links=links), start=1):
        assert step <= 3  # stops the test, should it ever go round again
    assert links == [captures / "A" / "up", captures / "B" / "up"]
    assert len(scan(captures)) == 2 and detect_kind(captures).folders == (("A", 1), ("B", 1))


def test_a_link_to_clips_elsewhere_is_reported(tmp_path: Path) -> None:
    root = touch(tmp_path, "Captures/Celeste/a.mp4", "Disk/Hades clips/b.mp4")
    captures, moved = root / "Captures", root / "Disk" / "Hades clips"
    link = junction(captures / "Hades", moved)
    layout = Layout(root / "out").with_source(captures, Kind.COLLECTION)
    clips, links = found(layout, root)
    assert clips == ["Captures/Celeste/a.mp4"]
    assert links == [SkippedLink(link, moved, moved)]
    assert str(moved) in str(links[0]) and "add that folder" in str(links[0])
    assert skipped_links(layout, layout.sources[0]) == links
    added = layout.with_source(moved, Kind.GAME)
    assert found(added, root) == (["Captures/Celeste/a.mp4", "Disk/Hades clips/b.mp4"], [])


def test_a_link_to_the_output_folder_or_to_nothing(tmp_path: Path) -> None:
    root = touch(tmp_path, "Captures/Celeste/a.mp4", "out/Celeste/a.mp4", "Gone/b.mp4")
    captures = root / "Captures"
    junction(captures / "Copies", root / "out")
    link = junction(captures / "Unplugged", root / "Gone")
    shutil.rmtree(root / "Gone")
    layout = Layout(root / "out").with_source(captures, Kind.COLLECTION)
    clips, links = found(layout, captures)
    assert clips == ["Celeste/a.mp4"] and [k.path for k in links] == [link]


def test_a_linked_clip_is_not_a_clip_of_its_own(tmp_path: Path) -> None:
    root = touch(tmp_path, "Captures/Celeste/b.avi", "Disk/b.mkv")
    link = root / "Captures" / "Celeste" / "b.mkv"  # the copy of b.avi is called that too
    try:
        os.symlink(root / "Disk" / "b.mkv", link)
    except OSError:
        pytest.skip("Windows only lets administrators and developers make symbolic links")
    layout = Layout(root / "out").with_source(root / "Captures", Kind.COLLECTION)
    clips, links = found(layout, root)
    assert clips == ["Captures/Celeste/b.avi"] and scan_layout(layout)[0].problem == ""
    assert links == [SkippedLink(link, root / "Disk" / "b.mkv", root / "Disk")]
    assert f"add the folder {root / 'Disk'}" in str(links[0])


def test_the_source_folder_itself_may_be_a_link(tmp_path: Path) -> None:
    """Someone moved the whole folder to another drive and left a link in its place."""
    root = touch(tmp_path, "Disk/Celeste/a.mp4", "Disk/out/Celeste/a.mp4")
    captures = junction(root / "Captures", root / "Disk")
    layout = Layout(root / "Disk" / "out").with_source(captures, Kind.COLLECTION)
    clips, links = found(layout, captures)
    assert clips == ["Celeste/a.mp4"] and links == []  # and not the copy in the output folder
    assert not layout.behind_link(captures / "Celeste")


def test_a_clip_behind_a_link_takes_no_place(tmp_path: Path) -> None:
    """Hades was compressed through its link by 0.7, so the link is on record as its folder."""
    root = touch(tmp_path, "Captures/Celeste/a.mp4", "Disk/2025/b.mp4", "Old/Hades/2025/b.mp4")
    captures, old = root / "Captures", root / "Old" / "Hades"
    link = junction(captures / "Hades", root / "Disk")
    layout = Layout(root / "out").with_source(captures, Kind.COLLECTION)
    layout = replace(layout, games=(Game(link, "Hades"),)).with_source(old, Kind.GAME)
    assert len(layout.folders_called("Hades")) == 2  # one game, so both would want a place
    assert layout.behind_link(link / "2025") and not layout.behind_link(old / "2025")
    [clip] = [c for c in scan_layout(layout) if c.path.name == "b.mp4"]
    assert clip.path == old / "2025" / "b.mp4" and clip.problem == ""


def test_originals_replaced_through_a_link_stay_restorable(tmp_path: Path) -> None:
    root = touch(tmp_path, "Captures/Celeste/a.mp4", "Disk/b.mp4")
    link = junction(root / "Captures" / "Hades", root / "Disk")
    held = q.quarantine_root(link) / "b.mp4"
    touch(held.parent, held.name)
    entry = q.Entry(
        id="1", original=str(link / "b.mp4"), quarantined=str(held),
        replacement=str(link / "b.mp4"), output=str(root / "out" / "Hades" / "b.mp4"),
        original_bytes=1, replacement_bytes=1, original_mtime_ns=0,
        replaced_at="2026-12-01T00:00:00+00:00", state=q.State.REPLACED,
    )  # fmt: skip
    q.save_manifest(link, [entry])
    layout = Layout(root / "out").with_source(root / "Captures", Kind.COLLECTION)
    save_layout(replace(layout, games=(Game(link, "Hades"),)))
    assert [e.id for e in q.load_entries(root / "out")] == ["1"]


def test_the_commands_say_what_they_skipped(tmp_path: Path) -> None:
    root = touch(tmp_path, "Captures/Celeste/notes.txt", "Disk/b.mp4")
    captures, out = root / "Captures", root / "out"
    junction(captures / "Hades", root / "Disk")
    save_layout(Layout(out).with_source(captures, Kind.COLLECTION))
    for command in (
        ["scan", str(captures)],
        ["sources", "--out", str(out)],
        ["compress", "--out", str(out), "--dry-run"],
    ):
        result = CliRunner().invoke(app, command)
        said = " ".join(result.output.split())
        assert f"is a link to {root / 'Disk'} and was skipped" in said, command


@pytest.mark.slow
def test_a_moved_game_keeps_its_copies_once_its_folder_is_added(
    tmp_path: Path, make_clip: Callable[..., Path]
) -> None:
    """Compressed by 0.7 through the link (`Hades` on record for the link itself)."""
    root = touch(tmp_path, "Captures/Celeste/notes.txt")
    moved, out = root / "Disk" / "Hades clips", root / "out"
    moved.mkdir(parents=True)
    make_clip(moved / "b.mp4", duration=1.0, size="160x90")
    layout = Layout(out).with_source(moved, Kind.GAME).with_name(moved, "Hades")
    save_layout(layout)
    assert run_batch(None, out, OPTIONS).count(Status.COMPRESSED) == 1
    link = junction(root / "Captures" / "Hades", moved)
    old = Layout(out).with_source(root / "Captures", Kind.COLLECTION)
    save_layout(replace(old, games=(Game(link, "Hades"),)))

    skipped = run_batch(None, out, OPTIONS)
    assert skipped.results == [] and [k.folder for k in skipped.links] == [moved]
    again = run_batch([moved], out, OPTIONS, kind=Kind.GAME)  # adds the real folder
    assert again.count(Status.RESUMED) == 1 and len(again.results) == 1
    assert [p.relative_to(out).as_posix() for p in out.rglob("*.mp4")] == ["Hades/b.mp4"]
