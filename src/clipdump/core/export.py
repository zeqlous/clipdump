"""Export one clip (or a range of it) as a new file that fits under a size cap.

For sharing: Discord's 10 MB limit, for example. The source is only read.

How the size is hit:
- Budget: cap x 0.95 (container overhead, rate-control slack) x 8 bits. Audio gets 128k,
  or 96k/64k when the whole budget per second is tight; video gets the rest, divided by
  the duration.
- If that video bitrate is too low for the source resolution, step down to 720p, then 480p
  (at most 60 fps once downscaled). If even 480p does not fit, refuse up front and say how
  long a clip would fit.
- CPU encodes are two-pass (accurate size); hardware encoders are single-pass capped VBR.
- An output over the cap is retried up to twice with the bitrate cut by the measured
  overshoot plus 3%. Then the export fails. Nothing over the cap is ever kept.

Pure layer: `plan_export`, `quality_hint`, `next_bitrate`, `build_export_commands`. Runner:
`export`.
"""

from __future__ import annotations

import functools
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from pathlib import Path
from typing import Literal

from clipdump.core.cancel import CancelToken
from clipdump.core.encoder import (
    EncodeError,
    container_args,
    discard_partial,
    partial_path,
    run_ffmpeg,
)
from clipdump.core.hwdetect import HardwareReport, detect_encoders_with
from clipdump.core.job import (
    JobError,
    JobFailed,
    JobHooks,
    check_range,
    prepare_output,
    seconds_arg,
    verify_new_file,
)
from clipdump.core.outputs import OutputExistsError, commit_new, tag_args
from clipdump.core.presets import Encoder
from clipdump.core.probe import MediaInfo, ProbeError, probe
from clipdump.core.units import format_bitrate, format_time
from clipdump.core.verify import Check, VerifyError, VerifyReport, measure_ssim, plan_segments

AudioMix = Literal["mix", "first"]

# Leave 5% of the cap for container overhead and rate-control error: at 3%, x264 two-pass
# overshot by 0.25% on real 120 fps footage and needed a retry.
SIZE_MARGIN = 0.95
MAX_RETRIES = 2
RETRY_EXTRA = 0.03  # each retry cuts the bitrate by the overshoot plus this much

# Audio bitrate by total budget per second: generous when there is room, smaller when the
# video needs every bit.
_AUDIO_STEPS: tuple[tuple[int, int], ...] = ((1_500_000, 128_000), (750_000, 96_000))
_AUDIO_FLOOR = 64_000

# Lowest acceptable video bits per pixel per frame. Below this, game footage turns to mush,
# so the export steps down a resolution instead. HEVC needs about 60% of H.264's bits.
_MIN_BPP = {"h264": 0.02, "hevc": 0.012}
_LADDER = (720, 480)  # resolutions (short side) to step down to, in order
_DOWNSCALED_MAX_FPS = Fraction(60)

# The quality hint: video bits per pixel of a reference picture (the source's, but at most
# 720p and 60 fps), as (at least this is good, at least this is fair), per codec. HEVC needs
# about 60% of H.264's bits. These are rules of thumb for game footage, not measurements.
_HINT_BPP = {"h264": (0.06, 0.03), "hevc": (0.036, 0.018)}
_HINT_PIXELS = 1280 * 720
_HINT_FPS = 60.0


class Codec(StrEnum):
    H264 = "h264"
    HEVC = "hevc"


_NAMES: dict[Codec, dict[Encoder, str]] = {
    Codec.H264: {
        Encoder.CPU: "libx264",
        Encoder.NVENC: "h264_nvenc",
        Encoder.AMF: "h264_amf",
        Encoder.QSV: "h264_qsv",
    },
    Codec.HEVC: {e: e.ffmpeg_name for e in Encoder},
}


def encoder_name(codec: Codec, encoder: Encoder) -> str:
    return _NAMES[codec][encoder]


@dataclass(frozen=True, slots=True)
class ExportPlan:
    start: float
    duration: float
    width: int
    height: int
    fps: Fraction
    audio_bitrate: int  # 0 when the source has no audio
    video_bitrate: int
    changes: tuple[str, ...]  # what was reduced, in words, for the user


@dataclass(frozen=True, slots=True)
class ExportResult:
    output: Path
    plan: ExportPlan
    video_bitrate: int  # the bitrate of the attempt that was kept
    size_bytes: int
    cap_bytes: int
    attempts: int
    report: VerifyReport
    ssim_scores: tuple[float, ...]  # measured, not judged; empty if measurement failed


# --- Pure: planning ---------------------------------------------------------------------------


def source_fps(info: MediaInfo) -> Fraction:
    """The source's frame rate: nominal if believable, else average, else 30."""
    nominal, average = info.video.r_frame_rate, info.video.avg_frame_rate
    for rate in (nominal, average):
        if rate is not None and 1 <= rate <= 240:
            return rate
    return Fraction(30)


def scaled_size(width: int, height: int, short_side: int) -> tuple[int, int]:
    """Scale so the shorter side is `short_side`, keeping the aspect ratio, even numbers."""
    if min(width, height) <= short_side:
        return width, height
    factor = short_side / min(width, height)

    def even(value: float) -> int:
        return max(2, round(value / 2) * 2)

    return even(width * factor), even(height * factor)


def min_video_bitrate(width: int, height: int, fps: Fraction, codec: Codec) -> int:
    return int(width * height * float(fps) * _MIN_BPP[codec.value])


def audio_bitrate_for(total_per_second: float) -> int:
    for threshold, rate in _AUDIO_STEPS:
        if total_per_second >= threshold:
            return rate
    return _AUDIO_FLOOR


def plan_export(
    info: MediaInfo, cap_bytes: int, start: float, end: float, codec: Codec
) -> ExportPlan:
    """Decide resolution, frame rate and bitrates for `start`..`end` under `cap_bytes`.

    The video bitrate is never planned above the source's: more bits than the source has
    cannot add quality, so a short clip comes out smaller than the cap instead of filling it.
    Raises JobError, naming the longest duration that would fit, if even 480p cannot.
    """
    duration = end - start
    budget = cap_bytes * SIZE_MARGIN * 8  # bits
    has_audio = bool(info.audio_streams)
    total = budget / duration
    audio = audio_bitrate_for(total) if has_audio else 0
    video = int(total - audio)

    src_w, src_h = info.video.width, info.video.height
    fps = source_fps(info)
    steps: list[tuple[int, int, Fraction]] = [(src_w, src_h, fps)]
    for short_side in _LADDER:
        if short_side < min(src_w, src_h):
            w, h = scaled_size(src_w, src_h, short_side)
            steps.append((w, h, min(fps, _DOWNSCALED_MAX_FPS)))

    for w, h, rate in steps:
        if video >= min_video_bitrate(w, h, rate, codec):
            changes: list[str] = []
            if (w, h) != (src_w, src_h):
                changes.append(f"resolution {src_w}x{src_h} -> {w}x{h}")
            if rate != fps:
                changes.append(f"frame rate {float(fps):g} -> {float(rate):g} fps")
            if has_audio and audio < 128_000:
                changes.append(f"audio {audio // 1000} kbps")
            source_video = info.estimated_video_bitrate
            if 0 < source_video < video:
                video = source_video
                changes.append(
                    f"video {format_bitrate(video)}, the source's bitrate (smaller than the cap)"
                )
            return ExportPlan(start, duration, w, h, rate, audio, video, tuple(changes))

    # Nothing fits. The smallest step with the smallest audio sets the longest duration.
    w, h, rate = steps[-1]
    smallest = min_video_bitrate(w, h, rate, codec) + (_AUDIO_FLOOR if has_audio else 0)
    longest = budget / smallest
    raise JobError(
        f"{format_time(duration)} does not fit in {cap_bytes / 1_000_000:g} MB even at "
        f"{w}x{h}: the longest that fits is about {format_time(longest)}. Choose a "
        "shorter part or a larger size."
    )


class Quality(StrEnum):
    GOOD = "good"
    FAIR = "fair"
    POOR = "poor"


@dataclass(frozen=True, slots=True)
class QualityHint:
    quality: Quality
    longest_good: float  # seconds: the longest part that is still "good" under this cap


def _hint_pixel_rate(info: MediaInfo) -> float:
    pixels = min(info.video.width * info.video.height, _HINT_PIXELS)
    return pixels * min(float(source_fps(info)), _HINT_FPS)


def quality_hint(info: MediaInfo, plan: ExportPlan, cap_bytes: int, codec: Codec) -> QualityHint:
    """How good `plan` is likely to look, and how long a part may be and still look good.

    Judged against one reference picture per source rather than the plan's own, so that a
    longer part never gets a better grade just because it was scaled down further. A plan at
    the source's own bitrate is good: nothing more could be had from it.
    """
    good, fair = _HINT_BPP[codec.value]
    rate = _hint_pixel_rate(info)
    source = info.estimated_video_bitrate
    needed = good * rate
    if source > 0:
        needed = min(needed, source)
    if plan.video_bitrate >= needed:
        quality = Quality.GOOD
    elif plan.video_bitrate >= fair * rate:
        quality = Quality.FAIR
    else:
        quality = Quality.POOR
    return QualityHint(quality, _longest_at(int(needed) + 1, info, cap_bytes))


def _longest_at(video_bitrate: int, info: MediaInfo, cap_bytes: int) -> float:
    """The longest duration whose plan under `cap_bytes` still gets `video_bitrate`."""
    budget = cap_bytes * SIZE_MARGIN * 8
    if not info.audio_streams:
        return budget / video_bitrate
    longest = 0.0
    # The audio bitrate depends on the budget per second, so try each step and keep what fits.
    for audio in (_AUDIO_FLOOR, *(rate for _threshold, rate in _AUDIO_STEPS)):
        duration = budget / (video_bitrate + audio)
        if audio_bitrate_for(budget / duration) <= audio:
            longest = max(longest, duration)
    return longest


def next_bitrate(current: int, size_bytes: int, cap_bytes: int) -> int:
    """The video bitrate for a retry after an output of `size_bytes` overshot `cap_bytes`:
    cut by the measured overshoot plus 3%."""
    overshoot = size_bytes / cap_bytes - 1
    return int(current * (1 - overshoot - RETRY_EXTRA))


# --- Pure: commands ---------------------------------------------------------------------------


def video_codec_args(
    codec: Codec, encoder: Encoder, bitrate: int, final: Path, *, pass_number: int | None = None
) -> list[str]:
    """Encoder arguments at a target `bitrate`. `pass_number` (1 or 2) for CPU two-pass;
    pass logs are relative names, so the encode must run with a temp folder as cwd."""
    name = encoder_name(codec, encoder)
    rate = str(bitrate)
    tag = ["-tag:v", "hvc1"] if codec is Codec.HEVC and final.suffix.lower() != ".mkv" else []
    capped = ["-b:v", rate, "-maxrate", str(bitrate * 3 // 2), "-bufsize", str(bitrate * 2)]
    match encoder:
        case Encoder.CPU if codec is Codec.H264:
            passes = [] if pass_number is None else ["-pass", str(pass_number)]
            return [
                "-c:v", name, "-preset", "medium", "-profile:v", "high", "-b:v", rate,
                *passes, "-passlogfile", "x264",
            ]  # fmt: skip
        case Encoder.CPU:
            params = "log-level=error"
            if pass_number is not None:
                params = f"pass={pass_number}:stats=x265.log:{params}"
            return ["-c:v", name, "-preset", "medium", "-b:v", rate, "-x265-params", params, *tag]
        case Encoder.NVENC:
            return ["-c:v", name, "-preset", "p5", "-rc", "vbr", *capped, *tag]
        case Encoder.AMF:
            return ["-c:v", name, "-quality", "quality", "-rc", "vbr_peak", *capped, *tag]
        case Encoder.QSV:
            return ["-c:v", name, "-preset", "slow", *capped, *tag]


def _frame_filters(plan: ExportPlan, info: MediaInfo) -> list[str]:
    """Frame rate and size changes, shared by the encode and the SSIM comparison."""
    # Always constant frame rate: what sharing sites expect, and it sidesteps the QSV
    # timestamp bug on variable-frame-rate sources (see encoder.cfr_rate).
    chain = [f"fps={plan.fps.numerator}/{plan.fps.denominator}"]
    if (plan.width, plan.height) != (info.video.width, info.video.height):
        chain.append(f"scale={plan.width}:{plan.height}:flags=bicubic")
    return chain


def _video_filter(plan: ExportPlan, info: MediaInfo, encoder: Encoder) -> str:
    chain = _frame_filters(plan, info)
    chain.append("format=nv12" if encoder is Encoder.QSV else "format=yuv420p")
    return f"[0:v:0]{','.join(chain)}[v]"


def build_export_commands(
    info: MediaInfo,
    final: Path,
    plan: ExportPlan,
    codec: Codec,
    encoder: Encoder,
    audio: AudioMix,
    bitrate: int,
    *,
    command: str = "export",
    ffmpeg: str = "ffmpeg",
) -> list[list[str]]:
    """The ffmpeg commands for one attempt: two (pass 1, pass 2) on CPU, one on hardware.
    `command` is the name written into the output's clipdump tag."""
    source = str(info.path.resolve())
    partial = str(partial_path(final).resolve())
    head = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-y"]
    seek = ["-ss", seconds_arg(plan.start), "-i", source, "-t", seconds_arg(plan.duration)]
    vfilter = _video_filter(plan, info, encoder)
    two_pass = encoder is Encoder.CPU

    tracks = len(info.audio_streams)
    if tracks == 0:
        graph, audio_map, audio_args = vfilter, [], ["-an"]
    else:
        audio_args = ["-c:a", "aac", "-b:a", str(plan.audio_bitrate), "-ac", "2"]
        if audio == "mix" and tracks > 1:
            inputs = "".join(f"[0:a:{i}]" for i in range(tracks))
            mix = f"{inputs}amix=inputs={tracks}:duration=longest:dropout_transition=0[a]"
            graph, audio_map = f"{vfilter};{mix}", ["-map", "[a]"]
        else:
            graph, audio_map = vfilter, ["-map", "0:a:0"]

    final_cmd = [
        *head, *seek,
        "-filter_complex", graph, "-map", "[v]", *audio_map,
        "-map_metadata", "0", "-map_chapters", "-1", *tag_args(command),
        *video_codec_args(codec, encoder, bitrate, final, pass_number=2 if two_pass else None),
        *audio_args,
        *container_args(final),
        "-progress", "pipe:1", partial,
    ]  # fmt: skip
    if not two_pass:
        return [final_cmd]
    first = [
        *head, *seek,
        "-filter_complex", vfilter, "-map", "[v]", "-an",
        *video_codec_args(codec, encoder, bitrate, final, pass_number=1),
        "-f", "null", "-progress", "pipe:1", "-",
    ]  # fmt: skip
    return [first, final_cmd]


# --- Runners ----------------------------------------------------------------------------------


@functools.cache
def detect_export_encoders(codec: Codec, ffmpeg: str = "ffmpeg") -> HardwareReport:
    """Which encoders for `codec` work here (real test encodes, cached per process)."""
    final = Path("test.mp4")
    return detect_encoders_with(
        _NAMES[codec],
        lambda e: [*video_codec_args(codec, e, 2_000_000, final), "-pix_fmt", _test_pix_fmt(e)],
        ffmpeg,
    )


def _test_pix_fmt(encoder: Encoder) -> str:
    return "nv12" if encoder is Encoder.QSV else "yuv420p"


def _measure(
    info: MediaInfo,
    output: Path,
    plan: ExportPlan,
    ffmpeg: str,
    cancel: CancelToken | None = None,
) -> tuple[float, ...]:
    """SSIM against the source on 3 segments; reported, never judged. Empty on failure.

    The source goes through the export's own frame-rate and size filters first, so each
    output frame is compared with the source frame it was made from.
    """
    source_filter = ",".join(_frame_filters(plan, info))
    scores: list[float] = []
    try:
        for seg_start, length in plan_segments(plan.duration, 3.0, 3):
            scores.append(
                measure_ssim(
                    info.path,
                    output,
                    seg_start,
                    length,
                    ffmpeg=ffmpeg,
                    source_start=plan.start + seg_start,
                    source_filter=source_filter,
                    cancel=cancel,
                )
            )
    except VerifyError:
        return ()
    return tuple(scores)


def export(
    source: Path | str,
    final: Path | str,
    cap_bytes: int,
    *,
    start: float | None = None,
    end: float | None = None,
    codec: Codec = Codec.H264,
    encoder: Encoder = Encoder.CPU,
    audio: AudioMix = "mix",
    hooks: JobHooks | None = None,
    on_plan: Callable[[ExportPlan], None] | None = None,
    command: str = "export",
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> ExportResult:
    """Export `source` (or `start`..`end` of it) to `final`, at or under `cap_bytes`.

    Raises JobError for bad arguments or an impossible cap (nothing written), JobFailed for
    a failed encode, verification, or a cap still missed after the retries (nothing kept).
    On any failure, including Ctrl+C or a cancel through `hooks.cancel`, the partial and the
    pass logs are removed.
    `command` is the name written into the output's clipdump tag.
    """
    source, final = Path(source), Path(final)
    hooks = hooks or JobHooks()
    try:
        info = probe(source, ffprobe=ffprobe)
    except ProbeError as exc:
        raise JobError(str(exc)) from None
    start_s = 0.0 if start is None else start
    end_s = info.duration if end is None else end
    check_range(start_s, end_s, info.duration)
    partial = prepare_output(final, [source])
    plan = plan_export(info, cap_bytes, start_s, end_s, codec)
    if on_plan is not None:
        on_plan(plan)
    exe = shutil.which(ffmpeg)
    if exe is None:
        raise JobError("ffmpeg was not found on PATH")
    final.parent.mkdir(parents=True, exist_ok=True)

    logs = Path(tempfile.mkdtemp(prefix="clipdump-export-"))  # two-pass logs live here
    bitrate = plan.video_bitrate
    try:
        attempt = 0
        while True:
            attempt += 1
            if bitrate <= 0:
                raise JobFailed("the bitrate needed to fit the cap dropped to zero")
            commands = build_export_commands(
                info, final, plan, codec, encoder, audio, bitrate, command=command, ffmpeg=exe
            )
            retry = f" (retry {attempt - 1})" if attempt > 1 else ""
            for number, cmd in enumerate(commands, start=1):
                label = f"pass {number}/{len(commands)}" if len(commands) > 1 else "encoding"
                hooks.stage(f"{label}{retry}", plan.duration)
                try:
                    run_ffmpeg(cmd, hooks.on_progress, cwd=logs, cancel=hooks.cancel)
                except EncodeError as exc:
                    raise JobFailed(str(exc)) from None
            size = partial.stat().st_size
            if size <= cap_bytes:
                break
            if attempt > MAX_RETRIES:
                raise JobFailed(
                    f"output is {size:,} bytes, over the {cap_bytes:,}-byte cap after "
                    f"{MAX_RETRIES} retries; nothing was kept"
                )
            bitrate = next_bitrate(bitrate, size, cap_bytes)
            discard_partial(partial)

        hooks.stage("verifying")
        report = verify_new_file(
            partial,
            expected_duration=plan.duration,
            expected_audio=1 if info.audio_streams else 0,
            ffmpeg=exe,
            ffprobe=ffprobe,
            cancel=hooks.cancel,
        )
        # Measured again: this is the last look at the exact file that gets committed.
        size = partial.stat().st_size
        size_check = Check("size", size <= cap_bytes, f"{size:,} of {cap_bytes:,} bytes")
        report = VerifyReport((*report.checks, size_check))
        if not report.passed:
            raise JobFailed(f"verification failed: {report.summary()}")
        hooks.stage("measuring SSIM")
        scores = _measure(info, partial, plan, exe, hooks.cancel)
        try:
            commit_new(partial, final)
        except OutputExistsError as exc:
            raise JobFailed(str(exc)) from None
    except BaseException:
        discard_partial(partial)
        raise
    finally:
        shutil.rmtree(logs, ignore_errors=True)
    return ExportResult(final, plan, bitrate, size, cap_bytes, attempt, report, scores)
