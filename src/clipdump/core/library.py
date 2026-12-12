"""The library root: the folder that output paths are measured from.

Outputs mirror each source's path *relative to a folder*. If that folder were simply whatever
was passed on the command line, compressing one game folder would write somewhere else than
compressing the whole library. So the first run records the library root in a small marker
file under the output folder, and later runs measure from it.

The marker is not the vault: it describes the output tree's layout, so it is used even with
`--no-vault`. Losing it never makes anything count as "done" (the resume check does that).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from clipdump.core.vault import VAULT_DIRNAME

MARKER_FILENAME = "library-root"


class LibraryError(Exception):
    """The library root cannot be determined, or the scan path does not belong to it."""


@dataclass(frozen=True, slots=True)
class LibraryRoot:
    path: Path  # resolved
    needs_write: bool = False  # not recorded yet, or about to replace the record
    replaces: Path | None = None  # the previously recorded root, if it differs


def marker_path(out_dir: Path | str) -> Path:
    return Path(out_dir) / VAULT_DIRNAME / MARKER_FILENAME


def read_marker(out_dir: Path | str) -> Path | None:
    """The recorded root, or None if there is no marker. A damaged marker raises: guessing
    instead could put outputs in the wrong place."""
    path = marker_path(out_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise LibraryError(f"{path}: could not read the library root marker ({exc})") from exc
    try:
        root = json.loads(text)["library_root"]
        if not isinstance(root, str) or not Path(root).is_absolute():
            raise ValueError("library_root is not a full path")
    except (ValueError, KeyError, TypeError) as exc:
        raise LibraryError(
            f"{path}: damaged library root marker. Delete it, or pass --library-root."
        ) from exc
    return Path(root)


def write_marker(out_dir: Path | str, root: Path) -> None:
    """Record `root`. Written to a temp file first so a crash can't leave half a marker."""
    path = marker_path(out_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    stored = {"version": 1, "library_root": str(Path(root).resolve())}
    temp.write_text(json.dumps(stored), encoding="utf-8")
    os.replace(temp, path)


def resolve_library_root(
    source: Path | str, out_dir: Path | str, override: Path | str | None = None
) -> LibraryRoot:
    """Decide which folder output paths are measured from for this run. Writes nothing.

    Order: `override` (--library-root), then the marker, then the scanned folder. A single
    file never *records* a root, since its parent folder is rarely the whole library.
    """
    source = Path(source).resolve()
    out = Path(out_dir).resolve()
    folder = source if source.is_dir() else source.parent
    if folder == out:
        raise LibraryError("the output directory must be different from the source directory")

    if override is not None:
        root = Path(override).resolve()
        if not root.is_dir():
            raise LibraryError(f"{root}: the library root must be an existing folder")
        try:
            recorded = read_marker(out)
        except LibraryError:
            recorded = None  # the override is how a damaged marker gets replaced
        replaces = recorded if recorded is not None and recorded != root else None
        found = LibraryRoot(root, needs_write=recorded != root, replaces=replaces)
    elif (recorded := read_marker(out)) is not None:
        found = LibraryRoot(recorded.resolve())
    else:
        found = LibraryRoot(folder, needs_write=source.is_dir())

    if not folder.is_relative_to(found.path):
        raise LibraryError(
            f"{source} is outside this output folder's library root, {found.path}. "
            "Use a different --out, or pass --library-root to change the root."
        )
    if found.path == out:
        raise LibraryError("the output directory must be different from the library root")
    return found
