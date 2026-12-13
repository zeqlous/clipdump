"""Tests for clipdump.core.export: the size plan (pure), commands (pure), then real exports."""

from __future__ import annotations

import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from clipdump.core import export as export_module
from clipdump.core.encoder import partial_path
from clipdump.core.export import (
    Codec,
    ExportPlan,
    Quality,
    build_export_commands,
    export,
    next_bitrate,
    plan_export,
    quality_hint,
    scaled_size,
)
from clipdump.core.job import JobError, JobFailed
from clipdump.core.outputs import OUTPUT_TAG
from clipdump.core.presets import Encoder
from clipdump.core.probe import AudioStream, MediaInfo, VideoStream, probe
from clipdump.core.verify import VerifyReport

MB = 1_000_000


def arg_after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def make_info(
    width: int = 1920,
    height: int = 1080,
    fps: int = 60,
    tracks: int = 1,
    duration: float = 60.0,
    bit_rate: int = 30_000_000,
) -> MediaInfo:
    rate = Fraction(fps)
    return MediaInfo(
        path=Path("src.mp4"),
        format_name="mov,mp4",
        duration=duration,
        size_bytes=200 * MB,
        bit_rate=bit_rate,
        video_streams=(
            VideoStream(0, "h264", width, height, float(fps), None, "yuv420p", None, rate, rate),
        ),
        audio_streams=tuple(
            AudioStream(i + 1, "aac", 2, 48000, 160_000, None, None) for i in range(tracks)
        ),
        tags={},
    )


def plan(**overrides: object) -> ExportPlan:
    base: dict[str, object] = {
        "start": 0.0,
        "duration": 10.0,
        "width": 1920,
        "height": 1080,
        "fps": Fraction(60),
        "audio_bitrate": 128_000,
        "video_bitrate": 5_000_000,
        "changes": (),
    }
    base.update(overrides)
    return ExportPlan(**base)  # type: ignore[arg-type]


# --- Quality hint -----------------------------------------------------------------------------


def hint_for(seconds: float, info: MediaInfo | None = None, codec: Codec = Codec.H264):
    info = info or make_info(duration=600.0)
    made = plan_export(info, 10 * MB, 0.0, seconds, codec)
    return quality_hint(info, made, 10 * MB, codec)


def test_a_longer_part_never_gets_a_better_quality_hint() -> None:
    order = [Quality.GOOD, Quality.FAIR, Quality.POOR]
    for fps in (30, 60, 120):
        info = make_info(fps=fps, duration=600.0)
        grades = [order.index(hint_for(s, info).quality) for s in range(5, 90)]
        assert grades == sorted(grades)
        assert {Quality.GOOD, Quality.POOR} <= {order[g] for g in grades}


@pytest.mark.parametrize("codec", [Codec.H264, Codec.HEVC])
@pytest.mark.parametrize("tracks", [0, 1])
def test_the_longest_good_length_is_where_good_ends(codec: Codec, tracks: int) -> None:
    info = make_info(tracks=tracks, duration=600.0)
    longest = hint_for(5.0, info, codec).longest_good
    assert hint_for(longest - 0.1, info, codec).quality is Quality.GOOD
    assert hint_for(longest + 0.1, info, codec).quality is not Quality.GOOD


def test_hevc_stays_good_for_longer() -> None:
    assert hint_for(5.0, codec=Codec.HEVC).longest_good > hint_for(5.0).longest_good


def test_at_the_sources_own_bitrate_the_quality_is_good() -> None:
    low = make_info(bit_rate=1_500_000, duration=600.0)
    hint = hint_for(5.0, low)
    assert hint.quality is Quality.GOOD
    assert hint_for(hint.longest_good - 0.1, low).quality is Quality.GOOD


# --- Planning ---------------------------------------------------------------------------------


def test_short_clip_keeps_resolution_and_full_audio() -> None:
    p = plan_export(make_info(), 10 * MB, 0.0, 10.0, Codec.H264)
    assert (p.width, p.height, p.fps) == (1920, 1080, Fraction(60))
    assert p.audio_bitrate == 128_000
    # (cap x 0.95 x 8 - audio bits) / duration
    assert p.video_bitrate == int(10 * MB * 0.95 * 8 / 10 - 128_000)
    assert p.changes == ()


def test_tight_budget_downscales_to_720p_and_caps_fps() -> None:
    p = plan_export(make_info(fps=120), 10 * MB, 0.0, 30.0, Codec.H264)
    assert (p.width, p.height) == (1280, 720)
    assert p.fps == Fraction(60)
    assert "resolution 1920x1080 -> 1280x720" in p.changes
    assert "frame rate 120 -> 60 fps" in p.changes


def test_tighter_budget_goes_to_480p_with_less_audio() -> None:
    p = plan_export(make_info(), 10 * MB, 0.0, 120.0, Codec.H264)
    assert (p.width, p.height) == (854, 480)
    assert p.audio_bitrate == 64_000
    assert "audio 64 kbps" in p.changes


def test_audio_steps_down_through_96k() -> None:
    p = plan_export(make_info(), 10 * MB, 0.0, 60.0, Codec.H264)
    assert p.audio_bitrate == 96_000


def test_hevc_needs_fewer_bits_so_keeps_more_resolution() -> None:
    h264 = plan_export(make_info(), 10 * MB, 0.0, 40.0, Codec.H264)
    hevc = plan_export(make_info(), 10 * MB, 0.0, 40.0, Codec.HEVC)
    assert hevc.height > h264.height


def test_no_audio_gives_video_the_whole_budget() -> None:
    p = plan_export(make_info(tracks=0), 10 * MB, 0.0, 10.0, Codec.H264)
    assert p.audio_bitrate == 0
    assert p.video_bitrate == int(10 * MB * 0.95 * 8 / 10)


def test_impossible_cap_names_the_longest_duration_that_fits() -> None:
    with pytest.raises(JobError, match=r"longest that fits is about \d+:\d\d"):
        plan_export(make_info(), 10 * MB, 0.0, 600.0, Codec.H264)


def test_the_longest_duration_named_really_fits() -> None:
    with pytest.raises(JobError) as caught:
        plan_export(make_info(), 10 * MB, 0.0, 600.0, Codec.H264)
    text = str(caught.value).split("about ")[1].split(".")[0]  # "2:19" style
    minutes, seconds = (int(x) for x in text.split(":"))
    plan_export(make_info(), 10 * MB, 0.0, minutes * 60 + seconds - 1, Codec.H264)


def test_video_is_never_planned_above_the_source_bitrate() -> None:
    # The ROADMAP case: a 3 s, 2.6 Mbps clip at 10 MB used to get ~27.5 Mbps of video.
    info = make_info(bit_rate=2_600_000, duration=3.0)
    p = plan_export(info, 10 * MB, 0.0, 3.0, Codec.H264)
    assert p.video_bitrate == info.estimated_video_bitrate == 2_600_000 - 160_000
    assert (p.width, p.height) == (1920, 1080)
    assert any("the source's bitrate" in c for c in p.changes)


@pytest.mark.parametrize("duration", [3.0, 10.0, 40.0, 120.0])
@pytest.mark.parametrize("source", [1_000_000, 8_000_000, 30_000_000])
@pytest.mark.parametrize("codec", [Codec.H264, Codec.HEVC])
def test_no_plan_exceeds_the_source_bitrate(duration: float, source: int, codec: Codec) -> None:
    info = make_info(bit_rate=source, duration=duration)
    p = plan_export(info, 10 * MB, 0.0, duration, codec)
    assert p.video_bitrate <= info.estimated_video_bitrate


def test_a_source_without_a_known_bitrate_keeps_the_budget() -> None:
    p = plan_export(make_info(bit_rate=0), 10 * MB, 0.0, 10.0, Codec.H264)
    assert p.video_bitrate == int(10 * MB * 0.95 * 8 / 10 - 128_000)


def test_scaled_size_keeps_aspect_and_even_numbers() -> None:
    assert scaled_size(1920, 1080, 720) == (1280, 720)
    assert scaled_size(1920, 1080, 480) == (854, 480)
    assert scaled_size(1080, 1920, 720) == (720, 1280)  # portrait: the short side
    assert scaled_size(1280, 720, 720) == (1280, 720)  # never upscale


def test_next_bitrate_cuts_by_overshoot_plus_three_percent() -> None:
    assert next_bitrate(1_000_000, 11 * MB, 10 * MB) == pytest.approx(870_000, abs=1)


# --- Commands ---------------------------------------------------------------------------------


def test_cpu_h264_is_two_pass_and_tagged() -> None:
    first, second = build_export_commands(
        make_info(tracks=2), Path("out.mp4"), plan(), Codec.H264, Encoder.CPU, "mix", 4_000_000
    )
    assert arg_after(first, "-pass") == "1"
    assert "-an" in first
    assert first[-1] == "-"  # pass 1 writes nothing
    assert arg_after(second, "-pass") == "2"
    assert arg_after(second, "-c:v") == "libx264"
    assert arg_after(second, "-b:v") == "4000000"
    assert "amix=inputs=2" in arg_after(second, "-filter_complex")
    assert arg_after(second, "-c:a") == "aac"
    assert arg_after(second, "-b:a") == "128000"
    assert arg_after(second, "-ac") == "2"
    assert arg_after(second, "-metadata").startswith(f"{OUTPUT_TAG}=export ")
    assert second[-1] == str(partial_path(Path("out.mp4")).resolve())


def test_audio_first_maps_only_track_one() -> None:
    (_, second) = build_export_commands(
        make_info(tracks=2), Path("out.mp4"), plan(), Codec.H264, Encoder.CPU, "first", 1
    )
    maps = [second[i + 1] for i, a in enumerate(second) if a == "-map"]
    assert maps == ["[v]", "0:a:0"]
    assert "amix" not in arg_after(second, "-filter_complex")


def test_hardware_is_single_pass_capped_vbr() -> None:
    (cmd,) = build_export_commands(
        make_info(), Path("out.mp4"), plan(), Codec.HEVC, Encoder.QSV, "mix", 3_000_000
    )
    assert arg_after(cmd, "-c:v") == "hevc_qsv"
    assert arg_after(cmd, "-b:v") == "3000000"
    assert arg_after(cmd, "-maxrate") == "4500000"
    assert arg_after(cmd, "-tag:v") == "hvc1"
    assert "format=nv12" in arg_after(cmd, "-filter_complex")


def test_downscaled_plan_scales_and_sets_the_frame_rate() -> None:
    small = plan(width=1280, height=720, changes=("resolution 1920x1080 -> 1280x720",))
    (cmd,) = build_export_commands(
        make_info(), Path("out.mkv"), small, Codec.H264, Encoder.NVENC, "mix", 1
    )
    graph = arg_after(cmd, "-filter_complex")
    assert "scale=1280:720" in graph
    assert "fps=60/1" in graph
    assert arg_after(cmd, "-f") == "matroska"


def test_no_audio_source_writes_no_audio() -> None:
    (_, second) = build_export_commands(
        make_info(tracks=0), Path("out.mp4"), plan(), Codec.H264, Encoder.CPU, "mix", 1
    )
    assert "-an" in second
    assert "-c:a" not in second


# --- Real exports -----------------------------------------------------------------------------


@pytest.mark.slow
@pytest.mark.parametrize(("suffix", "codec"), [(".mp4", Codec.H264), (".mkv", Codec.HEVC)])
def test_export_fits_the_cap_and_is_tagged(
    clip_two_audio: Path, tmp_path: Path, suffix: str, codec: Codec
) -> None:
    before = clip_two_audio.stat()
    final = tmp_path / f"share{suffix}"
    cap = 200_000
    result = export(clip_two_audio, final, cap, codec=codec)

    assert result.size_bytes <= cap
    assert final.stat().st_size <= cap
    assert result.report.passed
    info = probe(final)
    assert info.video.codec_name == codec.value
    assert len(info.audio_streams) == 1  # mixed down to one track
    assert info.audio_streams[0].channels == 2
    assert info.duration == pytest.approx(4.0, abs=0.5)
    assert info.tags[OUTPUT_TAG].startswith("export ")
    assert len(result.ssim_scores) >= 1
    after = clip_two_audio.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


@pytest.mark.slow
def test_export_of_a_range(clip_keyframes: Path, tmp_path: Path) -> None:
    final = tmp_path / "range.mp4"
    result = export(clip_keyframes, final, 300_000, start=1.5, end=4.0, audio="first")
    assert result.plan.duration == pytest.approx(2.5)
    assert probe(final).duration == pytest.approx(2.5, abs=0.5)


def test_export_refuses_an_existing_output(clip_two_audio: Path, tmp_path: Path) -> None:
    final = tmp_path / "taken.mp4"
    final.write_bytes(b"precious")
    with pytest.raises(JobError, match="already exists"):
        export(clip_two_audio, final, 10 * MB)
    assert final.read_bytes() == b"precious"


def _fake_encoder(sizes: list[int]):  # type: ignore[no-untyped-def]
    """A run_ffmpeg stand-in that writes outputs of the given sizes, one per final pass,
    and records the bitrate each attempt asked for."""
    asked: list[int] = []

    def run(cmd: list[str], on_progress: object = None, **_: object) -> None:
        if cmd[-1] == "-":  # pass 1
            return
        asked.append(int(arg_after(cmd, "-b:v")))
        Path(cmd[-1]).write_bytes(b"\0" * sizes[len(asked) - 1])

    return run, asked


def test_overshoot_is_retried_with_a_lower_bitrate(
    clip_two_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cap = 200_000
    run, asked = _fake_encoder([220_000, 230_000, 240_000])
    monkeypatch.setattr(export_module, "run_ffmpeg", run)
    final = tmp_path / "share.mp4"
    with pytest.raises(JobFailed, match="over the 200,000-byte cap after 2 retries"):
        export(clip_two_audio, final, cap)
    assert len(asked) == 3  # first try + 2 retries
    assert asked[1] == next_bitrate(asked[0], 220_000, cap)
    assert asked[2] == next_bitrate(asked[1], 230_000, cap)
    assert not final.exists()
    assert not partial_path(final).exists()


def test_retry_that_fits_goes_on_to_verify(
    clip_two_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, asked = _fake_encoder([220_000, 150_000])
    monkeypatch.setattr(export_module, "run_ffmpeg", run)
    final = tmp_path / "share.mp4"
    with pytest.raises(JobFailed, match="verification failed"):  # the fake file is not video
        export(clip_two_audio, final, 200_000)
    assert len(asked) == 2
    assert not final.exists()
    assert not partial_path(final).exists()


@pytest.mark.slow
def test_the_size_is_checked_again_right_before_the_commit(
    clip_two_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry loop let a fitting file through; it must still fit when it is committed."""
    cap = 200_000
    real = export_module.verify_new_file

    def grows(output: Path, **kwargs: Any) -> VerifyReport:
        report = real(output, **kwargs)
        assert report.passed and output.stat().st_size <= cap
        with output.open("ab") as handle:
            handle.write(b"\0" * cap)
        return report

    monkeypatch.setattr(export_module, "verify_new_file", grows)
    final = tmp_path / "share.mp4"
    with pytest.raises(JobFailed, match="verification failed: size"):
        export(clip_two_audio, final, cap)
    assert not final.exists()
    assert not partial_path(final).exists()


def test_ctrl_c_removes_the_partial_and_the_pass_logs(
    clip_two_audio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []

    def interrupted(
        cmd: list[str], on_progress: object = None, *, cwd: Path, cancel: object = None
    ) -> None:
        seen.append(cwd)
        (cwd / "x264-0.log").write_text("log")
        if cmd[-1] != "-":
            Path(cmd[-1]).write_bytes(b"half")
            raise KeyboardInterrupt

    monkeypatch.setattr(export_module, "run_ffmpeg", interrupted)
    final = tmp_path / "share.mp4"
    with pytest.raises(KeyboardInterrupt):
        export(clip_two_audio, final, 10 * MB)
    assert not partial_path(final).exists()
    assert not final.exists()
    assert seen and not seen[0].exists()
    assert seen[0].parent == Path(tempfile.gettempdir())
