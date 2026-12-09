"""Run the whole pipeline over a library: scan -> encode -> verify -> commit -> report.

UI-free. Callers observe a run through optional `BatchHooks` callbacks, and get a
`BatchResult` back. One file failing never stops the batch; Ctrl+C ends it cleanly.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from clipdump.core.encoder import (
    EncodeError,
    EncodeOptions,
    Progress,
    commit_output,
    discard_partial,
    encode,
    partial_path,
)
from clipdump.core.presets import estimate_output_size, skip_reason
from clipdump.core.probe import MediaInfo, ProbeError, probe
from clipdump.core.scan import VideoFile, output_path, scan
from clipdump.core.verify import VerifyOptions, verify_output


class BatchError(Exception):
    """The batch could not start (for example, output and source directories are the same)."""


class Status(StrEnum):
    COMPRESSED = "compressed"  # encoded, verified, committed
    SKIPPED = "skipped"  # skip-smart: already efficient, left alone
    RESUMED = "resumed"  # a verified output already exists
    LARGER = "larger"  # output was bigger than the source: discarded, original kept
    FAILED = "failed"  # see `detail`; the source is untouched
    PLANNED = "planned"  # dry run: would be compressed


@dataclass(frozen=True, slots=True)
class BatchOptions:
    encode: EncodeOptions
    verify: VerifyOptions = field(default_factory=VerifyOptions)
    dry_run: bool = False


@dataclass(frozen=True, slots=True)
class FileResult:
    video: VideoFile
    status: Status
    detail: str = ""
    output: Path | None = None
    output_bytes: int | None = None  # real size when COMPRESSED/RESUMED, an estimate when PLANNED
    elapsed: float = 0.0

    @property
    def saved_bytes(self) -> int:
        """Bytes saved (estimated for PLANNED). Zero for anything that left the file as-is."""
        if self.status in (Status.COMPRESSED, Status.PLANNED) and self.output_bytes is not None:
            return self.video.size_bytes - self.output_bytes
        return 0


@dataclass(slots=True)
class BatchResult:
    dry_run: bool
    results: list[FileResult] = field(default_factory=list)
    interrupted: bool = False

    def count(self, status: Status) -> int:
        return sum(1 for r in self.results if r.status is status)

    @property
    def failures(self) -> list[FileResult]:
        return [r for r in self.results if r.status is Status.FAILED]

    @property
    def saved_bytes(self) -> int:
        return sum(r.saved_bytes for r in self.results)

    @property
    def processed_bytes(self) -> int:
        """Total source size of the files that were (or would be) compressed."""
        wanted = (Status.COMPRESSED, Status.PLANNED)
        return sum(r.video.size_bytes for r in self.results if r.status in wanted)


@dataclass(slots=True)
class BatchHooks:
    """Optional callbacks so a UI can follow along. All default to doing nothing."""

    on_file: Callable[[int, int, VideoFile], None] | None = None  # (index, total, file) starts
    on_encode: Callable[[VideoFile, MediaInfo], None] | None = None  # probed; encoding begins
    on_progress: Callable[[Progress], None] | None = None  # ffmpeg progress snapshots
    on_verify: Callable[[VideoFile], None] | None = None  # encode done; verifying
    on_result: Callable[[FileResult], None] | None = None  # file finished


def _megabytes(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


def process_file(
    video: VideoFile,
    out_dir: Path,
    options: BatchOptions,
    hooks: BatchHooks | None = None,
    *,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> FileResult:
    """Handle one file end to end. Ctrl+C propagates (after the partial is removed)."""
    hooks = hooks or BatchHooks()
    final = output_path(video, out_dir)

    # A final file only ever appears after verification passed, so existence means "done".
    if final.is_file():
        return FileResult(
            video,
            Status.RESUMED,
            "verified output already exists",
            output=final,
            output_bytes=final.stat().st_size,
        )

    try:
        info = probe(video.path, ffprobe=ffprobe)
    except ProbeError as exc:
        return FileResult(video, Status.FAILED, str(exc))

    reason = skip_reason(info, options.encode.preset)
    if reason is not None:
        return FileResult(video, Status.SKIPPED, reason)

    if options.dry_run:
        estimate = estimate_output_size(info, options.encode.preset)
        return FileResult(video, Status.PLANNED, "estimated", output=final, output_bytes=estimate)

    if hooks.on_encode is not None:
        hooks.on_encode(video, info)

    started = time.monotonic()
    partial = partial_path(final)
    try:
        encoded = encode(
            video.path, final, options.encode, on_progress=hooks.on_progress, ffmpeg=ffmpeg
        )

        if encoded.size_bytes >= video.size_bytes:
            discard_partial(partial)
            detail = (
                f"output {_megabytes(encoded.size_bytes)} is not smaller than "
                f"source {_megabytes(video.size_bytes)}; kept the original"
            )
            return FileResult(video, Status.LARGER, detail, elapsed=time.monotonic() - started)

        if hooks.on_verify is not None:
            hooks.on_verify(video)
        report = verify_output(
            info,
            encoded.partial,
            options.verify,
            audio=options.encode.audio,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
        )
        if not report.passed:
            discard_partial(partial)
            detail = f"verification failed: {report.summary()}"
            return FileResult(video, Status.FAILED, detail, elapsed=time.monotonic() - started)

        commit_output(encoded.partial, final, video.path)
    except EncodeError as exc:
        return FileResult(video, Status.FAILED, str(exc), elapsed=time.monotonic() - started)
    except BaseException:  # includes Ctrl+C: never leave a partial behind, then re-raise
        discard_partial(partial)
        raise

    return FileResult(
        video,
        Status.COMPRESSED,
        output=final,
        output_bytes=final.stat().st_size,
        elapsed=time.monotonic() - started,
    )


def run_batch(
    path: Path | str,
    out_dir: Path | str,
    options: BatchOptions,
    hooks: BatchHooks | None = None,
    *,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> BatchResult:
    """Process every video under `path`, mirroring the folder structure into `out_dir`.

    A failure in one file is recorded and the run continues. Ctrl+C stops the run and
    returns what was done so far with `interrupted=True`.
    """
    hooks = hooks or BatchHooks()
    source = Path(path)
    out = Path(out_dir)

    scan_root = source if source.is_dir() else source.parent
    if out.resolve() == scan_root.resolve():
        raise BatchError("the output directory must be different from the source directory")

    files = scan(source, exclude=out)  # never rescan our own results
    result = BatchResult(dry_run=options.dry_run)
    try:
        for index, video in enumerate(files, start=1):
            if hooks.on_file is not None:
                hooks.on_file(index, len(files), video)
            try:
                file_result = process_file(
                    video, out, options, hooks, ffmpeg=ffmpeg, ffprobe=ffprobe
                )
            except Exception as exc:  # a bug or odd I/O error in one file must not end the run
                file_result = FileResult(video, Status.FAILED, f"{type(exc).__name__}: {exc}")
            result.results.append(file_result)
            if hooks.on_result is not None:
                hooks.on_result(file_result)
    except KeyboardInterrupt:
        result.interrupted = True
    return result
