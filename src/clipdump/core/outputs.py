"""What every file clipdump writes has in common: an identifying tag and a safe final rename.

Every output (compress, trim, export, compile) carries the container tag `clipdump`, so a
later `compress` recognises it and never re-encodes it. `commit_new` is the final step for the
single-file commands: it renames the verified partial into place, refusing to overwrite.
"""

from __future__ import annotations

import os
from pathlib import Path

from clipdump import __version__
from clipdump.core.probe import MediaInfo

OUTPUT_TAG = "clipdump"  # ffprobe shows it lowercase in MP4, uppercase in MKV; parsing lowercases


class OutputExistsError(Exception):
    """The final output path is already taken. Nothing was overwritten."""


def tag_args(command: str) -> list[str]:
    """ffmpeg arguments that mark the output as made by `command` of this clipdump version.

    Must come after `-map_metadata`, which would otherwise copy over it. MP4/MOV also need
    `-movflags use_metadata_tags` (see `encoder.container_args`) or the key is dropped.
    """
    return ["-metadata", f"{OUTPUT_TAG}={command} {__version__}"]


def is_clipdump_output(info: MediaInfo) -> bool:
    return OUTPUT_TAG in info.tags


def commit_new(partial: Path, final: Path) -> None:
    """Rename `partial` to `final`, which must not exist. Raises OutputExistsError if it does.

    The check and the rename are one step: on Windows `os.rename` itself refuses an existing
    target; elsewhere a hard link does (then the partial name is removed). A separate
    "exists?" check before `os.replace` would leave a moment in which a new file at `final`
    could be overwritten.
    """
    try:
        if os.name == "nt":
            os.rename(partial, final)
        else:
            os.link(partial, final)
            partial.unlink()
    except FileExistsError:
        raise OutputExistsError(f"{final} already exists; nothing was overwritten") from None
