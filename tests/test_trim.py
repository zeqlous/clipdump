"""Tests for clipdump.core.trim: pure range/keyframe logic, then real cuts with ffmpeg."""

from __future__ import annotations

import dataclasses
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from clipdump.core import job
from clipdump.core import trim as trim_module
from clipdump.core.encoder import EncodeOptions, partial_path
from clipdump.core.job import JobError
from clipdump.core.outputs import OUTPUT_TAG
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.probe import probe
from clipdump.core.trim import (
    Keyframe,
    build_trim_command,
    check_range,
    parse_keyframes,
    snap_to_keyframe,
    trim,
)
from clipdump.core.verify import DecodeResult

FAST = EncodeOptions(get_preset("archive"), Encoder.CPU)


def arg_after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


# --- Pure -----------------------------------------------------------------------------------


def test_check_range_accepts_a_valid_range() -> None:
    check_range(1.0, 2.0, 3.0)
    check_range(0.0, 3.0, 3.0)  # the whole clip


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [(2.0, 2.0, "after --start"), (2.0, 1.0, "after --start"), (0.0, 3.5, "past the end")],
)
def test_check_range_rejects(start: float, end: float, message: str) -> None:
    with pytest.raises(JobError, match=message):
        check_range(start, end, 3.0)


def test_parse_keyframes_keeps_only_keyframes_relative_to_the_file_start() -> None:
    data = {
        "packets": [
            {"pts_time": "10.500000", "flags": "K__"},
            {"pts_time": "10.533333", "flags": "___"},
            {"pts_time": "N/A", "flags": "K__"},
            {"pts_time": "11.500000", "dts_time": "11.400000", "flags": "K_"},
        ]
    }
    assert parse_keyframes(data, file_start=10.5) == [Keyframe(0.0), Keyframe(1.0, 0.1)]
    assert parse_keyframes({}) == []


def test_snap_to_keyframe() -> None:
    keyframes = [Keyframe(0.0), Keyframe(2.0), Keyframe(4.0, 0.1)]
    assert snap_to_keyframe(keyframes, 3.9) == Keyframe(2.0)
    assert snap_to_keyframe(keyframes, 4.0) == Keyframe(4.0, 0.1)
    assert snap_to_keyframe(keyframes, 3.9999999) == Keyframe(
        4.0, 0.1
    )  # rounding in the stored times
    assert snap_to_keyframe([Keyframe(1.0)], 0.5) is None


def test_copy_command_is_lossless_and_tagged() -> None:
    cmd = build_trim_command(Path("in.mp4"), Path("out.mp4"), 2.0, 5.0, source_codec="h264")
    assert "-tag:v" not in cmd  # only HEVC has one
    assert arg_after(cmd, "-c") == "copy"
    assert float(arg_after(cmd, "-ss")) == pytest.approx(1.995)  # just before the keyframe,
    assert arg_after(cmd, "-copypriorss") == "0"  # and nothing from before that is kept
    assert float(arg_after(cmd, "-t")) == pytest.approx(3.005)  # still ends at 5.0
    assert arg_after(cmd, "-map_chapters") == "-1"
    assert arg_after(cmd, "-metadata").startswith(f"{OUTPUT_TAG}=trim ")
    assert cmd[-1] == str(partial_path(Path("out.mp4")))


def test_a_cut_from_the_very_start_does_not_drop_anything() -> None:
    cmd = build_trim_command(Path("in.mkv"), Path("o.mkv"), 0.0, 5.0, source_codec="h264")
    assert float(arg_after(cmd, "-ss")) == 0 and "-copypriorss" not in cmd


@pytest.mark.parametrize(("lead", "seek"), [(0.1, 1.995), (0.2, 1.995 - (0.2 - 3 / 23))])
def test_a_long_lead_seeks_further_back(lead: float, seek: float) -> None:
    cmd = build_trim_command(Path("in.ts"), Path("o.mp4"), 2.0, 5.0, source_codec="hevc", lead=lead)
    assert float(arg_after(cmd, "-ss")) == pytest.approx(seek, abs=1e-5)


def test_precise_command_reencodes_from_the_exact_start() -> None:
    cmd = build_trim_command(
        Path("in.mp4"), Path("out.mkv"), 2.5, 4.0, source_codec="hevc", precise=FAST
    )
    assert float(arg_after(cmd, "-ss")) == pytest.approx(2.5)
    assert arg_after(cmd, "-c:v") == "libx265"
    assert arg_after(cmd, "-c:a") == "copy"
    assert "-tag:v" not in cmd  # mkv


@pytest.mark.parametrize(("name", "tagged"), [("o.mp4", True), ("o.MOV", True), ("o.mkv", False)])
def test_a_lossless_cut_of_hevc_is_tagged_hvc1(name: str, tagged: bool) -> None:
    cmd = build_trim_command(Path("in.mkv"), Path(name), 0.0, 5.0, source_codec="hevc")
    assert ("-tag:v" in cmd) is tagged
    if tagged:
        assert arg_after(cmd, "-tag:v") == "hvc1"


# --- Real cuts --------------------------------------------------------------------------------


@pytest.mark.slow
@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
def test_lossless_trim_snaps_to_the_previous_keyframe(
    clip_keyframes: Path, tmp_path: Path, suffix: str
) -> None:
    before = clip_keyframes.stat()
    final = tmp_path / f"cut{suffix}"
    result = trim(clip_keyframes, final, 2.5, 5.0)

    assert result.start == pytest.approx(2.0)
    assert result.snapped
    assert result.report.passed
    info = probe(final)
    assert info.duration == pytest.approx(3.0, abs=0.5)
    assert len(info.audio_streams) == 2
    assert info.video.codec_name == "h264"  # copied, not re-encoded
    assert info.tags[OUTPUT_TAG].startswith("trim ")
    assert not partial_path(final).exists()
    after = clip_keyframes.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def frame_hashes(path: Path) -> list[str]:
    cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough"]
    done = subprocess.run([*cmd, "-f", "framemd5", "-"], capture_output=True, text=True, timeout=60)
    return [x.split(",")[-1].strip() for x in done.stdout.splitlines() if not x.startswith("#")]


X264_B = ["-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-g", "60"]
X265_B = ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params"]
X265_B += ["log-level=error:keyint=60:bframes=3"]  # open GOPs, and stored far ahead


@pytest.mark.slow
@pytest.mark.parametrize("suffix", [".mp4", ".mkv", ".ts", ".flv"])
@pytest.mark.parametrize("video", [X264_B, X265_B], ids=["h264", "hevc"])
def test_a_lossless_cut_with_b_frames_starts_at_its_keyframe(
    tmp_path: Path, make_clip: Callable[..., Path], suffix: str, video: list[str]
) -> None:
    source = make_clip(
        tmp_path / f"clip{suffix}", duration=8.0, size="320x240", audio_tracks=1, video_args=video
    )
    frames = frame_hashes(source)
    # `.ts` and `.flv` start a moment late, so 4.5 is after the keyframe of frame 120 in all.
    result = trim(source, tmp_path / "cut.mp4", 4.5, 7.0)
    assert result.start == pytest.approx(4.0, abs=0.05)
    cut = frame_hashes(tmp_path / "cut.mp4")
    assert cut[:80] == frames[120:200]
    out = probe(tmp_path / "cut.mp4")
    assert out.duration == pytest.approx(3.0, abs=0.25)
    assert (out.video.start_time or 0) - out.start_time < 0.25  # with its sound


@pytest.mark.slow
def test_a_cut_whose_picture_starts_late_is_not_kept(
    tmp_path: Path, make_clip: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its length is right and it decodes without errors, so no other check would object."""
    late = make_clip(tmp_path / "late.mkv", duration=4.0, size="320x240", video_delay=1.0)
    source = make_clip(tmp_path / "clip.mkv", duration=8.0, size="320x240", video_args=X264_B)

    def missed(cmd: list[str], on_progress: object = None, **_: object) -> None:
        shutil.copyfile(late, cmd[-1])

    monkeypatch.setattr(trim_module, "run_ffmpeg", missed)
    with pytest.raises(JobError, match=r"video start: the picture starts 1\.0"):
        trim(source, tmp_path / "cut.mkv", 2.0, 7.0)
    assert not (tmp_path / "cut.mkv").exists()


@pytest.mark.slow
def test_a_lossless_cut_from_mkv_to_mp4_is_really_hvc1(
    clip_dir: Path, tmp_path: Path, make_clip: Callable[..., Path], codec_tag: Callable[..., str]
) -> None:
    params = "log-level=error:keyint=30:bframes=0"
    args = ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params", params]
    source = make_clip(clip_dir / "hevc_cut.mkv", duration=3.0, size="320x240", video_args=args)
    result = trim(source, tmp_path / "cut.mp4", 1.0, 2.5)
    assert result.report.passed
    assert codec_tag(tmp_path / "cut.mp4") == "hvc1"


@pytest.mark.slow
def test_lossless_trim_on_a_keyframe_is_not_snapped(clip_keyframes: Path, tmp_path: Path) -> None:
    result = trim(clip_keyframes, tmp_path / "cut.mp4", 3.0, 4.0)
    assert result.start == pytest.approx(3.0)
    assert not result.snapped


@pytest.mark.slow
def test_precise_trim_is_frame_exact(clip_keyframes: Path, tmp_path: Path) -> None:
    final = tmp_path / "precise.mp4"
    result = trim(clip_keyframes, final, 2.5, 4.0, precise=FAST)
    assert result.start == 2.5
    info = probe(final)
    assert info.video.codec_name == "hevc"
    assert info.duration == pytest.approx(1.5, abs=0.1)
    assert info.tags[OUTPUT_TAG].startswith("trim --precise ")


def test_trim_refuses_an_existing_output(clip_keyframes: Path, tmp_path: Path) -> None:
    final = tmp_path / "taken.mp4"
    final.write_bytes(b"precious")
    with pytest.raises(JobError, match="already exists"):
        trim(clip_keyframes, final, 1.0, 2.0)
    assert final.read_bytes() == b"precious"


def test_a_leftover_that_is_in_use_is_named_and_nothing_is_written(
    clip_keyframes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    final = tmp_path / "cut.mp4"
    leftover = partial_path(final)
    leftover.write_bytes(b"half")
    monkeypatch.setattr(job, "discard_partial", lambda _path: False)  # as if it were locked
    with pytest.raises(JobError, match="could not be removed") as caught:
        trim(clip_keyframes, final, 1.0, 2.0)
    assert str(leftover) in str(caught.value)
    assert leftover.read_bytes() == b"half" and not final.exists()


def test_trim_refuses_to_write_over_its_source(clip_keyframes: Path, tmp_path: Path) -> None:
    source = tmp_path / "src.mp4"
    source.write_bytes(clip_keyframes.read_bytes())
    with pytest.raises(JobError):
        trim(source, source, 1.0, 2.0)
    assert source.read_bytes() == clip_keyframes.read_bytes()


def test_trim_rejects_a_range_past_the_end(clip_keyframes: Path, tmp_path: Path) -> None:
    with pytest.raises(JobError, match="past the end"):
        trim(clip_keyframes, tmp_path / "cut.mp4", 1.0, 60.0)
    assert not (tmp_path / "cut.mp4").exists()


def test_ctrl_c_removes_the_partial(
    clip_keyframes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    final = tmp_path / "cut.mp4"

    def interrupted(cmd: list[str], on_progress: object = None, **_: object) -> None:
        Path(cmd[-1]).write_bytes(b"half")
        raise KeyboardInterrupt

    monkeypatch.setattr(trim_module, "run_ffmpeg", interrupted)
    with pytest.raises(KeyboardInterrupt):
        trim(clip_keyframes, final, 1.0, 2.0)
    assert not partial_path(final).exists()
    assert not final.exists()


def test_failed_verification_keeps_nothing(
    clip_keyframes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    final = tmp_path / "cut.mp4"

    def garbage(cmd: list[str], on_progress: object = None, **_: object) -> None:
        Path(cmd[-1]).write_bytes(b"not a video")

    monkeypatch.setattr(trim_module, "run_ffmpeg", garbage)
    with pytest.raises(JobError, match="verification failed"):
        trim(clip_keyframes, final, 1.0, 2.0)
    assert not partial_path(final).exists()
    assert not final.exists()


@pytest.mark.slow
def test_a_cut_that_decodes_with_errors_is_not_kept(
    clip_keyframes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the decode check of `verify_new_file` (shared with export and compile) objects."""
    real = job.decode_video

    def complaining(path: Path, **kwargs: Any) -> DecodeResult:
        return dataclasses.replace(real(path, **kwargs), messages=("a decode error",))

    monkeypatch.setattr(job, "decode_video", complaining)
    final = tmp_path / "cut.mp4"
    with pytest.raises(JobError, match="decode: 1 message"):
        trim(clip_keyframes, final, 1.0, 2.0)
    assert list(tmp_path.iterdir()) == []
