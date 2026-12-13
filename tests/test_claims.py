"""Which clip has an output path that several clips want (invariant 13, core/claims.py).

The rule itself is tested with placeholder files: whose copy it is shows in the modified time.
What compress, replace and the overview make of it is tested with real clips at the end.
"""

from __future__ import annotations

import hashlib
import os
import random
import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from clipdump.core.batch import BatchOptions, Status, run_batch
from clipdump.core.claims import Claims, Taken
from clipdump.core.encoder import EncodeOptions
from clipdump.core.migrate import apply, plan_edit
from clipdump.core.overview import FileState, build_overview
from clipdump.core.paths import QUARANTINE_DIRNAME, path_key
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.quarantine import (
    State,
    confirm_and_replace,
    load_manifest,
    plan_replace,
    restore,
)
from clipdump.core.scan import VideoFile, output_path, scan_layout
from clipdump.core.sources import Kind, Layout, Source, load_layout, save_layout
from clipdump.core.vault import CompressedOutput, Vault, default_vault_path
from clipdump.core.verify import VerifyOptions

OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)
T0 = 1_700_000_000_000_000_000


def put(path: Path, second: int, content: bytes = b"x") -> Path:
    """A file with a modified time of its own."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    stamp = T0 + second * 1_000_000_000
    os.utime(path, ns=(stamp, stamp))
    return path


class Game:
    """One game with the folders A and B (listed in this order), both called Rust."""

    def __init__(self, tmp_path: Path) -> None:
        root = tmp_path.resolve()
        self.a, self.b, self.out = root / "A" / "Rust", root / "B" / "Rust", root / "out"
        self.a.mkdir(parents=True)
        self.b.mkdir(parents=True)
        self.layout = Layout(self.out, (Source(self.a, Kind.GAME), Source(self.b, Kind.GAME)))

    def problems(self, taken: Taken | None = None) -> dict[str, str]:
        """`A/clip.mp4` -> why it has no output path."""
        return {
            f"{v.path.parent.parent.name}/{v.path.name}": v.problem
            for v in scan_layout(self.layout, taken=taken)
        }


@pytest.fixture
def game(tmp_path: Path) -> Game:
    return Game(tmp_path)


# --- The rule ---------------------------------------------------------------------------------


def test_without_a_finished_copy_nobody_gets_the_path(game: Game) -> None:
    put(game.a / "clip.mp4", 1)
    put(game.b / "CLIP.MP4", 2)
    put(game.b / "other.mp4", 3)
    found = game.problems()
    assert str(game.b / "CLIP.MP4") in found["A/clip.mp4"]  # each names the other
    assert str(game.a / "clip.mp4") in found["B/CLIP.MP4"]
    assert found["B/other.mp4"] == ""


def test_different_extensions_meet_in_one_copy_across_folders(game: Game) -> None:
    put(game.a / "clip.avi", 1)
    put(game.b / "clip.mkv", 2)
    put(game.b / "clip.mp4", 3)
    found = game.problems()
    assert found["A/clip.avi"] and found["B/clip.mkv"] and not found["B/clip.mp4"]


@pytest.mark.parametrize("owner", ["A", "B"])
def test_a_finished_copy_stays_with_its_clip(game: Game, owner: str) -> None:
    put(game.a / "clip.mp4", 1)
    put(game.b / "clip.mp4", 2)
    put(game.out / "Rust" / "clip.mp4", 1 if owner == "A" else 2)
    found = game.problems()
    other = "B" if owner == "A" else "A"
    assert found[f"{owner}/clip.mp4"] == ""
    assert (
        f"compressed copy of {game.layout.sources[owner == 'B'].path}" in found[f"{other}/clip.mp4"]
    )


def test_a_copy_that_is_nobodys_blocks_everyone(game: Game) -> None:
    put(game.a / "clip.mp4", 1)
    put(game.b / "clip.mp4", 2)
    put(game.out / "Rust" / "clip.mp4", 3)
    assert all(game.problems().values())


def test_the_same_clip_twice_counts_once_for_the_folder_listed_first(game: Game) -> None:
    put(game.a / "clip.mp4", 1)
    put(game.b / "clip.mp4", 1)
    put(game.out / "Rust" / "clip.mp4", 1)
    found = game.problems()
    assert found["A/clip.mp4"] == ""
    assert "looks like the same clip as" in found["B/clip.mp4"]


def test_a_selection_does_not_hide_the_other_clip(game: Game) -> None:
    """Compressing only B still sees that A has a clip there."""
    put(game.a / "clip.mp4", 1)
    put(game.b / "clip.mp4", 2)
    for target in (game.b, game.b / "clip.mp4"):
        (only,) = scan_layout(game.layout, [target])
        assert str(game.a / "clip.mp4") in only.problem


def test_clips_of_a_nested_game_are_not_rivals(game: Game) -> None:
    """A/Rust/2025 is listed as a game of its own, so its clips do not go to Rust/2025."""
    put(game.a / "2025" / "clip.mp4", 1)
    put(game.b / "2025" / "clip.mp4", 2)
    assert all(game.problems().values())
    nested = game.layout.with_source(game.a / "2025", Kind.GAME)
    assert [v.problem for v in scan_layout(nested)] == ["", ""]


def test_the_path_of_a_replaced_clip_stays_taken(game: Game) -> None:
    """Also if that clip cannot be seen: its folder was taken off the list, or it was deleted."""
    original = game.a / "clip.mp4"
    put(game.b / "clip.mp4", 2)
    place = path_key(game.out / "Rust" / "clip.mp4")
    taken = Taken(frozenset({path_key(original)}), {place: original})
    assert f"kept for {original}" in game.problems(taken)["B/clip.mp4"]
    put(original, 1)  # the compressed file that is there now
    found = game.problems(taken)
    assert found["A/clip.mp4"] == "" and found["B/clip.mp4"]


def test_a_replaced_clip_does_not_claim_a_copy_of_another(game: Game) -> None:
    """A was replaced, so its copy is not in the output folder: the one there is B's, even if
    both clips have the same modified time."""
    put(game.a / "clip.mp4", 1)
    put(game.b / "clip.mp4", 1)
    place = put(game.out / "Rust" / "clip.mp4", 1)
    original = game.a / "clip.mp4"
    taken = Taken(frozenset({path_key(original)}), {path_key(place): original})
    assert game.problems(taken) == {"A/clip.mp4": "", "B/clip.mp4": ""}
    assert Claims(game.layout, taken).owners(place, [original, game.b / "clip.mp4"]) == [
        game.b / "clip.mp4"
    ]


def test_random_games_never_put_two_clips_into_one_place(tmp_path: Path) -> None:
    """Folder trees with names that repeat, extensions that meet, copies that are there or not."""
    rng = random.Random(6)
    contested = 0
    for number in range(80):
        root = (tmp_path / str(number)).resolve()
        for _ in range(rng.randint(3, 10)):
            inside = [rng.choice(["Rust", "rust", "Tekken"]), *rng.choices(["x", "y"], k=1)]
            name = f"{rng.choice(['x', 'y'])}.{rng.choice(['mp4', 'avi', 'mkv'])}"
            put(
                root.joinpath(rng.choice("AB"), *inside[: rng.randint(1, 2)], name),
                rng.randint(1, 4),
            )
        layout = Layout(root / "out", (Source(root / "A", Kind.COLLECTION),))
        layout = layout.with_source(root / "B", Kind.COLLECTION)
        if rng.random() < 0.5 and len(layout.game_folders()) > 1:
            layout = layout.merged(layout.game_folders(), "All")
        places = [layout.place_of(v.path) for v in scan_layout(layout)]
        for place in places:
            if place is not None and rng.random() < 0.5:
                put(place, rng.randint(1, 4))
        videos = scan_layout(layout)
        free: list[VideoFile] = [v for v in videos if not v.problem]
        targets = {path_key(output_path(v, layout.out_dir)) for v in free}
        assert len(targets) == len(free)
        contested += len(videos) - len(free)
        # What one clip is told does not depend on which others were looked at.
        for video in videos:
            (alone,) = scan_layout(layout, [video.path])
            assert alone == video
    assert contested > 50


# --- With real clips --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def clips(
    tmp_path_factory: pytest.TempPathFactory, make_clip: Callable[..., Path]
) -> tuple[Path, Path, Path]:
    """Three tiny clips: 1 s, another of 1 s, and one of 2 s."""
    root = tmp_path_factory.mktemp("clips")
    return (
        make_clip(root / "1.mp4", duration=1.0, size="160x90"),
        make_clip(root / "2.mp4", duration=1.0, size="192x108"),
        make_clip(root / "3.mp4", duration=2.0, size="160x90"),
    )


def record(clip: Path, target: Path, second: int) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(clip, target)
    os.utime(target, ns=(T0 + second * 10**9, T0 + second * 10**9))
    return target


def compress(game: Game) -> dict[str, Status]:
    with Vault.open(default_vault_path(game.out)) as vault:
        results = run_batch(None, game.out, OPTIONS, vault=vault).results
    return {f"{r.video.path.parent.parent.name}/{r.video.path.name}": r.status for r in results}


def records(game: Game) -> list[CompressedOutput]:
    with Vault.open(default_vault_path(game.out)) as vault:
        return vault.compressed_outputs()


@pytest.mark.slow
def test_equal_times_are_told_apart_by_length(game: Game, clips: tuple[Path, Path, Path]) -> None:
    """Two different clips with one modified time: the copy is B's, though A is listed first."""
    record(clips[0], game.a / "clip.mp4", 1)
    record(clips[2], game.b / "clip.mp4", 1)
    record(clips[2], game.out / "Rust" / "clip.mp4", 1)
    found = game.problems()
    assert found["A/clip.mp4"] and not found["B/clip.mp4"]
    put(game.out / "Rust" / "clip.mp4", 1, b"not a video")
    assert all(game.problems().values())


@pytest.mark.slow
def test_compress_and_overview_agree_on_shared_folders(
    game: Game, clips: tuple[Path, Path, Path]
) -> None:
    record(clips[0], game.a / "a.mp4", 1)
    save_layout(game.layout)
    assert compress(game) == {"A/a.mp4": Status.COMPRESSED}
    copy = (game.out / "Rust" / "a.mp4").read_bytes()

    record(clips[1], game.b / "a.mp4", 2)  # wants A's place
    record(clips[1], game.b / "b.mp4", 3)  # has its own
    expected = {
        "A/a.mp4": Status.RESUMED,
        "B/a.mp4": Status.CONFLICT,
        "B/b.mp4": Status.COMPRESSED,
    }
    assert compress(game) == expected
    assert (game.out / "Rust" / "a.mp4").read_bytes() == copy
    assert {p.name for p in (game.out / "Rust").iterdir()} == {"a.mp4", "b.mp4"}
    states = {
        (f.video.path.parent, f.video.path.name): f.state
        for f in build_overview(game.out, get_preset("archive")).files
    }
    assert states == {
        (game.a, "a.mp4"): FileState.COMPRESSED,
        (game.b, "a.mp4"): FileState.CONFLICT,
        (game.b, "b.mp4"): FileState.COMPRESSED,
    }


@pytest.mark.slow
def test_replace_refuses_a_clip_that_does_not_hold_the_copy(
    game: Game, clips: tuple[Path, Path, Path]
) -> None:
    """B made the copy (and has the record), but A looks like the same clip and is listed first.
    Neither original may be replaced: A was never compressed, and B does not have the place."""
    record(clips[0], game.b / "clip.mp4", 1)
    save_layout(game.layout)
    assert compress(game) == {"B/clip.mp4": Status.COMPRESSED}
    assert len(plan_replace(game.out, records(game)).candidates) == 1
    record(clips[0], game.a / "clip.mp4", 1)
    plan = plan_replace(game.out, records(game))
    assert plan.candidates == ()
    assert "looks like the same clip as" in plan.skipped[0].reason


@pytest.mark.slow
def test_a_replaced_clip_keeps_its_place_until_it_is_restored(
    game: Game, clips: tuple[Path, Path, Path]
) -> None:
    record(clips[0], game.a / "clip.mp4", 1)
    save_layout(game.layout)
    compress(game)
    copy = (game.out / "Rust" / "clip.mp4").read_bytes()
    (done,) = confirm_and_replace(plan_replace(game.out, records(game)), confirm=lambda r: r.word)
    assert done.ok and not (game.out / "Rust" / "clip.mp4").exists()

    record(clips[1], game.b / "clip.mp4", 2)
    assert compress(game) == {"A/clip.mp4": Status.SKIPPED, "B/clip.mp4": Status.CONFLICT}
    save_layout(load_layout(game.out).without_source(game.a))  # now only the manifest knows
    assert compress(game) == {"B/clip.mp4": Status.CONFLICT}
    assert not (game.out / "Rust" / "clip.mp4").exists()

    (back,) = restore(game.out, None)
    assert back.ok and (game.out / "Rust" / "clip.mp4").read_bytes() == copy


def two_different_clips_at_one_path(game: Game, clips: tuple[Path, Path, Path]) -> dict[Path, str]:
    """A/clip.mp4 and B/clip.mp4, compressed while the two were separate games. Returns each
    folder's original content."""
    record(clips[0], game.a / "clip.mp4", 1)
    record(clips[1], game.b / "clip.mp4", 2)
    save_layout(game.layout.with_name(game.b, "Rust (B)"))
    assert set(compress(game).values()) == {Status.COMPRESSED}
    return {f: content(f / "clip.mp4") for f in (game.a, game.b)}


def content(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def replace_in(game: Game, *names: str) -> None:
    plan = plan_replace(game.out, records(game), games=names)
    assert plan.candidates and not plan.skipped
    assert all(r.ok for r in confirm_and_replace(plan, confirm=lambda r: r.word))


@pytest.mark.slow
@pytest.mark.parametrize("b_first", [False, True], ids=["A first", "B first"])
@pytest.mark.parametrize("replaced", ["A", "B", "AB"])
def test_no_original_is_lost_by_merging_in_between(
    game: Game, clips: tuple[Path, Path, Path], replaced: str, b_first: bool
) -> None:
    """Replace, merge, restore, for two clips that then want one place. Whoever finds it taken is
    told to separate the folders; after doing that, everything is as it was."""
    originals = two_different_clips_at_one_path(game, clips)
    folders = {"A": game.a, "B": game.b}
    replace_in(game, *[{"A": "Rust", "B": "Rust (B)"}[one] for one in replaced])
    merge = load_layout(game.out).merged([game.a, game.b], "Rust")
    apply(plan_edit(merge))

    order = sorted(replaced, reverse=b_first)
    for one in order:
        folder = folders[one]
        clip = folder / "clip.mp4"
        (result,) = restore(game.out, [clip])
        if not result.ok:
            (held,) = load_manifest(folder)
            assert held.state == State.REPLACED and content(clip) != originals[folder]
            assert content(Path(held.quarantined)) == originals[folder]  # untouched
            other = game.b if folder == game.a else game.a
            assert f"the compressed copy of {other / 'clip.mp4'} is there" in result.detail
            assert f'sources separate "{folder}"' in result.detail
            assert held.quarantined in result.detail
            apply(plan_edit(load_layout(game.out).separated(folder)))  # what it said
            (result,) = restore(game.out, [clip])
        assert result.ok, result.detail
        assert content(clip) == originals[folder]
    # One clip is compressed already or waits for its place; none is lost, and separating the
    # folders makes both count again.
    if len(load_layout(game.out).folders_called("Rust")) > 1:
        apply(plan_edit(load_layout(game.out).separated(game.b)))
    assert {f: content(f / "clip.mp4") for f in folders.values()} == originals
    assert set(compress(game).values()) == {Status.RESUMED}
    assert len(list(game.out.rglob("*.mp4"))) == 2


@pytest.mark.slow
def test_a_place_taken_by_an_unknown_file_says_so(
    game: Game, clips: tuple[Path, Path, Path]
) -> None:
    """No other folder shares the game, so separating would not help."""
    record(clips[0], game.a / "clip.mp4", 1)
    save_layout(game.layout.without_source(game.b))
    compress(game)
    replace_in(game, "rust")
    put(game.out / "Rust" / "clip.mp4", 9, b"mine")
    (result,) = restore(game.out, None)
    assert not result.ok and "another file is there. Move or rename that file" in result.detail
    assert (game.out / "Rust" / "clip.mp4").read_bytes() == b"mine"

    # Off the list, the recorded place is all that is known: a name of its own is the way out.
    save_layout(replace(load_layout(game.out), sources=(), games=()))
    (result,) = restore(game.out, [game.a / "clip.mp4"])
    assert "not found" in result.detail  # its quarantine is not known any more
    save_layout(load_layout(game.out).with_source(game.b, Kind.GAME))
    save_layout(replace(load_layout(game.out), old_homes=(game.a,)))
    (result,) = restore(game.out, None)
    assert not result.ok and "sources add" in result.detail


@pytest.mark.slow
def test_replace_covers_every_folder_of_the_chosen_game_and_no_other(
    game: Game, clips: tuple[Path, Path, Path]
) -> None:
    inner = game.a / "Halo"  # a game of its own inside a folder of Rust
    record(clips[0], game.a / "a.mp4", 1)
    record(clips[1], game.b / "b.mp4", 2)
    record(clips[2], inner / "c.mp4", 3)
    save_layout(game.layout.with_source(inner, Kind.GAME))
    compress(game)
    everything = plan_replace(game.out, records(game))
    rust = plan_replace(game.out, records(game), games=["rust"])
    assert {c.source.name for c in everything.candidates} == {"a.mp4", "b.mp4", "c.mp4"}
    assert {c.source.name for c in rust.candidates} == {"a.mp4", "b.mp4"}
    assert everything.limited_to(["RUST"]).candidates == rust.candidates
    assert all(r.ok for r in confirm_and_replace(rust, confirm=lambda r: r.word))
    for folder in (game.a, game.b):  # each original stays in its own folder, on its own drive
        assert len(load_manifest(folder)) == 1
    assert not (inner / QUARANTINE_DIRNAME).exists()


@pytest.mark.slow
def test_the_replacement_itself_is_not_named_as_the_holder(
    game: Game, clips: tuple[Path, Path, Path]
) -> None:
    """clip.avi was replaced by clip.mkv, which has the modified time that all its copies have."""
    record(clips[0], game.a / "clip.avi", 1)
    save_layout(game.layout)
    compress(game)
    replace_in(game, "Rust")
    record(game.a / "clip.mkv", game.out / "Rust" / "clip.mkv", 1)  # a copy made by hand
    (result,) = restore(game.out, None)
    assert not result.ok and "but another file is there" in result.detail
