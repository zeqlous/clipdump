"""Tests for clipdump.core.compile: matching and commands (pure), then real joins."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path

import pytest

from clipdump.core import compile as compile_module
from clipdump.core.compile import (
    build_copy_command,
    build_reencode_command,
    compile_clips,
    concat_list,
    copy_tags,
    mismatches,
    odd_clips,
    plan_compile,
)
from clipdump.core.encoder import EncodeOptions, partial_path
from clipdump.core.job import JobError
from clipdump.core.outputs import OUTPUT_TAG
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.probe import AudioStream, MediaInfo, VideoStream, probe
from clipdump.core.verify import Check, VerifyReport, decode_video

FAST = EncodeOptions(get_preset("archive"), Encoder.CPU)


def arg_after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def info(name: str = "a.mp4", **video: object) -> MediaInfo:
    stream = VideoStream(0, "h264", 1920, 1080, 60.0, None, "yuv420p", None)
    stream = dataclasses.replace(stream, **video)  # type: ignore[arg-type]
    return MediaInfo(
        path=Path(name),
        format_name="mov,mp4",
        duration=10.0,
        size_bytes=1,
        bit_rate=1,
        video_streams=(stream,),
        audio_streams=(AudioStream(1, "aac", 2, 48000, None, None, None),),
        tags={},
    )


# --- Pure -------------------------------------------------------------------------------------


def test_identical_clips_can_be_copied() -> None:
    assert mismatches([info("a.mp4"), info("b.mp4")]) == ()


def test_each_difference_is_named() -> None:
    other = info("b.mp4", width=1280, height=720, codec_name="hevc", pix_fmt="yuv420p10le")
    found = mismatches([info(), other])
    assert any("1280x720 vs 1920x1080" in m for m in found)
    assert any("codec hevc vs h264" in m for m in found)
    assert any("pixel format" in m for m in found)


def test_audio_difference_prevents_copy() -> None:
    other = dataclasses.replace(info("b.mp4"), audio_streams=())
    assert mismatches([info(), other]) == ("clip 2 (b.mp4): audio tracks differ",)


def test_concat_list_quotes_paths(tmp_path: Path) -> None:
    text = concat_list([tmp_path / "it's here.mp4", tmp_path / "b.mp4"])
    lines = text.splitlines()
    assert lines[0].startswith("file '") and lines[0].endswith("it'\\''s here.mp4'")
    assert "\\" not in lines[1]  # forward slashes only


def test_copy_command_is_lossless_and_tagged() -> None:
    cmd = build_copy_command(Path("list.txt"), Path("out.mp4.partial"))
    assert arg_after(cmd, "-f") == "concat"
    assert arg_after(cmd, "-c") == "copy"
    assert arg_after(cmd, "-metadata").startswith(f"{OUTPUT_TAG}=compile ")
    assert "mp4" in cmd  # container from the real extension, not ".partial"


def test_a_lossless_join_of_hevc_is_tagged_hvc1() -> None:
    hevc = info("a.mkv", codec_name="hevc")
    assert copy_tags([hevc, hevc], Path("o.mp4.partial")) == [["-tag:v", "hvc1"]]
    assert copy_tags([hevc, hevc], Path("o.mkv.partial")) == [[]]
    assert copy_tags([info(), info()], Path("o.mp4.partial")) == [[]]
    cmd = build_copy_command(Path("l.txt"), Path("o.mp4.partial"), tag=["-tag:v", "hvc1"])
    assert arg_after(cmd, "-tag:v") == "hvc1"
    ts = dataclasses.replace(hevc, format_name="mpegts")  # a second try, without the tag
    assert copy_tags([ts, ts], Path("o.mp4.partial")) == [["-tag:v", "hvc1"], []]


def test_reencode_command_normalises_to_the_first_clip() -> None:
    small = dataclasses.replace(info("b.mp4", width=1280, height=720), audio_streams=())
    cmd = build_reencode_command([info(), small], Path("out.mkv.partial"), FAST)
    graph = arg_after(cmd, "-filter_complex")
    assert "[1:v:0]scale=1920:1080:force_original_aspect_ratio=decrease" in graph
    assert "pad=1920:1080" in graph
    assert "anullsrc" in graph  # clip 2 has no audio: silence in its place
    assert "concat=n=2:v=1:a=1[v][a0]" in graph
    assert arg_after(cmd, "-c:v") == "libx265"
    assert arg_after(cmd, "-c:a") == "aac"


# --- Real joins -------------------------------------------------------------------------------


@pytest.mark.slow
@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
def test_matching_clips_are_joined_losslessly(
    clip_single_audio: Path, tmp_path: Path, suffix: str
) -> None:
    final = tmp_path / f"joined{suffix}"
    plan = plan_compile([clip_single_audio, clip_single_audio])
    assert plan.can_copy
    result = compile_clips(plan, final, FAST)

    assert result.copied and not result.fell_back
    out = probe(final)
    assert out.duration == pytest.approx(6.0, abs=1.0)
    assert out.video.codec_name == "h264"
    assert out.tags[OUTPUT_TAG].startswith("compile ")
    assert not list(tmp_path.glob(".clipdump-compile-*"))  # scratch folder removed


@pytest.mark.slow
@pytest.mark.parametrize(
    ("suffix", "same", "tag"),
    [(".mkv", True, "hvc1"), (".ts", True, "hvc1"), (".ts", False, "hev1")],
)
def test_joined_hevc_is_hvc1_and_stays_lossless(
    clip_dir: Path,
    tmp_path: Path,
    make_clip: Callable[..., Path],
    codec_tag: Callable[..., str],
    suffix: str,
    same: bool,
    tag: str,
) -> None:
    def clip(name: str, more: str = "") -> Path:
        params = f"log-level=error:keyint=30:repeat-headers=1{more}"
        args = ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params", params]
        path = tmp_path / f"{name}{suffix}"
        return make_clip(path, duration=2.0, size="320x240", audio_tracks=0, video_args=args)

    # Other encoder settings, which the probe cannot see: with hvc1 the second clip would break.
    second = clip("b", "" if same else ":ctu=16:ref=1:bframes=0:no-sao=1:amp=1:rect=1")
    final = tmp_path / "joined.mp4"
    result = compile_clips(plan_compile([clip("a"), second]), final, FAST)
    assert result.copied and not result.fell_back
    assert codec_tag(final) == tag
    assert decode_video(final).frames == 120


@pytest.mark.slow
def test_mismatched_clips_are_reencoded_to_the_first(
    clip_single_audio: Path,
    clip_two_audio: Path,
    clip_dir: Path,
    tmp_path: Path,
    make_clip: Callable[..., Path],
) -> None:
    small = make_clip(clip_dir / "small.mkv", duration=2.0, size="320x240", audio_tracks=0)
    plan = plan_compile([clip_two_audio, small, clip_single_audio])
    assert not plan.can_copy
    final = tmp_path / "joined.mp4"
    result = compile_clips(plan, final, FAST)

    assert not result.copied
    out = probe(final)
    assert (out.video.width, out.video.height) == (640, 360)
    assert out.video.codec_name == "hevc"
    assert len(out.audio_streams) == 2  # the first clip's track count
    assert out.duration == pytest.approx(9.0, abs=1.5)


@pytest.mark.slow
def test_failed_copy_falls_back_to_reencoding(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = compile_module.verify_new_file
    calls: list[int] = []

    def fail_first(*args: object, **kwargs: object) -> VerifyReport:
        calls.append(1)
        if len(calls) == 1:
            return VerifyReport((Check("decode", False, "simulated"),))
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(compile_module, "verify_new_file", fail_first)
    plan = plan_compile([clip_single_audio, clip_single_audio])
    result = compile_clips(plan, tmp_path / "joined.mp4", FAST)
    assert not result.copied
    assert result.fell_back
    assert "simulated" in result.copy_failure
    assert probe(tmp_path / "joined.mp4").video.codec_name == "hevc"


@pytest.mark.slow
def test_compile_with_a_size_cap(clip_single_audio: Path, tmp_path: Path) -> None:
    final = tmp_path / "share.mp4"
    plan = plan_compile([clip_single_audio, clip_single_audio])
    result = compile_clips(plan, final, FAST, max_size=250_000)
    assert result.export is not None
    assert final.stat().st_size <= 250_000
    out = probe(final)
    assert out.tags[OUTPUT_TAG].startswith("compile ")
    assert out.duration == pytest.approx(6.0, abs=1.0)
    assert not list(tmp_path.glob(".clipdump-compile-*"))


def test_compile_needs_two_clips(clip_single_audio: Path) -> None:
    with pytest.raises(JobError, match="at least two"):
        plan_compile([clip_single_audio])


def test_compile_refuses_an_existing_output(clip_single_audio: Path, tmp_path: Path) -> None:
    final = tmp_path / "taken.mp4"
    final.write_bytes(b"precious")
    with pytest.raises(JobError, match="already exists"):
        compile_clips(plan_compile([clip_single_audio, clip_single_audio]), final, FAST)
    assert final.read_bytes() == b"precious"


def test_ctrl_c_removes_partial_and_scratch(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(cmd: list[str], on_progress: object = None, **_: object) -> None:
        Path(cmd[-1]).write_bytes(b"half")
        raise KeyboardInterrupt

    monkeypatch.setattr(compile_module, "run_ffmpeg", interrupted)
    final = tmp_path / "joined.mp4"
    with pytest.raises(KeyboardInterrupt):
        compile_clips(plan_compile([clip_single_audio, clip_single_audio]), final, FAST)
    assert not final.exists()
    assert not partial_path(final).exists()
    assert not list(tmp_path.glob(".clipdump-compile-*"))


def test_odd_clips_says_what_is_different_in_plain_words() -> None:
    same, big = info("a.mp4"), info("b.mp4", width=2560, height=1440, codec_name="hevc")
    silent = dataclasses.replace(info("c.mp4"), audio_streams=())
    assert odd_clips([same, same]) == ()
    assert [(o.number, o.differences) for o in odd_clips([same, big, same, silent])] == [
        (2, ("picture size", "codec")),
        (4, ("sound",)),
    ]
    for clips in ([same, same], [same, big], [same, silent]):
        assert bool(odd_clips(clips)) == bool(mismatches(clips))
