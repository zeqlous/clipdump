"""clipdump.core.sources: which game a clip belongs to and where its copy goes (invariant 13).

Most tests use empty placeholder files; nothing here opens them, so no ffmpeg is needed.
"""

from __future__ import annotations

import itertools
import json
import random
from collections.abc import Iterable
from pathlib import Path

import pytest

from clipdump.core.batch import BatchError, BatchOptions, Status, run_batch
from clipdump.core.encoder import EncodeOptions
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.scan import ScanError, output_path, scan_layout
from clipdump.core.sources import (
    Coverage,
    Kind,
    Layout,
    Source,
    SourcesError,
    backup_path,
    check_folder,
    detect_kind,
    load_layout,
    looks_like_part,
    marker_path,
    name_problem,
    resolve_scope,
    save_layout,
    sources_path,
    suggest_name,
)

OPTIONS = BatchOptions(encode=EncodeOptions(get_preset("archive"), Encoder.CPU))


def touch(root: Path, *names: str) -> Path:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    return root.resolve()


def layout(tmp_path: Path, *sources: tuple[Path, Kind]) -> Layout:
    return Layout(
        (tmp_path / "out").resolve(), tuple(Source(p.resolve(), kind) for p, kind in sources)
    )


def outputs(layout: Layout) -> dict[Path, str]:
    """Every clip that has an output path, and that path within the output folder."""
    return {
        v.path: output_path(v, layout.out_dir).relative_to(layout.out_dir).as_posix()
        for v in scan_layout(layout)
        if not v.problem
    }


# --- The rule ---------------------------------------------------------------------------------


@pytest.fixture
def captures(tmp_path: Path) -> Path:
    return touch(
        tmp_path / "Captures",
        "Anno 1800/a.mp4",
        "Anno 1800/2025/b.MP4",
        "Valorant/c.avi",
        "loose.mp4",
    )


def test_a_clip_maps_to_the_same_path_through_its_game_folder_and_its_collection(
    tmp_path: Path, captures: Path
) -> None:
    anno = captures / "Anno 1800"
    alone = outputs(layout(tmp_path, (anno, Kind.GAME)))
    assert set(alone.values()) == {"Anno 1800/a.mp4", "Anno 1800/2025/b.mp4"}
    whole = outputs(layout(tmp_path, (captures, Kind.COLLECTION)))
    assert set(whole.values()) == {
        *alone.values(),
        "Valorant/c.mkv",
        "Captures/loose.mp4",  # loose clips form a game named after the collection
    }
    assert {clip: whole[clip] for clip in alone} == alone


def test_the_order_of_adding_folders_never_matters(tmp_path: Path, captures: Path) -> None:
    folders = [
        (captures, Kind.COLLECTION),
        (captures / "Anno 1800", Kind.GAME),
        (captures / "Valorant", Kind.GAME),
        (tmp_path.resolve(), Kind.COLLECTION),  # the folder above all of them
    ]
    results = [outputs(layout(tmp_path, *order)) for order in itertools.permutations(folders)]
    assert all(result == results[0] for result in results)
    assert results[0][captures / "Anno 1800" / "a.mp4"] == "Anno 1800/a.mp4"


def test_adding_the_folder_above_never_fails_or_moves_anything(
    tmp_path: Path, captures: Path
) -> None:
    """The author's case. In v0.4: "outside this output folder's library root"."""
    out = tmp_path / "out"
    first = resolve_scope(out, captures / "Anno 1800")
    save_layout(first.layout)
    second = resolve_scope(out, captures, kind=Kind.COLLECTION)
    assert [s.path for s in second.added] == [captures]
    before, after = outputs(first.layout), outputs(second.layout)
    assert {clip: after[clip] for clip in before} == before and len(after) == 4


def test_random_trees_keep_every_promise(tmp_path: Path) -> None:
    """The three promises of invariant 13, on folder trees nobody thought of."""
    rng = random.Random(5)
    words = ["A", "B", "C", "2025"]
    for number in range(60):
        root = tmp_path / str(number)
        names = {
            "/".join([*rng.choices(words, k=rng.randint(1, 3)), f"{rng.choice('xyz')}.{ext}"])
            for ext in rng.choices(["mp4", "MKV", "avi"], k=rng.randint(2, 7))
        }
        touch(root, *names)
        clips = {(root / n).resolve() for n in names}
        folders = sorted({p for clip in clips for p in clip.parents if p.is_relative_to(root)})
        picked = rng.sample(folders, rng.randint(1, min(3, len(folders))))
        chosen = [(p, rng.choice(list(Kind))) for p in picked]
        base = layout(root, *chosen)
        base = base.with_recorded(base.game_folders())
        if rng.random() < 0.5 and (games := base.game_folders()):
            base = base.merged(rng.sample(games, rng.randint(1, len(games))), "Merged")
        before = outputs(base)

        # 1. Two clips never share a path, whatever the folders are called or merged into.
        assert len({path.casefold() for path in before.values()}) == len(before)
        # 2. Adding a folder that is not inside a listed one changes no path. It can only block
        #    a clip, if a new clip of the same game wants its path.
        for folder in folders:
            if base.coverage(folder) is Coverage.NEW:
                wider = outputs(base.with_source(folder, rng.choice(list(Kind))))
                for clip, path in before.items():
                    assert wider.get(clip, path) == path
                assert len({path.casefold() for path in wider.values()}) == len(wider)
        # 3. The order of the list changes no path on record.
        again = Layout(base.out_dir, base.sources[::-1], base.games)
        assert outputs(again) == before


def test_coverage_says_how_a_folder_relates_to_the_list(tmp_path: Path, captures: Path) -> None:
    listed = layout(tmp_path, (captures, Kind.COLLECTION))
    assert listed.coverage(captures) is Coverage.LISTED
    assert listed.coverage(captures / "Anno 1800") is Coverage.GAME
    assert listed.coverage(captures / "Anno 1800" / "2025") is Coverage.INSIDE
    assert listed.coverage(tmp_path.resolve()) is Coverage.NEW


def test_the_output_folder_and_quarantines_are_never_scanned(tmp_path: Path) -> None:
    root = touch(
        tmp_path / "C", "G/a.mp4", "out/G/a.mp4", "G/.clipdump-quarantine/a.mp4", "G/.clipdump/x.ts"
    )
    inside = Layout(root / "out", (Source(root, Kind.COLLECTION),))
    assert list(outputs(inside)) == [root / "G" / "a.mp4"]
    assert inside.game_folders() == [root / "G"]


def test_the_buffer_of_a_recorder_is_not_a_game(tmp_path: Path) -> None:
    """Radeon ReLive keeps unfinished footage in `replay_cache`, beside the game folders."""
    root = touch(
        tmp_path / "C", "Anno 1800/a.mp4", "Anno 1800/replay_cache/b.mp4", "Replay_Cache/c.mp4"
    )
    listed = layout(tmp_path, (root, Kind.COLLECTION))
    assert list(outputs(listed)) == [root / "Anno 1800" / "a.mp4"]
    assert listed.game_folders() == [root / "Anno 1800"]
    assert [name for name, _ in detect_kind(root).folders] == ["Anno 1800"]


def test_a_source_folder_that_is_not_there_is_no_error(tmp_path: Path, captures: Path) -> None:
    both = layout(tmp_path, (tmp_path / "unplugged", Kind.COLLECTION), (captures, Kind.COLLECTION))
    assert len(outputs(both)) == 4


# --- Names: which game folders share one -------------------------------------------------------


def two_anno(tmp_path: Path) -> tuple[Path, Path]:
    return (
        touch(tmp_path / "Captures" / "Anno 1800", "a.mp4"),
        touch(tmp_path / "Old recordings" / "anno 1800", "b.mp4"),  # case does not matter
    )


def test_game_folders_with_exactly_the_same_name_share_it(tmp_path: Path) -> None:
    first, second = two_anno(tmp_path)
    both = layout(tmp_path, (first, Kind.GAME), (second, Kind.GAME))
    together = {first / "a.mp4": "Anno 1800/a.mp4", second / "b.mp4": "Anno 1800/b.mp4"}
    assert outputs(both) == together
    assert both.folders_called("ANNO 1800") == [first, second]
    recorded = both.with_recorded([second, first])
    assert {g.output for g in recorded.games} == {"Anno 1800"}  # one spelling
    assert outputs(recorded) == together


def test_recording_many_names_is_the_same_as_one_by_one(tmp_path: Path) -> None:
    first, second = two_anno(tmp_path)
    taken = touch(tmp_path / "Other" / "Hades", "a.mp4")
    renamed = touch(tmp_path / "Captures" / "Doom", "a.mp4")
    unusable = touch(tmp_path / "Captures" / ".clipdump-x", "a.mp4")
    base = layout(tmp_path, (tmp_path / "Captures", Kind.COLLECTION), (second, Kind.GAME))
    base = base.with_name(renamed, "Hades").with_source(taken, Kind.GAME)
    folders = [second, first, taken, renamed, unusable, second]
    one_by_one = base
    for folder in folders:
        one_by_one = one_by_one.with_recorded([folder])
    recorded = base.with_recorded(folders)
    assert recorded == one_by_one
    assert {g.folder.name: g.output for g in recorded.games} == {
        "Doom": "Hades",
        "anno 1800": "Anno 1800",
        "Anno 1800": "Anno 1800",
    }
    assert recorded.with_recorded(folders) is recorded  # nothing new: nothing to read again


def test_a_similar_name_is_never_shared_without_asking(tmp_path: Path) -> None:
    names = ["Hades", "Hades II", "(PC) Hades", "Hades!", "Hades modded"]
    folders = [touch(tmp_path / name, "a.mp4") for name in names]
    listed = layout(tmp_path, *((f, Kind.GAME) for f in folders))
    assert sorted(outputs(listed).values()) == sorted(f"{name}/a.mp4" for name in names)


def test_a_name_on_record_is_never_changed_by_another_folder(tmp_path: Path) -> None:
    """What 0.5 made: the second folder was called something else. An update must move nothing."""
    first, second = two_anno(tmp_path)
    old = layout(tmp_path, (first, Kind.GAME), (second, Kind.GAME))
    old = old.with_recorded([first]).with_name(second, "Old Anno")
    assert outputs(old)[second / "b.mp4"] == "Old Anno/b.mp4"
    # The other way round: the folder that comes later does not get the other's chosen name.
    first_renamed = layout(tmp_path, (first, Kind.GAME)).with_name(first, "Anno (new)")
    assert first_renamed.with_source(second, Kind.GAME).name_of(second).name == "anno 1800"


def test_a_name_the_user_gave_to_another_folder_is_not_shared_without_asking(
    tmp_path: Path,
) -> None:
    other = touch(tmp_path / "Captures" / "Recordings of Anno", "a.mp4")
    _, anno = two_anno(tmp_path)
    listed = layout(tmp_path, (other, Kind.GAME)).with_name(other, "Anno 1800")
    both = listed.with_source(anno, Kind.GAME)
    flagged = both.name_of(anno)
    assert flagged.rival == other and "already called" in flagged.problem
    videos = {v.path.parent: v for v in scan_layout(both)}
    assert not videos[other].problem and "already called" in videos[anno].problem
    with pytest.raises(ScanError, match="already called"):
        output_path(videos[anno], both.out_dir)
    assert suggest_name(both, anno) == "anno 1800 (Old recordings)"
    # Once they are merged, the next folder of that name belongs to it like any other.
    merged = both.merged([other, anno], "Anno 1800")
    third = touch(tmp_path / "E" / "Anno 1800", "c.mp4")
    assert not merged.with_source(third, Kind.GAME).name_of(third).problem


def test_separating_and_merging_again(tmp_path: Path) -> None:
    first, second = two_anno(tmp_path)
    both = layout(tmp_path, (first, Kind.GAME), (second, Kind.GAME))
    name = suggest_name(both, second)
    assert name == "anno 1800 (Old recordings)"
    apart = both.with_name(second, name)
    assert outputs(apart) == {
        first / "a.mp4": "Anno 1800/a.mp4",
        second / "b.mp4": "anno 1800 (Old recordings)/b.mp4",
    }
    assert apart.kept_apart == ((second, first),)
    merged = apart.merged([first, second], "Anno 1800")
    assert outputs(merged) == outputs(both) and merged.kept_apart == ()


def test_merging_takes_every_folder_a_game_has(tmp_path: Path) -> None:
    """Merging one folder of a shared game must not tear it away from the others."""
    first, second = two_anno(tmp_path)
    third = touch(tmp_path / "Anno modded", "c.mp4")
    listed = layout(tmp_path, *((f, Kind.GAME) for f in (first, second, third)))
    merged = listed.merged([third, second], "Anno")
    assert merged.folders_called("Anno") == [first, second, third]
    renamed = merged.merged([first], "Anno 1800")  # one folder: its whole game gets the name
    assert renamed.folders_called("Anno 1800") == [first, second, third]
    assert renamed.folders_called("Anno") == []


def test_another_spelling_is_for_the_whole_game(tmp_path: Path) -> None:
    first, second = two_anno(tmp_path)
    both = layout(tmp_path, (first, Kind.GAME), (second, Kind.GAME)).with_name(second, "ANNO 1800")
    assert {both.name_of(f).name for f in (first, second)} == {"ANNO 1800"}
    assert both.kept_apart == ()


def test_a_name_in_use_needs_a_merge(tmp_path: Path, captures: Path) -> None:
    """In any case, and also when the other game has the name by choice, not by its folder."""
    anno, valorant = captures / "Anno 1800", captures / "Valorant"
    listed = layout(tmp_path, (captures, Kind.COLLECTION))
    with pytest.raises(SourcesError, match="already used"):
        listed.with_name(valorant, "anno 1800")
    with pytest.raises(SourcesError, match="already used"):
        listed.merged([valorant, captures], "anno 1800")  # Anno is not among them
    chosen = listed.with_name(anno, "Shooter")
    for taken in ("Shooter", "SHOOTER"):
        with pytest.raises(SourcesError, match="already used"):
            chosen.with_name(valorant, taken)
    assert chosen.with_name(anno, "SHOOTER").name_of(anno).name == "SHOOTER"  # its own


def test_only_game_folders_can_be_merged(tmp_path: Path, captures: Path) -> None:
    listed = layout(tmp_path, (captures, Kind.COLLECTION))
    for wrong in (captures / "Anno 1800" / "2025", tmp_path.resolve()):
        with pytest.raises(SourcesError, match="not a game folder"):
            listed.merged([captures / "Valorant", wrong], "Both")


def test_a_collection_called_like_one_of_its_games(tmp_path: Path) -> None:
    root = touch(tmp_path / "Anno", "loose.mp4", "Anno/a.mp4")
    listed = layout(tmp_path, (root, Kind.COLLECTION))
    assert set(outputs(listed).values()) == {"Anno/loose.mp4", "Anno/a.mp4"}


def test_an_empty_folder_takes_no_name(tmp_path: Path, captures: Path) -> None:
    first, _ = two_anno(tmp_path / "empty")
    (first / "a.mp4").unlink()
    both = layout(tmp_path, (first, Kind.GAME), (captures / "Valorant", Kind.GAME))
    named = both.with_name(captures / "Valorant", "Anno 1800")
    assert named.name_of(captures / "Valorant").name == "Anno 1800"


@pytest.mark.parametrize(
    "name", ["", " ", "a ", "a.", "a/b", "a\\b", "..", "CON", "lpt1.txt", ".clipdump", 'a"b', "a:b"]
)
def test_names_windows_or_clipdump_cannot_use(tmp_path: Path, name: str) -> None:
    assert name_problem(name)
    with pytest.raises(SourcesError):
        layout(tmp_path).with_name(tmp_path, name)


def test_a_whole_drive_needs_a_name() -> None:
    drive = Path(Path.cwd().anchor)
    found = Layout(drive / "out", (Source(drive, Kind.GAME),)).name_of(drive)
    assert found.problem == "it needs a name"


@pytest.mark.parametrize("selected", [None, "clip.avi", "clip.mkv"])
def test_twins_that_differ_only_in_extension_are_both_refused(
    tmp_path: Path, selected: str | None
) -> None:
    """clip.avi and clip.mkv both become clip.mkv. Even if only one of them is selected."""
    game = touch(tmp_path / "G", "clip.avi", "clip.mkv", "other.mp4")
    out = tmp_path / "out"
    result = run_batch(game / selected if selected else game, out, OPTIONS)
    by_name = {r.video.path.name: r for r in result.results}
    for name in [selected] if selected else ["clip.avi", "clip.mkv"]:
        other = "clip.mkv" if name == "clip.avi" else "clip.avi"
        assert by_name[name].status is Status.CONFLICT and other in by_name[name].detail
    assert not (out / "G").exists()


# --- Detecting the kind -----------------------------------------------------------------------


def detect(tmp_path: Path, *names: str, folder: str = "Anno 1800") -> tuple[Kind, bool]:
    found = detect_kind(touch(tmp_path / folder, *names))
    return found.kind, found.sure


def test_detection_when_it_is_clear(tmp_path: Path) -> None:
    assert detect(tmp_path / "1", "a.mp4", "notes.txt", "pictures/x.png") == (Kind.GAME, True)
    assert detect(tmp_path / "2", "Anno/a.mp4", "Halo/2025/b.mp4") == (Kind.COLLECTION, True)


def test_detection_when_it_should_ask(tmp_path: Path) -> None:
    assert detect(tmp_path / "1", "Anno/a.mp4") == (Kind.COLLECTION, False)
    assert detect(tmp_path / "2", "a.mp4", "Halo/b.mp4") == (Kind.COLLECTION, False)
    assert detect(tmp_path / "3", "a.mp4", "2025/b.mp4", "Highlights/c.mp4") == (Kind.GAME, False)
    assert detect(tmp_path / "4", "2024/b.mp4", "2025/c.mp4") == (Kind.GAME, False)
    (tmp_path / "5" / "Anno 1800").mkdir(parents=True)
    assert detect(tmp_path / "5") == (Kind.GAME, False)


def test_detection_uses_the_game_name_in_file_names(tmp_path: Path) -> None:
    """ReLive and ShadowPlay start file names with the game's name."""
    ranked = ("Ranked/Anno 1800_replay_1.mp4", "Fun/Anno 1800_replay_2.mp4")
    assert detect(tmp_path / "1", *ranked) == (Kind.GAME, False)
    games = ("2048/2048_replay.mp4", "1942/1942_replay.mp4")  # games that look like years
    assert detect(tmp_path / "2", *games, folder="Captures") == (Kind.COLLECTION, True)


def test_detection_explains_itself_and_counts(tmp_path: Path) -> None:
    root = touch(tmp_path / "C", "A/1.mp4", "A/2.mp4", "B/1.mp4", "D/1.mp4", "E/1.mp4", "F/1.mp4")
    found = detect_kind(root)
    assert found.folders == (("A", 2), ("B", 1), ("D", 1), ("E", 1), ("F", 1))
    assert (found.clips, found.loose) == (6, 0)
    assert found.reason == "It has 5 folders with clips: A, B, D and 2 more."


@pytest.mark.parametrize(
    "name", ["2025", "2025-08", "08.12.2025", "Highlights", "raw clips", "March 2025", "Best of 1"]
)
def test_names_of_parts(name: str) -> None:
    assert looks_like_part(name) is (name != "Best of 1")


@pytest.mark.parametrize("name", ["Marvel Rivals", "Destiny 2", "Halo Infinite", "Decay"])
def test_names_of_games(name: str) -> None:
    assert not looks_like_part(name)


# --- What may be added ------------------------------------------------------------------------


def test_folders_that_cannot_be_source_folders(tmp_path: Path) -> None:
    out = touch(tmp_path / "out", "G/a.mp4")
    held = touch(tmp_path / "G", ".clipdump-quarantine/a.mp4") / ".clipdump-quarantine"
    with pytest.raises(SourcesError, match="different from the source"):
        check_folder(out, out)
    with pytest.raises(SourcesError, match="inside the output folder"):
        check_folder(out, out / "G")
    with pytest.raises(SourcesError, match="quarantine"):
        check_folder(out, held)
    with pytest.raises(SourcesError, match="not found"):
        check_folder(out, tmp_path / "nope")
    with pytest.raises(BatchError, match="different from the source"):
        run_batch(out, out, OPTIONS)
    assert not sources_path(out).exists()


def test_a_single_file_adds_the_folder_it_is_in(tmp_path: Path, captures: Path) -> None:
    scope = resolve_scope(tmp_path / "out", captures / "Anno 1800" / "a.mp4")
    assert scope.added == (Source(captures / "Anno 1800", Kind.GAME),)
    again = resolve_scope(tmp_path / "out", [captures, captures / "Anno 1800" / "a.mp4"])
    assert [s.path for s in again.added] == [captures]


def test_a_listed_folder_is_not_added_again(tmp_path: Path, captures: Path) -> None:
    """Naming part of a listed folder, or the folder itself, only limits the run."""
    anno = touch(tmp_path / "Own", "2025/a.mp4", "2026/b.mp4")  # looks like a collection
    recorded = layout(tmp_path, (captures, Kind.COLLECTION), (anno, Kind.GAME))
    save_layout(recorded)
    for target in (captures, captures / "Valorant", anno, anno / "2025"):
        scope = resolve_scope(recorded.out_dir, target)
        assert scope.added == () and scope.layout == recorded, target
        assert scope.targets == (target,)


def test_without_folders_there_is_nothing_to_run_on(tmp_path: Path) -> None:
    with pytest.raises(SourcesError, match="no source folders"):
        resolve_scope(tmp_path / "out")


# --- The record on disk -----------------------------------------------------------------------


def test_round_trip(tmp_path: Path, captures: Path) -> None:
    first = layout(tmp_path, (captures, Kind.COLLECTION), (tmp_path / "X", Kind.GAME))
    first = first.with_recorded([captures / "Valorant"]).with_name(tmp_path / "X", "Ünï 剪辑")
    first = first.merged([captures / "Valorant", captures / "Anno 1800"], "Both")
    first = first.with_kept_apart([(tmp_path / "X", captures / "Valorant")])
    save_layout(first)
    assert load_layout(tmp_path / "out") == first
    data = json.loads(sources_path(tmp_path / "out").read_text(encoding="utf-8"))
    assert data["version"] == 3 and data["sources"][0]["kind"] == "collection"
    folder = sources_path(tmp_path / "out").parent
    assert {p.name for p in folder.iterdir()} == {"sources.json", "library-root"}  # no temp file


def test_clipdump_0_4_refuses_the_new_layout(tmp_path: Path) -> None:
    """Its marker reader asked for "library_root" and called anything else damaged."""
    save_layout(layout(tmp_path))
    stub = json.loads(marker_path(tmp_path / "out").read_text(encoding="utf-8"))
    assert "library_root" not in stub and stub["moved_to"] == "sources.json"


def damaged(data: dict[str, object]) -> Iterable[str]:
    yield from ("", "not json", "[]", "{}", "null")
    for key, value in {
        "version": 4,
        "sources": [{"path": "relative", "kind": "game"}],
        "games": [{"folder": "C:\\A", "output": "x"}, {"folder": "C:\\a", "output": "y"}],
        "kept_apart": [["C:\\A"]],
        "retention_days": True,
    }.items():
        yield json.dumps({**data, key: value})
    shared = [{"folder": "C:\\A", "output": "x"}, {"folder": "C:\\B", "output": "X"}]
    yield json.dumps({**data, "version": 2, "games": shared})  # 0.5 never wrote that
    yield json.dumps({**data, "sources": [{"path": str(Path.cwd()), "kind": "folder"}]})
    yield json.dumps({**data, "games": [{"folder": str(Path.cwd()), "output": "..\\up"}]})


def test_a_damaged_record_stops_everything(tmp_path: Path, captures: Path) -> None:
    out = tmp_path / "out"
    save_layout(layout(tmp_path, (captures, Kind.COLLECTION)))
    good = json.loads(sources_path(out).read_text(encoding="utf-8"))
    for content in damaged(good):
        sources_path(out).write_text(content, encoding="utf-8")
        with pytest.raises(SourcesError, match="damaged"):
            load_layout(out)
        with pytest.raises(BatchError, match="damaged"):
            run_batch(captures, out, OPTIONS)
        assert sources_path(out).read_text(encoding="utf-8") == content


def test_a_damaged_old_marker_is_an_error_too(tmp_path: Path) -> None:
    out = tmp_path / "out"
    marker_path(out).parent.mkdir(parents=True)
    for content in ("", "not json", "[]", "{}", '{"library_root": 3}', '{"library_root": "lib"}'):
        marker_path(out).write_text(content, encoding="utf-8")
        with pytest.raises(SourcesError, match="damaged"):
            load_layout(out)


def test_looking_writes_nothing(tmp_path: Path, captures: Path) -> None:
    load_layout(tmp_path / "out")
    resolve_scope(tmp_path / "out", captures)
    assert not (tmp_path / "out").exists()


def test_an_unreadable_record_is_an_error_not_an_empty_list(tmp_path: Path) -> None:
    out = tmp_path / "out"
    save_layout(layout(tmp_path))
    sources_path(out).write_bytes(b"\xff\xfe\xff")
    with pytest.raises(SourcesError, match="could not read"):
        load_layout(out)


def test_a_save_that_fails_keeps_the_old_record(
    tmp_path: Path, captures: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is written beside the old one and swapped in, never written over it."""
    save_layout(layout(tmp_path))
    before = sources_path(tmp_path / "out").read_bytes()

    def fail(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("clipdump.core.paths.os.replace", fail)
    with pytest.raises(SourcesError, match="could not save"):
        save_layout(layout(tmp_path, (captures, Kind.COLLECTION)))
    assert sources_path(tmp_path / "out").read_bytes() == before


# --- Going back to 0.5 ------------------------------------------------------------------------


def write_version_2(out: Path, *sources: Path) -> bytes:
    """A list as 0.5.1 wrote it, with its line breaks and order. Returns the file's content."""
    data = {
        "version": 2,
        "sources": [{"path": str(p), "kind": "game"} for p in sources],
        "games": [{"folder": str(p), "output": f"{p.name} ünï"} for p in sources],
        "retention_days": 30,
    }
    sources_path(out).parent.mkdir(parents=True, exist_ok=True)
    sources_path(out).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return sources_path(out).read_bytes()


def test_the_first_save_keeps_an_exact_copy_of_the_version_2_list(
    tmp_path: Path, captures: Path
) -> None:
    out = tmp_path / "out"
    before = write_version_2(out, captures / "Valorant")
    listed = load_layout(out)
    assert listed.retention_days == 30 and not backup_path(out).exists()  # looking writes nothing
    save_layout(listed)
    assert json.loads(sources_path(out).read_text(encoding="utf-8"))["version"] == 3
    assert backup_path(out).read_bytes() == before
    assert load_layout(out) == listed
    assert {p.name for p in backup_path(out).parent.iterdir()} == {
        "sources.json",
        "sources.v2.json",
        "library-root",
    }
    # What the README says: put the copy back in place.
    sources_path(out).write_bytes(backup_path(out).read_bytes())
    assert load_layout(out) == listed


def test_a_copy_that_is_there_already_is_kept(tmp_path: Path, captures: Path) -> None:
    out = tmp_path / "out"
    write_version_2(out, captures / "Valorant")
    backup_path(out).write_bytes(b"the first one")
    save_layout(load_layout(out))
    save_layout(load_layout(out))
    assert backup_path(out).read_bytes() == b"the first one"


def test_there_is_no_copy_without_a_version_2_list(tmp_path: Path, captures: Path) -> None:
    out = tmp_path / "out"
    save_layout(layout(tmp_path))
    save_layout(layout(tmp_path, (captures, Kind.COLLECTION)))
    assert not backup_path(out).exists()


def test_without_the_copy_the_version_2_list_is_not_replaced(
    tmp_path: Path, captures: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    before = write_version_2(out, captures / "Valorant")

    def fail(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("clipdump.core.sources.move_new", fail)
    with pytest.raises(SourcesError, match="could not save"):
        save_layout(load_layout(out))
    assert sources_path(out).read_bytes() == before and not backup_path(out).exists()


# --- Separating -------------------------------------------------------------------------------


def test_separating_gives_one_folder_a_free_name(tmp_path: Path) -> None:
    folders = [tmp_path / name for name in ("A/Anno", "B/Anno", "C/Anno modded")]
    layout = Layout(tmp_path / "out")
    for folder in folders:
        folder.mkdir(parents=True)
        (folder / "a.mp4").write_bytes(b"x")
        layout = layout.with_source(folder, Kind.GAME)
    a, b, modded = folders
    together = layout.merged(folders, "Anno")

    assert together.separated(modded).name_of(modded).name == "Anno modded"  # its own again
    apart = together.separated(b)
    assert apart.name_of(b).name == "Anno (B)" and apart.folders_called("Anno") == [a, modded]
    assert {frozenset(pair) for pair in apart.kept_apart} == {
        frozenset((b, a)),
        frozenset((b, modded)),
    }
    assert together.separated(b, "Old").name_of(b).name == "Old"

    with pytest.raises(SourcesError, match="keep the name"):
        together.separated(b, "ANNO")
    with pytest.raises(SourcesError, match="shares its game with no other"):
        apart.separated(b)
    with pytest.raises(SourcesError, match="not a game folder"):
        together.separated(tmp_path)
