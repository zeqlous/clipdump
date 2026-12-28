"""The last scan of an output folder, kept so it can be shown again without scanning.

For display only. Nothing is ever decided from it: compressing, replacing and purging look at
the files themselves (invariant 10), so a stale or deleted cache is harmless. The caller says
where it is kept; it is never put in the library.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from clipdump.core.analyze import FileAnalysis, judge
from clipdump.core.overview import FileState, FileStatus, LibraryOverview, games_of
from clipdump.core.paths import path_key, write_json_atomically
from clipdump.core.presets import Preset
from clipdump.core.probe import AudioStream, MediaInfo, VideoStream
from clipdump.core.scan import SkippedLink, VideoFile
from clipdump.core.sources import Layout

# 1 (clipdump 0.5): scans from before games could share a name. They can call clips blocked, or
# compressed, that are not any more, so they are not shown.
# 2 (0.6 and 0.7): the scan followed links, so a clip could be in it twice.
VERSION = 3


def cache_path(cache_dir: Path, out_dir: Path) -> Path:
    name = hashlib.sha1(path_key(out_dir).encode("utf-8")).hexdigest()[:16]
    return cache_dir / f"scan-{name}.json"


def save(path: Path, overview: LibraryOverview) -> None:
    """Raises OSError if it cannot be written."""
    write_json_atomically(
        path,
        {
            "version": VERSION,
            "folders": _folders(overview.layout),
            "scanned_at": overview.scanned_at.isoformat() if overview.scanned_at else None,
            "files": [_file(status) for status in overview.files],
            "links": [[str(k.path), str(k.target), str(k.folder)] for k in overview.links],
        },
    )


def load(path: Path, layout: Layout, preset: Preset) -> LibraryOverview | None:
    """The saved scan, judged by `preset`. None if there is none, it cannot be read, or the
    folders or game names changed since (it would show clips in the wrong places)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != VERSION or data["folders"] != _folders(layout):
            return None
        files = tuple(_read_file(entry, preset) for entry in data["files"])
        when = data["scanned_at"]
        overview = LibraryOverview(
            layout=layout,
            out_dir=layout.out_dir,
            files=files,
            games=games_of(files, layout),
            scanned_at=datetime.fromisoformat(when) if when else None,
            links=tuple(SkippedLink(*map(Path, link)) for link in data["links"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return overview.for_preset(preset).with_exclusions(layout)


def _folders(layout: Layout) -> dict[str, list[list[str]]]:
    return {
        "sources": [[str(s.path), s.kind.value] for s in layout.sources],
        "games": [[str(g.folder), g.output] for g in layout.games],
    }


# --- One file ---------------------------------------------------------------------------------


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _file(status: FileStatus) -> dict[str, Any]:
    video, info = status.video, status.analysis.info
    return {
        "path": str(video.path),
        "game_folder": str(video.game_folder),
        "size": video.size_bytes,
        "mtime_ns": video.mtime_ns,
        "output_name": video.output_name,
        "problem": video.problem,
        "legacy_root": _text(video.legacy_root),
        "info": None if info is None else _info(info),
        "error": status.analysis.error,
        "state": status.state.value,
        "detail": status.detail,
        "output": _text(status.output),
        "output_bytes": status.output_bytes,
        "original_bytes": status.original_bytes,
        "original_deleted": status.original_deleted,
    }


def _info(info: MediaInfo) -> dict[str, Any]:
    return {
        "format": info.format_name,
        "duration": info.duration,
        "size": info.size_bytes,
        "bit_rate": info.bit_rate,
        "video": [
            [
                s.index,
                s.codec_name,
                s.width,
                s.height,
                s.fps,
                s.bit_rate,
                s.pix_fmt,
                s.nb_frames,
                _text(s.r_frame_rate),
                _text(s.avg_frame_rate),
                s.start_time,
                s.duration,
            ]
            for s in info.video_streams
        ],
        "audio": [
            [s.index, s.codec_name, s.channels, s.sample_rate, s.bit_rate, s.language, s.title]
            for s in info.audio_streams
        ],
        "tags": info.tags,
        "start_time": info.start_time,
    }


def _fraction(value: str | None) -> Fraction | None:
    return None if value is None else Fraction(value)


def _path(value: str | None) -> Path | None:
    return None if value is None else Path(value)


def _video_stream(
    index: int,
    codec: str,
    width: int,
    height: int,
    fps: float | None,
    bit_rate: int | None,
    pix_fmt: str | None,
    frames: int | None,
    nominal: str | None,
    average: str | None,
    start: float | None,
    duration: float | None,
) -> VideoStream:
    return VideoStream(
        index,
        codec,
        width,
        height,
        fps,
        bit_rate,
        pix_fmt,
        frames,
        _fraction(nominal),
        _fraction(average),
        start,
        duration,
    )


def _read_info(path: Path, data: dict[str, Any]) -> MediaInfo:
    video = tuple(_video_stream(*s) for s in data["video"])
    return MediaInfo(
        path,
        data["format"],
        data["duration"],
        data["size"],
        data["bit_rate"],
        video,
        tuple(AudioStream(*s) for s in data["audio"]),
        data["tags"],
        data["start_time"],
    )


def _read_file(entry: dict[str, Any], preset: Preset) -> FileStatus:
    video = VideoFile(
        Path(entry["path"]),
        Path(entry["game_folder"]),
        entry["size"],
        entry["mtime_ns"],
        entry["output_name"],
        entry["problem"],
        legacy_root=_path(entry["legacy_root"]),
    )
    if entry["info"] is None:
        analysis = FileAnalysis(video, error=entry["error"])
    else:
        analysis = judge(video, _read_info(video.path, entry["info"]), preset)
    return FileStatus(
        analysis,
        FileState(entry["state"]),
        entry["detail"],
        _path(entry["output"]),
        entry["output_bytes"],
        entry["original_bytes"],
        entry["original_deleted"],
    )
