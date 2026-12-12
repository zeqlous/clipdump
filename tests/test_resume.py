"""Tests for the resume check: an existing output is done only if it matches its source."""

from __future__ import annotations

import dataclasses
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from clipdump.core import batch, volume
from clipdump.core.batch import BatchOptions, Status, run_batch, snapshot_rows
from clipdump.core.encoder import EncodeOptions, EncodeResult, encode
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.vault import Vault, default_vault_path
from clipdump.core.verify import VerifyOptions

OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)
# Not a whole second (or even a whole microsecond): a float round trip would lose digits.
# A multiple of 100 ns, which is what NTFS can store.
PRECISE_NS = 1_705_320_000_123_456_700


def one_clip_tree(tmp_path: Path, clip: Path) -> tuple[Path, Path]:
    src = tmp_path / "src"
    target = src / "Game" / "clip.mp4"
    target.parent.mkdir(parents=True)
    shutil.copy2(clip, target)
    return src, target


def set_mtime(path: Path, mtime_ns: int) -> None:
    os.utime(path, ns=(mtime_ns, mtime_ns))


def state(path: Path) -> tuple[bytes, int]:
    return path.read_bytes(), path.stat().st_mtime_ns


@pytest.mark.slow
def test_exact_nanosecond_mtime_resumes_and_100ns_off_conflicts(
    tmp_path: Path, clip_single_audio: Path
) -> None:
    src, clip = one_clip_tree(tmp_path, clip_single_audio)
    set_mtime(clip, PRECISE_NS)
    out = tmp_path / "out"
    output = out / "Game" / "clip.mp4"

    run_batch(src, out, OPTIONS)
    assert output.stat().st_mtime_ns == PRECISE_NS
    assert run_batch(src, out, OPTIONS).count(Status.RESUMED) == 1

    set_mtime(output, PRECISE_NS + 100)
    (only,) = run_batch(src, out, OPTIONS).results
    assert only.status is Status.CONFLICT


@pytest.mark.slow
def test_edited_source_leaves_the_stale_output_alone(
    tmp_path: Path, clip_single_audio: Path, clip_two_audio: Path
) -> None:
    src, clip = one_clip_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    run_batch(src, out, OPTIONS)
    output = out / "Game" / "clip.mp4"
    before = state(output)

    mtime = clip.stat().st_mtime_ns
    shutil.copyfile(clip_two_audio, clip)  # re-edited: new content
    set_mtime(clip, mtime + 60_000_000_000)
    result = run_batch(src, out, OPTIONS)

    (only,) = result.results
    assert only.status is Status.CONFLICT
    assert "modified time" in only.detail and str(output.resolve()) in only.detail
    assert result.conflicts == [only] and not result.failures
    assert snapshot_rows(result)[0].failed == 1
    assert snapshot_rows(result)[0].compressed_files == 0
    assert state(output) == before


@pytest.mark.slow
def test_same_mtime_but_different_length_conflicts(
    tmp_path: Path, clip_single_audio: Path, clip_two_audio: Path
) -> None:
    src, clip = one_clip_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    run_batch(src, out, OPTIONS)
    before = state(out / "Game" / "clip.mp4")

    mtime = clip.stat().st_mtime_ns
    shutil.copyfile(clip_two_audio, clip)  # 4 s instead of 3 s
    set_mtime(clip, mtime)

    (only,) = run_batch(src, out, OPTIONS).results
    assert only.status is Status.CONFLICT and "length differs" in only.detail
    assert state(out / "Game" / "clip.mp4") == before


def test_unreadable_existing_output_conflicts_and_survives(
    tmp_path: Path, clip_single_audio: Path
) -> None:
    src, clip = one_clip_tree(tmp_path, clip_single_audio)
    output = tmp_path / "out" / "Game" / "clip.mp4"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"someone else's file")
    set_mtime(output, clip.stat().st_mtime_ns)

    dry = dataclasses.replace(OPTIONS, dry_run=True)
    for options in (dry, OPTIONS):
        (only,) = run_batch(src, tmp_path / "out", options).results
        assert only.status is Status.CONFLICT
    assert output.read_bytes() == b"someone else's file"


@pytest.mark.slow
def test_deleted_clipdump_folder_still_resumes_and_rewrites_the_marker(
    library: Path, tmp_path: Path
) -> None:
    # Also the v0.1 case: v0.1 wrote no .clipdump, copied mtime_ns and required this duration.
    out = tmp_path / "out"
    with Vault.open(default_vault_path(out)) as vault:
        assert run_batch(library, out, OPTIONS, vault=vault).count(Status.COMPRESSED) == 3
    shutil.rmtree(out / ".clipdump")

    again = run_batch(library, out, OPTIONS)
    assert again.count(Status.RESUMED) == 3
    assert (out / ".clipdump" / "library-root").is_file()


@pytest.mark.slow
def test_resume_probes_are_cached(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, _ = one_clip_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    calls: list[Path] = []
    real = batch.run_ffprobe

    def counting(path: Path | str, **kwargs: object) -> dict[str, object]:
        calls.append(Path(path))
        return real(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(batch, "run_ffprobe", counting)
    for expected in (1, 2, 2):  # compress: source; first resume: output; then nothing
        with Vault.open(default_vault_path(out)) as vault:
            run_batch(src, out, OPTIONS, vault=vault)
        assert len(calls) == expected


def interfering_encode(
    monkeypatch: pytest.MonkeyPatch, meddle: Callable[[Path, Path], object]
) -> None:
    """Run the real encode, then `meddle(source, final)` before verification and commit."""

    def wrapped(
        source: Path, final: Path, options: EncodeOptions, **kwargs: object
    ) -> EncodeResult:
        result = encode(source, final, options, **kwargs)  # type: ignore[arg-type]
        meddle(source, final)
        return result

    monkeypatch.setattr(batch, "encode", wrapped)


@pytest.mark.slow
def test_source_changed_during_encode_is_not_committed(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, _ = one_clip_tree(tmp_path, clip_single_audio)
    interfering_encode(monkeypatch, lambda source, _final: set_mtime(source, PRECISE_NS))

    (only,) = run_batch(src, tmp_path / "out", OPTIONS).results

    assert only.status is Status.FAILED and "changed" in only.detail
    assert list((tmp_path / "out" / "Game").iterdir()) == []


@pytest.mark.slow
def test_output_that_appears_during_encode_is_not_overwritten(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, _ = one_clip_tree(tmp_path, clip_single_audio)
    interfering_encode(monkeypatch, lambda _source, final: final.write_bytes(b"theirs"))

    (only,) = run_batch(src, tmp_path / "out", OPTIONS).results

    assert only.status is Status.CONFLICT
    assert [p.name for p in (tmp_path / "out" / "Game").iterdir()] == ["clip.mp4"]
    assert (tmp_path / "out" / "Game" / "clip.mp4").read_bytes() == b"theirs"


@pytest.mark.slow
def test_output_that_appears_right_before_the_rename_is_not_overwritten(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The narrowest race: after verification and every other check, just before the rename."""
    src, _ = one_clip_tree(tmp_path, clip_single_audio)
    real = batch.commit_output

    def late(partial: Path, final: Path, source: Path) -> None:
        final.write_bytes(b"theirs")
        real(partial, final, source)

    monkeypatch.setattr(batch, "commit_output", late)
    (only,) = run_batch(src, tmp_path / "out", OPTIONS).results

    assert only.status is Status.CONFLICT and "appeared" in only.detail
    assert [p.name for p in (tmp_path / "out" / "Game").iterdir()] == ["clip.mp4"]
    assert (tmp_path / "out" / "Game" / "clip.mp4").read_bytes() == b"theirs"


# --- Volume timestamp precision -----------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "tolerance"),
    [("NTFS", 0), ("ReFS", 0), (None, 0), ("FAT", 2e9), ("FAT32", 2e9), ("exFAT", 2e9)],
)
def test_tolerance_by_filesystem(name: str | None, tolerance: float) -> None:
    assert volume.tolerance_for_filesystem(name) == tolerance


def test_filesystem_name_of_a_real_folder(tmp_path: Path) -> None:
    name = volume.filesystem_name(tmp_path)
    assert name if os.name == "nt" else name is None


@pytest.mark.slow
def test_fat_output_volume_allows_two_seconds(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, clip = one_clip_tree(tmp_path, clip_single_audio)
    out = tmp_path / "out"
    run_batch(src, out, OPTIONS)
    output = out / "Game" / "clip.mp4"
    monkeypatch.setattr(volume, "filesystem_name", lambda _path: "exFAT")

    set_mtime(output, clip.stat().st_mtime_ns + 2_000_000_000)
    assert run_batch(src, out, OPTIONS).count(Status.RESUMED) == 1
    set_mtime(output, clip.stat().st_mtime_ns + 2_000_000_100)
    assert run_batch(src, out, OPTIONS).count(Status.CONFLICT) == 1
