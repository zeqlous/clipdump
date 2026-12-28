"""Join several clips, in the order given, into one new file. The inputs are only read.

- When every clip has the same video codec, resolution, frame rate and pixel format, and
  the same audio tracks (codec, channels, sample rate), they are joined losslessly with
  ffmpeg's concat demuxer (stream copy).
- Otherwise each clip is re-encoded, normalised to the first one (size with letterboxing,
  frame rate, audio format), with the compress preset/encoder; audio becomes AAC.
- If a stream-copy join fails verification (for example, the encoder settings differ in a
  way the probe cannot see), it is discarded and the clips are re-encoded instead. MPEG-TS
  clips are first joined once more without the `hvc1` tag (`copy_tags`).
- With a size cap, the joined result goes through the export pipeline (`export.py`).

Pure layer: `stream_layout`, `mismatches`, `concat_list`, `copy_tags`, `build_*_command`.
Runner: `compile_clips`.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from clipdump.core.encoder import (
    EncodeError,
    EncodeOptions,
    container_args,
    copied_video_tag,
    discard_partial,
    hevc_args,
    run_ffmpeg,
)
from clipdump.core.export import AudioMix, Codec, ExportResult, export, source_fps
from clipdump.core.job import JobError, JobFailed, JobHooks, prepare_output, verify_new_file
from clipdump.core.outputs import OutputExistsError, commit_new, tag_args
from clipdump.core.presets import Encoder
from clipdump.core.probe import MediaInfo, ProbeError, probe
from clipdump.core.verify import VerifyReport

AUDIO_BITRATE = "192k"  # per track, when re-encoding (the concat filter needs decoded audio)
_LAYOUTS = {1: "mono", 2: "stereo", 6: "5.1"}


@dataclass(frozen=True, slots=True)
class StreamLayout:
    """What has to match for clips to be joined without re-encoding."""

    codec: str
    width: int
    height: int
    fps: Fraction | None
    pix_fmt: str | None
    audio: tuple[tuple[str, int | None, int | None], ...]  # (codec, channels, sample rate)


@dataclass(frozen=True, slots=True)
class CompilePlan:
    inputs: tuple[MediaInfo, ...]
    mismatches: tuple[str, ...]  # why stream copy is not possible; empty if it is

    @property
    def can_copy(self) -> bool:
        return not self.mismatches

    @property
    def total_duration(self) -> float:
        return sum(i.duration for i in self.inputs)


@dataclass(frozen=True, slots=True)
class CompileResult:
    output: Path
    copied: bool  # True: joined losslessly; False: re-encoded
    fell_back: bool  # a stream copy failed verification and was re-encoded instead
    copy_failure: str  # why the copy failed, when it did
    duration: float  # the sum of the inputs
    size_bytes: int
    report: VerifyReport
    export: ExportResult | None = None  # with a size cap


# --- Pure -------------------------------------------------------------------------------------


def stream_layout(info: MediaInfo) -> StreamLayout:
    v = info.video
    return StreamLayout(
        codec=v.codec_name,
        width=v.width,
        height=v.height,
        fps=v.r_frame_rate,
        pix_fmt=v.pix_fmt,
        audio=tuple((a.codec_name, a.channels, a.sample_rate) for a in info.audio_streams),
    )


def mismatches(infos: Sequence[MediaInfo]) -> tuple[str, ...]:
    """Every way a clip differs from the first, in words. Empty: stream copy is possible."""
    first = stream_layout(infos[0])
    found: list[str] = []
    for number, info in enumerate(infos[1:], start=2):
        other = stream_layout(info)
        name = info.path.name
        if other.codec != first.codec:
            found.append(f"clip {number} ({name}): codec {other.codec} vs {first.codec}")
        if (other.width, other.height) != (first.width, first.height):
            found.append(
                f"clip {number} ({name}): {other.width}x{other.height} "
                f"vs {first.width}x{first.height}"
            )
        if other.fps != first.fps:
            found.append(f"clip {number} ({name}): frame rate {other.fps} vs {first.fps}")
        if other.pix_fmt != first.pix_fmt:
            found.append(f"clip {number} ({name}): pixel format {other.pix_fmt} vs {first.pix_fmt}")
        if other.audio != first.audio:
            found.append(f"clip {number} ({name}): audio tracks differ")
    return tuple(found)


@dataclass(frozen=True, slots=True)
class OddClip:
    number: int  # its place in the order, from 1
    differences: tuple[str, ...]  # in plain words


def odd_clips(infos: Sequence[MediaInfo]) -> tuple[OddClip, ...]:
    """The clips that prevent joining without re-encoding, and what is different about them,
    compared to the first clip."""
    first = stream_layout(infos[0])
    odd: list[OddClip] = []
    for number, info in enumerate(infos[1:], start=2):
        other = stream_layout(info)
        differences = {
            "picture size": (other.width, other.height) != (first.width, first.height),
            "frame rate": other.fps != first.fps,
            "codec": other.codec != first.codec,
            "pixel format": other.pix_fmt != first.pix_fmt,
            "sound": other.audio != first.audio,
        }
        if any(differences.values()):
            odd.append(OddClip(number, tuple(name for name, on in differences.items() if on)))
    return tuple(odd)


def concat_list(paths: Sequence[Path]) -> str:
    """The concat demuxer's list file. Paths are absolute, with forward slashes, quoted;
    a single quote inside a path becomes '\\'' (close, escaped quote, reopen)."""
    lines = []
    for path in paths:
        text = path.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{text}'")
    return "\n".join(lines) + "\n"


def copy_tags(infos: Sequence[MediaInfo], out: Path) -> list[list[str]]:
    """The video tag arguments to try for a lossless join, best first.

    With `hvc1`, ffmpeg keeps the decoder settings of an MPEG-TS join only once, for the whole
    file. If the clips were recorded with different settings, the later ones no longer decode;
    without the tag every clip keeps its own. A lossless `hev1` file beats encoding again.
    """
    tag = copied_video_tag(infos[0].video.codec_name, _container_of(out))
    if tag and any(info.format_name == "mpegts" for info in infos):
        return [tag, []]
    return [tag]


def build_copy_command(
    list_file: Path, out: Path, *, tag: Sequence[str] = (), ffmpeg: str = "ffmpeg"
) -> list[str]:
    """Join losslessly with the concat demuxer into `out` (the file written). `tag` is one of
    `copy_tags`."""
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-y",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-map", "0:v:0", "-map", "0:a?", "-map_chapters", "-1", *tag_args("compile"),
        "-c", "copy", *tag,
        *container_args(_container_of(out)),
        "-progress", "pipe:1", str(out),
    ]  # fmt: skip


def _container_of(out: Path) -> Path:
    """`clip.mp4.partial` -> `clip.mp4`, so the container comes from the real extension."""
    return out.with_suffix("") if out.suffix == ".partial" else out


def build_reencode_command(
    infos: Sequence[MediaInfo], out: Path, options: EncodeOptions, *, ffmpeg: str = "ffmpeg"
) -> list[str]:
    """Re-encode every clip to the first one's size, frame rate and audio tracks, and join.

    Clips with another shape are letterboxed, not stretched. A clip missing an audio track
    the first one has gets silence of its own length in that track.
    """
    first = infos[0]
    w, h = first.video.width, first.video.height
    fps = source_fps(first)
    tracks = first.audio_streams
    inputs: list[str] = []
    parts: list[str] = []
    labels: list[str] = []
    for i, info in enumerate(infos):
        inputs += ["-i", str(info.path)]
        parts.append(
            f"[{i}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
            f"fps={fps.numerator}/{fps.denominator},format=yuv420p[v{i}]"
        )
        labels.append(f"[v{i}]")
        for k, track in enumerate(tracks):
            rate = track.sample_rate or 48000
            layout = _LAYOUTS.get(track.channels or 2, "stereo")
            if k < len(info.audio_streams):
                parts.append(
                    f"[{i}:a:{k}]aresample={rate},"
                    f"aformat=sample_rates={rate}:channel_layouts={layout}[a{i}_{k}]"
                )
            else:
                parts.append(
                    f"anullsrc=r={rate}:cl={layout},atrim=duration={info.duration:.6f}[a{i}_{k}]"
                )
            labels.append(f"[a{i}_{k}]")
    outs = "[v]" + "".join(f"[a{k}]" for k in range(len(tracks)))
    parts.append(f"{''.join(labels)}concat=n={len(infos)}:v=1:a={len(tracks)}{outs}")
    maps = ["-map", "[v]"]
    for k in range(len(tracks)):
        maps += ["-map", f"[a{k}]"]
    audio = ["-c:a", "aac", "-b:a", AUDIO_BITRATE] if tracks else []
    final = _container_of(out)
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-y",
        *inputs,
        "-filter_complex", ";".join(parts), *maps,
        "-map_metadata", "0", "-map_chapters", "-1", *tag_args("compile"),
        *hevc_args(options, final), *audio,
        *container_args(final),
        "-progress", "pipe:1", str(out),
    ]  # fmt: skip


# --- Runner -----------------------------------------------------------------------------------


def plan_compile(paths: Sequence[Path | str], *, ffprobe: str = "ffprobe") -> CompilePlan:
    """Probe the inputs and decide whether they can be joined without re-encoding."""
    if len(paths) < 2:
        raise JobError("give at least two clips to compile")
    infos: list[MediaInfo] = []
    for path in paths:
        try:
            infos.append(probe(path, ffprobe=ffprobe))
        except ProbeError as exc:
            raise JobError(str(exc)) from None
    return CompilePlan(tuple(infos), mismatches(infos))


def _join(
    plan: CompilePlan,
    out: Path,
    options: EncodeOptions,
    hooks: JobHooks,
    scratch: Path,
    ffmpeg: str,
    ffprobe: str,
) -> tuple[bool, bool, str, VerifyReport]:
    """Write the joined clips to `out`; returns (copied, fell_back, copy failure, report).
    Raises JobFailed if the result fails verification."""
    expected_audio = len(plan.inputs[0].audio_streams)
    tolerance = 0.5 * len(plan.inputs)  # spec: within 0.5 s per input of the sum

    def check() -> VerifyReport:
        hooks.stage("verifying")
        return verify_new_file(
            out,
            expected_duration=plan.total_duration,
            expected_audio=expected_audio,
            duration_tolerance=tolerance,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            cancel=hooks.cancel,
        )

    copy_failure = ""
    if plan.can_copy:
        list_file = scratch / "inputs.txt"
        list_file.write_text(concat_list([i.path for i in plan.inputs]), encoding="utf-8")
        for tag in copy_tags(plan.inputs, out):
            hooks.stage("joining (lossless copy)", plan.total_duration)
            try:
                run_ffmpeg(
                    build_copy_command(list_file, out, tag=tag, ffmpeg=ffmpeg),
                    hooks.on_progress,
                    cancel=hooks.cancel,
                )
                report = check()
                if report.passed:
                    return True, False, "", report
                copy_failure = report.summary()
            except EncodeError as exc:
                copy_failure = str(exc)
            discard_partial(out)

    hooks.stage("re-encoding", plan.total_duration)
    try:
        run_ffmpeg(
            build_reencode_command(plan.inputs, out, options, ffmpeg=ffmpeg),
            hooks.on_progress,
            cancel=hooks.cancel,
        )
    except EncodeError as exc:
        raise JobFailed(str(exc)) from None
    report = check()
    if not report.passed:
        raise JobFailed(f"verification failed: {report.summary()}")
    return False, bool(copy_failure), copy_failure, report


def compile_clips(
    plan: CompilePlan,
    final: Path | str,
    options: EncodeOptions,
    *,
    max_size: int | None = None,
    codec: Codec = Codec.H264,
    export_encoder: Encoder = Encoder.CPU,
    audio: AudioMix = "mix",
    hooks: JobHooks | None = None,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> CompileResult:
    """Join `plan.inputs` into `final` (a new file); verify; commit.

    `options` is the compress preset/encoder for a re-encode. With `max_size`, the joined
    result is written to a temporary file next to `final` and exported under the cap with
    `codec`, `export_encoder` and `audio`. On any failure, including Ctrl+C or a cancel
    through `hooks.cancel`, every partial and temporary file is removed.
    Raises JobError / JobFailed like `trim` and `export`.
    """
    final = Path(final)
    hooks = hooks or JobHooks()
    partial = prepare_output(final, [i.path for i in plan.inputs])
    exe = shutil.which(ffmpeg)
    if exe is None:
        raise JobError("ffmpeg was not found on PATH")
    final.parent.mkdir(parents=True, exist_ok=True)
    # A fresh folder next to the output, always ours, so cleaning it up can never touch
    # anything else. (Next to the output rather than in %TEMP%: a long compilation can be big.)
    scratch = Path(tempfile.mkdtemp(prefix=".clipdump-compile-", dir=final.parent))
    try:
        if max_size is None:
            copied, fell_back, why, report = _join(
                plan, partial, options, hooks, scratch, exe, ffprobe
            )
            size = partial.stat().st_size
            try:
                commit_new(partial, final)
            except OutputExistsError as exc:
                raise JobFailed(str(exc)) from None
            return CompileResult(final, copied, fell_back, why, plan.total_duration, size, report)

        joined = scratch / "joined.mkv.partial"
        copied, fell_back, why, report = _join(plan, joined, options, hooks, scratch, exe, ffprobe)
        exported = export(
            joined,
            final,
            max_size,
            codec=codec,
            encoder=export_encoder,
            audio=audio,
            hooks=hooks,
            command="compile",
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
        )
        return CompileResult(
            final,
            copied,
            fell_back,
            why,
            plan.total_duration,
            exported.size_bytes,
            exported.report,
            exported,
        )
    except BaseException:
        discard_partial(partial)
        raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
