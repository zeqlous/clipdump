"""Tests for clipdump.core.encoder: pure logic first, then real ffmpeg encodes (CPU path)."""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from clipdump.core import encoder
from clipdump.core.encoder import (
    EncodeError,
    EncodeOptions,
    EncodeResult,
    Progress,
    ProgressParser,
    build_command,
    cfr_rate,
    commit_output,
    encode,
    partial_path,
    run_ffmpeg,
)
from clipdump.core.hwdetect import HARDWARE_PRIORITY, detect_encoders
from clipdump.core.outputs import OutputExistsError
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.probe import MediaInfo, VideoStream, probe
from conftest import VFR_CFR_FRAMES

CPU = EncodeOptions(get_preset("balanced"), Encoder.CPU)


def arg_after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def parse_all(text: str) -> list[Progress]:
    parser = ProgressParser()
    return [p for line in text.splitlines() if (p := parser.feed(line)) is not None]


CONTINUE_BLOCK = """\
frame=45
fps=88.2
stream_0_0_q=-0.0
bitrate=N/A
total_size=1048576
out_time_us=1500000
out_time_ms=1500000
out_time=00:00:01.500000
dup_frames=0
drop_frames=0
speed=3.0x
progress=continue
"""

END_BLOCK = """\
frame=120
fps=60.0
total_size=2000000
out_time_us=4000000
speed=2.5x
progress=end
"""


# --- Progress parsing (pure) -------------------------------------------------------------


def test_parser_reads_a_progress_block() -> None:
    (p,) = parse_all(CONTINUE_BLOCK)
    assert (p.frame, p.out_time, p.fps, p.speed, p.total_size) == (45, 1.5, 88.2, 3.0, 1_048_576)
    assert p.done is False
    assert p.fraction(10.0) == pytest.approx(0.15)
    assert p.eta(10.0) == pytest.approx(8.5 / 3.0)


def test_parser_marks_the_final_block_done() -> None:
    first, last = parse_all(CONTINUE_BLOCK + END_BLOCK)
    assert not first.done
    assert last.done
    assert last.frame == 120
    assert last.fraction(4.0) == 1.0
    assert last.eta(4.0) == 0.0


def test_parser_handles_na_values() -> None:
    (p,) = parse_all(
        "out_time_us=N/A\nout_time=N/A\nspeed=N/A\ntotal_size=N/A\nprogress=continue\n"
    )
    assert p.out_time == 0.0
    assert p.speed is None
    assert p.total_size is None
    assert p.eta(10.0) is None


def test_parser_falls_back_to_clock_time() -> None:
    (p,) = parse_all("out_time=00:01:02.500000\nprogress=continue\n")
    assert p.out_time == pytest.approx(62.5)


def test_parser_ignores_noise() -> None:
    noise = "garbage\n\n=\nno equals sign here\n"
    (p,) = parse_all(noise + CONTINUE_BLOCK)
    assert p.frame == 45


def test_fraction_and_eta_are_clamped() -> None:
    p = Progress(frame=0, out_time=12.0, fps=None, speed=2.0, total_size=None, done=False)
    assert p.fraction(10.0) == 1.0
    assert p.eta(10.0) == 0.0
    assert p.fraction(0.0) == 0.0


# --- Command building (pure) -------------------------------------------------------------


def test_partial_path_keeps_the_full_name() -> None:
    assert partial_path(Path("out/Game/clip a.mp4")) == Path("out/Game/clip a.mp4.partial")


def test_command_for_mp4() -> None:
    src, final = Path("in dir/clip a.mp4"), Path("out dir/clip a.mp4")
    cmd = build_command(src, final, CPU)
    maps = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"]

    assert cmd[0] == "ffmpeg"
    assert "-nostdin" in cmd
    assert cmd.count(str(src)) == 1 and arg_after(cmd, "-i") == str(src)
    assert cmd[-1] == str(partial_path(final))  # never writes straight to the final name
    assert maps == ["0:v:0", "0:a?"]
    assert arg_after(cmd, "-c:a") == "copy"
    assert arg_after(cmd, "-map_metadata") == "0"
    assert arg_after(cmd, "-f") == "mp4"
    assert arg_after(cmd, "-movflags") == "+faststart+use_metadata_tags"
    assert arg_after(cmd, "-progress") == "pipe:1"
    assert arg_after(cmd, "-tag:v") == "hvc1"
    assert arg_after(cmd, "-c:v") == "libx265"


def test_command_audio_first_maps_only_one_track() -> None:
    options = dataclasses.replace(CPU, audio="first")
    cmd = build_command(Path("a.mp4"), Path("b.mp4"), options)
    maps = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"]
    assert maps == ["0:v:0", "0:a:0?"]


def test_command_for_matroska_has_no_mp4_flags() -> None:
    cmd = build_command(Path("a.avi"), Path("b.mkv"), CPU)
    assert arg_after(cmd, "-f") == "matroska"
    assert "-movflags" not in cmd
    assert "-tag:v" not in cmd


def test_command_uses_the_requested_encoder() -> None:
    options = EncodeOptions(get_preset("archive"), Encoder.QSV)
    cmd = build_command(Path("a.mp4"), Path("b.mp4"), options)
    assert arg_after(cmd, "-c:v") == "hevc_qsv"
    assert arg_after(cmd, "-global_quality") == "28"


def test_command_with_cfr_converts_the_frame_rate() -> None:
    cmd = build_command(Path("a.mp4"), Path("b.mp4"), CPU, cfr=Fraction(30000, 1001))
    assert arg_after(cmd, "-fps_mode") == "cfr"
    assert arg_after(cmd, "-r") == "30000/1001"
    assert cmd.index("-fps_mode") > cmd.index("-i")  # an output option, not an input one


def test_command_without_cfr_keeps_source_timing() -> None:
    cmd = build_command(Path("a.mp4"), Path("b.mp4"), CPU)
    assert "-fps_mode" not in cmd
    assert "-r" not in cmd


# --- When to convert to a constant frame rate (pure) --------------------------------------


def media(r: str | None, avg: str | None) -> MediaInfo:
    rate = Fraction(r) if r else None
    video = VideoStream(
        0, "h264", 1920, 1080, None, None, "yuv420p", None,
        r_frame_rate=rate, avg_frame_rate=Fraction(avg) if avg else None,
    )  # fmt: skip
    return MediaInfo(Path("x.mp4"), "mp4", 45.0, 1, 1, (video,), (), {})


# avg/r pairs from the real ReLive clips (time base 1/15360, 45.008 s each)
RELIVE_VFR = media("120/1", "15968256/138265")  # 115.5 fps: gaps of up to 5 frames
RELIVE_CFR = media("120/1", "16591872/138265")  # 120.0006 fps: no gaps


def test_qsv_converts_a_vfr_source_to_its_nominal_rate() -> None:
    assert cfr_rate(RELIVE_VFR, Encoder.QSV) == Fraction(120)


@pytest.mark.parametrize("encoder", [Encoder.CPU, Encoder.AMF, Encoder.NVENC])
def test_other_encoders_keep_vfr_timing(encoder: Encoder) -> None:
    assert cfr_rate(RELIVE_VFR, encoder) is None


@pytest.mark.parametrize(
    ("r", "avg"),
    [
        ("120/1", "16591872/138265"),  # constant rate (container rounding only)
        ("60/1", "59.95"),  # within 0.1%: treated as constant
        ("90000/1", "60/1"),  # nominal rate is a time base, not a frame rate
        ("60/1", "20/1"),  # averages under half the nominal rate: not "60 fps with drops"
        (None, "60/1"),
        ("60/1", None),
    ],
)
def test_qsv_leaves_constant_or_implausible_sources_alone(r: str | None, avg: str | None) -> None:
    assert cfr_rate(media(r, avg), Encoder.QSV) is None


def test_unsupported_output_container_raises() -> None:
    with pytest.raises(EncodeError, match="unsupported output container"):
        build_command(Path("a.mp4"), Path("b.avi"), CPU)


# --- Real encodes (CPU path always runs) --------------------------------------------------


@pytest.fixture(scope="module")
def two_audio_encode(
    tmp_path_factory: pytest.TempPathFactory, clip_two_audio: Path
) -> tuple[Path, EncodeResult, list[Progress]]:
    """Encode the two-track clip once; several tests inspect the result."""
    final = tmp_path_factory.mktemp("encoded") / "Game One" / "two audio.mp4"
    updates: list[Progress] = []
    result = encode(clip_two_audio, final, CPU, on_progress=updates.append)
    return final, result, updates


@pytest.mark.slow
def test_encode_leaves_a_partial_and_no_final(
    two_audio_encode: tuple[Path, EncodeResult, list[Progress]],
) -> None:
    final, result, _ = two_audio_encode
    assert result.partial == partial_path(final)
    assert result.partial.is_file()
    assert result.size_bytes == result.partial.stat().st_size > 0
    assert not final.exists()


def test_output_is_hevc_with_every_frame(
    two_audio_encode: tuple[Path, EncodeResult, list[Progress]],
) -> None:
    info = probe(two_audio_encode[1].partial)
    assert info.video.codec_name == "hevc"
    assert info.video.nb_frames == 120
    assert info.duration == pytest.approx(4.0, abs=0.25)


def test_audio_tracks_and_metadata_are_preserved(
    two_audio_encode: tuple[Path, EncodeResult, list[Progress]],
) -> None:
    info = probe(two_audio_encode[1].partial)
    assert [a.language for a in info.audio_streams] == ["eng", "jpn"]
    assert {a.codec_name for a in info.audio_streams} == {"aac"}  # copied, not re-encoded
    assert info.tags.get("title") == "clipdump fixture"


def test_progress_reaches_the_end(
    two_audio_encode: tuple[Path, EncodeResult, list[Progress]],
) -> None:
    updates = two_audio_encode[2]
    assert updates
    last = updates[-1]
    assert last.done
    assert last.frame == 120
    assert last.out_time == pytest.approx(4.0, abs=0.3)
    assert last.fraction(4.0) == 1.0


@pytest.mark.slow
def test_audio_first_keeps_one_track(clip_two_audio: Path, tmp_path: Path) -> None:
    options = dataclasses.replace(CPU, audio="first")
    result = encode(clip_two_audio, tmp_path / "a.mp4", options)
    info = probe(result.partial)
    assert [a.language for a in info.audio_streams] == ["eng"]


@pytest.mark.slow
def test_mkv_output(clip_single_audio: Path, tmp_path: Path) -> None:
    result = encode(clip_single_audio, tmp_path / "a.mkv", CPU)
    info = probe(result.partial)
    assert "matroska" in info.format_name
    assert info.video.codec_name == "hevc"


@pytest.mark.slow
def test_commit_sets_mtime_and_renames(
    clip_single_audio: Path, tmp_path: Path, fixture_mtime: float
) -> None:
    final = tmp_path / "G" / "a.mp4"
    result = encode(clip_single_audio, final, CPU)
    commit_output(result.partial, final, clip_single_audio)

    assert final.is_file()
    assert not result.partial.exists()
    assert final.stat().st_mtime == pytest.approx(fixture_mtime, abs=1.0)
    assert clip_single_audio.stat().st_mtime == pytest.approx(fixture_mtime, abs=1.0)


def test_commit_never_overwrites(clip_single_audio: Path, tmp_path: Path) -> None:
    final = tmp_path / "a.mp4"
    partial_path(final).write_bytes(b"verified output")
    final.write_bytes(b"theirs")
    with pytest.raises(OutputExistsError):
        commit_output(partial_path(final), final, clip_single_audio)
    assert final.read_bytes() == b"theirs"
    assert partial_path(final).read_bytes() == b"verified output"


def test_commit_does_not_rely_on_looking_first(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that appears between an "exists?" check and the rename: the check saw nothing, so
    the rename itself must refuse."""
    final = tmp_path / "a.mp4"
    partial_path(final).write_bytes(b"verified output")
    final.write_bytes(b"theirs")
    monkeypatch.setattr(Path, "exists", lambda _self, **_kwargs: False)
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    with pytest.raises(OutputExistsError):
        commit_output(partial_path(final), final, clip_single_audio)
    assert final.read_bytes() == b"theirs"


def test_commit_never_uses_the_overwriting_rename(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`os.replace` overwrites, so it may not be used here at all, however carefully something
    looked first (`exists`, `is_file`, `stat`...)."""

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("commit_output used an overwriting rename")

    monkeypatch.setattr(os, "replace", forbidden)
    monkeypatch.setattr(Path, "replace", forbidden)
    final = tmp_path / "a.mp4"
    partial_path(final).write_bytes(b"verified output")
    commit_output(partial_path(final), final, clip_single_audio)
    assert final.read_bytes() == b"verified output"


@pytest.mark.slow
def test_unicode_and_space_paths(library: Path, tmp_path: Path) -> None:
    source = library / "Ünïcode Game" / "клип 剪辑.mp4"
    final = tmp_path / "Out Dir" / "Ünïcode Game" / "клип 剪辑.mp4"
    result = encode(source, final, CPU)
    info = probe(result.partial)
    assert info.video.codec_name == "hevc"
    assert info.video.nb_frames == 90


@pytest.mark.slow
def test_failed_encode_leaves_no_partial(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ffmpeg must fail *after* creating its output, or there is nothing to clean up and this
    test passes whatever `encode` does. MP4 cannot hold WMA audio, which ffmpeg only finds out
    once the output file is open."""
    source = tmp_path / "wma.mkv"
    cmd = ["ffmpeg", "-v", "error", "-i", str(clip_single_audio), "-c:v", "copy"]
    subprocess.run([*cmd, "-c:a", "wmav2", str(source)], check=True)
    before = source.read_bytes()
    final = tmp_path / "out" / "clip.mp4"
    left_by_ffmpeg: list[bool] = []

    def watched(*args: Any, **kwargs: Any) -> None:
        try:
            run_ffmpeg(*args, **kwargs)
        finally:
            left_by_ffmpeg.append(partial_path(final).exists())

    monkeypatch.setattr(encoder, "run_ffmpeg", watched)
    with pytest.raises(EncodeError, match="ffmpeg exited"):
        encode(source, final, CPU)
    assert left_by_ffmpeg == [True]
    assert list(final.parent.iterdir()) == []
    assert source.read_bytes() == before


@pytest.mark.slow
def test_unreadable_source_fails_and_leaves_nothing(tmp_path: Path) -> None:
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"this is not a video file" * 100)
    final = tmp_path / "out" / "bad.mp4"
    with pytest.raises(EncodeError, match="ffmpeg exited"):
        encode(bad, final, CPU)
    assert list(final.parent.iterdir()) == []
    assert bad.read_bytes() == b"this is not a video file" * 100


@pytest.mark.slow
def test_keyboard_interrupt_cleans_up(clip_single_audio: Path, tmp_path: Path) -> None:
    final = tmp_path / "out" / "a.mp4"

    def interrupt(_: Progress) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        encode(clip_single_audio, final, CPU, on_progress=interrupt)
    assert not final.exists()
    assert not partial_path(final).exists()


def test_refuses_to_overwrite_the_source(clip_single_audio: Path, tmp_path: Path) -> None:
    copy = tmp_path / "copy.mp4"
    copy.write_bytes(clip_single_audio.read_bytes())
    before = copy.stat().st_size
    with pytest.raises(EncodeError, match="source"):
        encode(copy, copy, CPU)
    assert copy.stat().st_size == before
    assert probe(copy).video.codec_name == "h264"


@pytest.mark.slow
def test_stale_partial_is_replaced(clip_single_audio: Path, tmp_path: Path) -> None:
    final = tmp_path / "a.mp4"
    partial_path(final).write_bytes(b"junk from a crashed run")
    result = encode(clip_single_audio, final, CPU)
    assert probe(result.partial).video.codec_name == "hevc"


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to delete an open file")
def test_a_partial_that_is_still_being_written_is_left_alone(
    clip_single_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ffmpeg that outlived a killed clipdump may still be writing: never start a second one
    on the same file."""
    started: list[object] = []
    monkeypatch.setattr(encoder, "run_ffmpeg", lambda *args, **kwargs: started.append(args))
    final = tmp_path / "a.mp4"
    with partial_path(final).open("wb") as other:
        other.write(b"still being written")
        other.flush()
        with pytest.raises(EncodeError, match="still has it open"):
            encode(clip_single_audio, final, CPU)
    assert started == []
    assert partial_path(final).read_bytes() == b"still being written"


@pytest.mark.slow
def test_cfr_encode_fills_gaps_at_both_edges(clip_vfr_gaps: Path, tmp_path: Path) -> None:
    """ffmpeg's constant-rate conversion is encoder-independent, so the CPU path proves the
    frame count that verification will expect, including gaps at the very start and end."""
    source = probe(clip_vfr_gaps)
    assert source.video.r_frame_rate is not None
    result = encode(clip_vfr_gaps, tmp_path / "cfr.mp4", CPU, cfr=source.video.r_frame_rate)
    out = probe(result.partial)
    assert out.video.nb_frames == VFR_CFR_FRAMES
    assert out.video.avg_frame_rate == Fraction(60)


def test_missing_source_raises(tmp_path: Path) -> None:
    with pytest.raises(EncodeError, match="not found"):
        encode(tmp_path / "nope.mp4", tmp_path / "out.mp4", CPU)


@pytest.mark.slow
@pytest.mark.hardware
def test_hardware_encode(clip_single_audio: Path, tmp_path: Path) -> None:
    working = detect_encoders().working
    hardware = [e for e in HARDWARE_PRIORITY if e in working]
    if not hardware:
        pytest.skip("no working hardware encoder on this machine")
    options = EncodeOptions(get_preset("balanced"), hardware[0])
    result = encode(clip_single_audio, tmp_path / "hw.mp4", options)
    info = probe(result.partial)
    assert info.video.codec_name == "hevc"
    assert info.video.nb_frames == 90
