"""Tests for clipdump.core.library: the marker file and the library-root rules. No ffmpeg."""

from __future__ import annotations

from pathlib import Path

import pytest

from clipdump.core.library import (
    LibraryError,
    marker_path,
    read_marker,
    resolve_library_root,
    write_marker,
)


@pytest.fixture
def lib(tmp_path: Path) -> Path:
    (tmp_path / "lib" / "Game").mkdir(parents=True)
    (tmp_path / "lib" / "Game" / "a.mp4").write_bytes(b"x")
    return (tmp_path / "lib").resolve()


def test_marker_round_trip(tmp_path: Path, lib: Path) -> None:
    out = tmp_path / "out"
    assert read_marker(out) is None
    write_marker(out, lib)
    assert marker_path(out) == out / ".clipdump" / "library-root"
    assert read_marker(out) == lib
    assert list(marker_path(out).parent.iterdir()) == [marker_path(out)]  # no temp file left


@pytest.mark.parametrize(
    "content",
    ["", "not json", "[]", "{}", '{"library_root": 3}', '{"library_root": "lib"}'],
)
def test_damaged_marker_is_an_error_unless_overridden(
    tmp_path: Path, lib: Path, content: str
) -> None:
    out = tmp_path / "out"
    marker_path(out).parent.mkdir(parents=True)
    marker_path(out).write_text(content, encoding="utf-8")
    with pytest.raises(LibraryError, match="damaged"):
        resolve_library_root(lib, out)
    assert resolve_library_root(lib, out, override=lib).needs_write


def test_without_a_marker_a_folder_is_recorded_but_a_file_is_not(tmp_path: Path, lib: Path) -> None:
    out = tmp_path / "out"
    folder = resolve_library_root(lib, out)
    assert (folder.path, folder.needs_write) == (lib, True)
    single = resolve_library_root(lib / "Game" / "a.mp4", out)
    assert (single.path, single.needs_write) == (lib / "Game", False)
    assert not out.exists()  # resolving writes nothing


def test_marker_anchors_subfolders_and_files(tmp_path: Path, lib: Path) -> None:
    out = tmp_path / "out"
    write_marker(out, lib)
    for source in (lib, lib / "Game", lib / "Game" / "a.mp4"):
        found = resolve_library_root(source, out)
        assert (found.path, found.needs_write) == (lib, False)


def test_outside_the_root_names_the_root(tmp_path: Path, lib: Path) -> None:
    out = tmp_path / "out"
    write_marker(out, lib / "Game")
    with pytest.raises(LibraryError) as caught:
        resolve_library_root(lib, out)
    assert str(lib / "Game") in str(caught.value)
    assert "--library-root" in str(caught.value)


def test_override_replaces_the_record_and_must_contain_the_source(
    tmp_path: Path, lib: Path
) -> None:
    out = tmp_path / "out"
    write_marker(out, lib / "Game")
    found = resolve_library_root(lib, out, override=lib)
    assert (found.path, found.needs_write, found.replaces) == (lib, True, lib / "Game")
    with pytest.raises(LibraryError, match="outside"):
        resolve_library_root(lib, out, override=lib / "Game")
    with pytest.raises(LibraryError, match="existing folder"):
        resolve_library_root(lib, out, override=tmp_path / "nope")


def test_output_may_not_be_the_source_or_the_root(tmp_path: Path, lib: Path) -> None:
    with pytest.raises(LibraryError, match="different from the source"):
        resolve_library_root(lib, lib)
    with pytest.raises(LibraryError, match="different from the library root"):
        resolve_library_root(lib / "Game", lib, override=lib)
