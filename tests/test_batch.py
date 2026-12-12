"""Tests for clipdump.core.batch: the full pipeline on fixture clips (CPU path)."""

from __future__ import annotations

import dataclasses
import hashlib
import shutil
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from clipdump.core import batch, verify
from clipdump.core.batch import BatchError, BatchHooks, BatchOptions, Status, run_batch
from clipdump.core.encoder import EncodeOptions, EncodeResult, Progress, partial_path
from clipdump.core.hwdetect import detect_encoders
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.probe import probe
from clipdump.core.verify import DecodeResult, VerifyOptions
from conftest import VFR_CFR_FRAMES

OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)


def snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    """(size, mtime_ns, content hash) of every file: proves sources are never touched."""
    return {
        p.relative_to(root).as_posix(): (
            p.stat().st_size,
            p.stat().st_mtime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest(),
        )
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def files_under(root: Path) -> list[Path]:
    """Files under `root`, ignoring clipdump's own bookkeeping folder."""
    return [p for p in root.rglob("*") if p.is_file() and ".clipdump" not in p.parts]


def one_clip_tree(tmp_path: Path, clip: Path, name: str = "clip.mp4") -> Path:
    """tmp/src/Game/<name>, a copy of `clip` with its mtime preserved."""
    src = tmp_path / "src"
    target = src / "Game" / name
    target.parent.mkdir(parents=True)
    shutil.copy2(clip, target)
    return src


@pytest.mark.slow
def test_compress_then_resume(library: Path, fixture_mtime: float) -> None:
    out = library / "compressed"  # inside the source tree on purpose: scan must exclude it
    before = snapshot(library)

    first = run_batch(library, out, OPTIONS)
    details = [(r.video.relative.as_posix(), r.status.value, r.detail) for r in first.results]
    assert not first.interrupted
    assert {r.video.relative.as_posix(): r.status for r in first.results} == {
        "Already Small/tiny hevc.mp4": Status.SKIPPED,
        "Game One/clip a.mp4": Status.COMPRESSED,
        "Game One/clip b.mp4": Status.COMPRESSED,
        "Ünïcode Game/клип 剪辑.mp4": Status.COMPRESSED,
    }, details
    assert first.saved_bytes > 0

    # Mirrored structure, nothing for the skipped file, no debris.
    assert sorted(p.relative_to(out).as_posix() for p in files_under(out)) == [
        "Game One/clip a.mp4",
        "Game One/clip b.mp4",
        "Ünïcode Game/клип 剪辑.mp4",
    ]
    assert not list(out.rglob("*.partial"))

    # Sources untouched; outputs are HEVC, keep both audio tracks, and keep the source mtime.
    after = snapshot(library)
    assert {k: after[k] for k in before} == before
    two_audio = out / "Game One" / "clip b.mp4"
    info = probe(two_audio)
    assert info.video.codec_name == "hevc"
    assert [a.language for a in info.audio_streams] == ["eng", "jpn"]
    assert two_audio.stat().st_mtime == pytest.approx(fixture_mtime, abs=1.0)

    # Second run: nothing is encoded again.
    encodes: list[str] = []
    hooks = BatchHooks(on_encode=lambda video, _info: encodes.append(video.path.name))
    second = run_batch(library, out, OPTIONS, hooks)
    assert encodes == []
    assert len(second.results) == 4
    assert second.count(Status.RESUMED) == 3
    assert second.count(Status.SKIPPED) == 1


@pytest.mark.slow
def test_failed_verification_leaves_no_output_and_source_untouched(
    tmp_path: Path, clip_single_audio: Path
) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio)
    before = snapshot(src)
    strict = dataclasses.replace(
        OPTIONS, verify=VerifyOptions(ssim_threshold=1.0, segment_seconds=1.0)
    )

    result = run_batch(src, tmp_path / "out", strict)

    (only,) = result.results
    assert only.status is Status.FAILED
    assert "ssim" in only.detail
    assert files_under(tmp_path / "out") == []  # no final file and no .partial
    assert snapshot(src) == before


@pytest.mark.slow
def test_an_output_that_decodes_with_errors_is_not_kept(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the decode check objects here: the output is fine in every other way, so nothing
    else could reject it (as with QSV's out-of-order frames, see `explain_decode`)."""
    real = verify.decode_video

    def complaining(path: Path, **kwargs: Any) -> DecodeResult:
        return dataclasses.replace(real(path, **kwargs), messages=("a decode error",))

    monkeypatch.setattr(verify, "decode_video", complaining)
    src = one_clip_tree(tmp_path, clip_single_audio)
    (only,) = run_batch(src, tmp_path / "out", OPTIONS).results
    assert only.status is Status.FAILED
    assert "decode: 1 message(s): a decode error" in only.detail
    assert files_under(tmp_path / "out") == []


@pytest.mark.slow
def test_a_failed_file_does_not_stop_the_batch(tmp_path: Path, clip_single_audio: Path) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio, name="b good.mp4")
    (src / "Game" / "a bad.mp4").write_bytes(b"this is not a video" * 100)

    result = run_batch(src, tmp_path / "out", OPTIONS)

    assert [r.status for r in result.results] == [Status.FAILED, Status.COMPRESSED]
    assert len(result.failures) == 1
    assert (tmp_path / "out" / "Game" / "b good.mp4").is_file()
    assert not (tmp_path / "out" / "Game" / "a bad.mp4").exists()


def test_output_larger_than_source_is_discarded(
    tmp_path: Path, clip_single_audio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio)
    before = snapshot(src)

    def bloated_encode(
        source: Path | str,
        final: Path | str,
        options: EncodeOptions,
        *,
        on_progress: object = None,
        ffmpeg: str = "ffmpeg",
        cfr: Fraction | None = None,
        cancel: object = None,
    ) -> EncodeResult:
        partial = partial_path(Path(final))
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(b"x" * (Path(source).stat().st_size + 1000))
        return EncodeResult(partial=partial, size_bytes=partial.stat().st_size, elapsed=0.1)

    monkeypatch.setattr(batch, "encode", bloated_encode)
    result = run_batch(src, tmp_path / "out", OPTIONS)

    (only,) = result.results
    assert only.status is Status.LARGER
    assert "kept the original" in only.detail
    assert files_under(tmp_path / "out") == []
    assert snapshot(src) == before
    assert result.saved_bytes == 0


def test_dry_run_writes_nothing(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    dry = dataclasses.replace(OPTIONS, dry_run=True)
    result = run_batch(library, out, dry)

    assert result.dry_run
    assert result.count(Status.PLANNED) == 3
    assert result.count(Status.SKIPPED) == 1
    assert result.saved_bytes > 0  # an estimate
    assert not out.exists()


@pytest.mark.slow
def test_ctrl_c_stops_cleanly(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"

    def interrupt(_: Progress) -> None:
        raise KeyboardInterrupt

    result = run_batch(library, out, OPTIONS, BatchHooks(on_progress=interrupt))

    assert result.interrupted
    # "Already Small" sorts first and is skipped; the next file is the one interrupted.
    assert [r.status for r in result.results] == [Status.SKIPPED]
    assert files_under(out) == []


def test_output_directory_must_differ_from_source(tmp_path: Path, clip_single_audio: Path) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio)
    with pytest.raises(BatchError, match="different"):
        run_batch(src, src, OPTIONS)


@pytest.mark.slow
def test_hooks_see_each_stage(tmp_path: Path, clip_single_audio: Path) -> None:
    src = one_clip_tree(tmp_path, clip_single_audio)
    events: list[str] = []
    updates: list[Progress] = []
    hooks = BatchHooks(
        on_file=lambda i, n, _v: events.append(f"file {i}/{n}"),
        on_encode=lambda _v, info: events.append(f"encode {info.duration:.0f}s"),
        on_progress=updates.append,
        on_verify=lambda _v: events.append("verify"),
        on_result=lambda r: events.append(r.status.value),
    )

    run_batch(src, tmp_path / "out", OPTIONS, hooks)

    assert events == ["file 1/1", "encode 3s", "verify", "compressed"]
    assert updates
    assert updates[-1].done


@pytest.mark.slow
def test_batch_hands_the_same_cfr_rate_to_encode_and_verify(
    tmp_path: Path, clip_vfr_gaps: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Force the constant-rate decision on the CPU path: the output has 55 frames to the
    source's 43, so it only verifies if verify was told the same rate as encode."""
    monkeypatch.setattr(batch, "cfr_rate", lambda info, encoder: Fraction(60))
    src = one_clip_tree(tmp_path, clip_vfr_gaps)
    result = run_batch(src, tmp_path / "out", OPTIONS)
    (only,) = result.results
    assert only.status is Status.COMPRESSED, only.detail
    assert probe(tmp_path / "out" / "Game" / "clip.mp4").video.nb_frames == VFR_CFR_FRAMES


@pytest.mark.slow
@pytest.mark.hardware
def test_qsv_compresses_a_vfr_source(tmp_path: Path, clip_vfr_gaps: Path) -> None:
    if Encoder.QSV not in detect_encoders().working:
        pytest.skip("hevc_qsv does not work on this machine")
    options = dataclasses.replace(
        OPTIONS, encode=EncodeOptions(get_preset("balanced"), Encoder.QSV)
    )
    src = one_clip_tree(tmp_path, clip_vfr_gaps)
    result = run_batch(src, tmp_path / "out", options)
    (only,) = result.results
    assert only.status in (Status.COMPRESSED, Status.LARGER), only.detail
