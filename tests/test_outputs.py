"""Tests for clipdump.core.outputs: the clipdump tag and the no-overwrite commit."""

from __future__ import annotations

from pathlib import Path

import pytest

from clipdump.core.encoder import EncodeOptions, commit_output, encode
from clipdump.core.outputs import (
    OUTPUT_TAG,
    OutputExistsError,
    commit_new,
    is_clipdump_output,
    tag_args,
)
from clipdump.core.presets import Encoder, get_preset, skip_reason
from clipdump.core.probe import probe

FAST = EncodeOptions(get_preset("archive"), Encoder.CPU)


def test_tag_args_name_the_command() -> None:
    args = tag_args("trim")
    assert args[0] == "-metadata"
    assert args[1].startswith(f"{OUTPUT_TAG}=trim ")


@pytest.mark.slow
@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
def test_compress_output_is_tagged_and_then_skipped(
    clip_single_audio: Path, tmp_path: Path, suffix: str
) -> None:
    final = tmp_path / f"out{suffix}"
    result = encode(clip_single_audio, final, FAST)
    commit_output(result.partial, final, clip_single_audio)

    info = probe(final)
    assert is_clipdump_output(info)
    assert info.tags[OUTPUT_TAG].startswith("compress ")
    assert info.tags.get("title") == "clipdump fixture"  # the source's own tags still survive
    assert skip_reason(info, get_preset("quality")) == "already a clipdump output"


def test_untagged_source_is_not_a_clipdump_output(clip_single_audio: Path) -> None:
    assert not is_clipdump_output(probe(clip_single_audio))


def test_commit_new_renames(tmp_path: Path) -> None:
    partial, final = tmp_path / "a.mp4.partial", tmp_path / "a.mp4"
    partial.write_bytes(b"new")
    commit_new(partial, final)
    assert final.read_bytes() == b"new"
    assert not partial.exists()


def test_commit_new_never_overwrites(tmp_path: Path) -> None:
    partial, final = tmp_path / "a.mp4.partial", tmp_path / "a.mp4"
    partial.write_bytes(b"new")
    final.write_bytes(b"precious")
    with pytest.raises(OutputExistsError):
        commit_new(partial, final)
    assert final.read_bytes() == b"precious"
    assert partial.exists()  # the caller decides what to do with it
