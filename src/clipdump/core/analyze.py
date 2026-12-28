"""Probe a whole library and estimate savings without encoding anything.

Backs `clipdump scan`. UI-free: callers get typed results, and can follow progress through
an optional callback.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from clipdump.core.cancel import CancelToken, check
from clipdump.core.presets import Preset, estimate_output_size, skip_reason
from clipdump.core.probe import MediaInfo, ProbeError, probe
from clipdump.core.scan import EXCLUDED, OnLink, VideoFile, scan
from clipdump.core.sources import Layout


@dataclass(frozen=True, slots=True)
class FileAnalysis:
    video: VideoFile
    info: MediaInfo | None = None  # None when the file could not be probed
    error: str | None = None
    skip: str | None = None  # why skip-smart would leave this file alone
    estimated_bytes: int | None = None  # None when unreadable

    @property
    def will_compress(self) -> bool:
        return self.info is not None and self.skip is None

    @property
    def estimated_saving(self) -> int:
        """0 for a clip that is left alone, also if it is the user who excluded it."""
        if self.estimated_bytes is None or self.skip is not None:
            return 0
        return max(self.video.size_bytes - self.estimated_bytes, 0)


@dataclass(frozen=True, slots=True)
class GameSummary:
    game: str
    files: int
    size_bytes: int
    estimated_saving: int
    to_compress: int
    skipped: int
    unreadable: int


def analyze_file(video: VideoFile, preset: Preset, *, ffprobe: str = "ffprobe") -> FileAnalysis:
    """Probe one file. An unreadable file becomes an analysis with `error` set, never a raise."""
    try:
        info = probe(video.path, ffprobe=ffprobe)
    except ProbeError as exc:
        prefix = f"{video.path}: "
        message = str(exc)
        while message.startswith(prefix):
            message = message[len(prefix) :]
        return FileAnalysis(video, error=message)
    return judge(video, info, preset)


def judge(video: VideoFile, info: MediaInfo, preset: Preset) -> FileAnalysis:
    """What `preset` would do with a clip that was probed already."""
    return FileAnalysis(
        video,
        info=info,
        skip=video.excluded or skip_reason(info, preset),
        estimated_bytes=estimate_output_size(info, preset),
    )


def analyze_library(
    path: Path | str,
    preset: Preset,
    *,
    exclude: Path | str | None = None,
    layout: Layout | None = None,
    on_file: Callable[[int, int, VideoFile], None] | None = None,
    on_link: OnLink | None = None,
    cancel: CancelToken | None = None,
    ffprobe: str = "ffprobe",
) -> list[FileAnalysis]:
    """Scan `path` and analyze every video in it. With the `layout` of an output folder, what it
    excludes counts as skipped. Raises ScanError for a bad path, and
    Cancelled if `cancel` is cancelled (checked before each file; nothing is written)."""
    files = scan(path, exclude=exclude, on_link=on_link)
    if layout is not None:
        files = [replace(v, excluded=EXCLUDED[layout.exclusion(v.path.resolve())]) for v in files]
    analyses: list[FileAnalysis] = []
    for index, video in enumerate(files, start=1):
        check(cancel)
        if on_file is not None:
            on_file(index, len(files), video)
        analyses.append(analyze_file(video, preset, ffprobe=ffprobe))
    return analyses


def summarize_by_game(analyses: Iterable[FileAnalysis]) -> list[GameSummary]:
    """One summary row per game, in the order games first appear."""
    grouped: dict[str, list[FileAnalysis]] = {}
    for analysis in analyses:
        grouped.setdefault(analysis.video.game, []).append(analysis)
    return [
        GameSummary(
            game=game,
            files=len(items),
            size_bytes=sum(a.video.size_bytes for a in items),
            estimated_saving=sum(a.estimated_saving for a in items),
            to_compress=sum(1 for a in items if a.will_compress),
            skipped=sum(1 for a in items if a.skip is not None),
            unreadable=sum(1 for a in items if a.error is not None),
        )
        for game, items in grouped.items()
    ]
