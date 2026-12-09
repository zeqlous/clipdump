# clipdump: project context

Open-source (GPLv3) Windows tool that compresses, trims, and organizes large libraries of
gameplay clips. Author: zeqlous (SWE student; this is a learning project, so keep code
readable and explainable).

## Scope
- **v0.1 (done):** core library + CLI for batch HEVC compression with verification.
- **Later (do not block, do not build yet):** SQLite vault, PySide6 GUI, libmpv trim UI.
  See ROADMAP.md for decisions made in v0.1 and the v0.2 candidate list.
- All logic lives in the UI-free core (`clipdump.core`). `cli.py` is a thin client.

## Environment
- Windows 10/11, Python 3.12, venv at `.venv`, FFmpeg/ffprobe on PATH (tested with 9.1).
- Author's machine: Lenovo Yoga 7i, integrated Intel graphics. QSV works; NVENC/AMF are
  compiled into ffmpeg but fail the real test encode.
- Library: ~350 GB, 50+ games, clips mostly 1-10 min (some 45-60 min), 20-35 Mbps sources.

## Stack
Python 3.12, hatchling, src layout, Typer + Rich, pytest, ruff, pyright. Subprocess calls
to ffmpeg/ffprobe only (no ffmpeg wrappers). Ask before adding any dependency.

## Layout
```
src/clipdump/
  cli.py             Typer app: `scan`, `compress`; Rich tables and progress
  core/probe.py      ffprobe -> typed frozen dataclasses (parse is pure, run is a wrapper)
  core/presets.py    archive/balanced/quality, per-encoder ffmpeg flags, skip rule, estimate
  core/scan.py       find videos, game = top-level folder, output path mirroring
  core/analyze.py    probe a library + estimate savings (backs `scan`)
  core/hwdetect.py   list encoders, then real test-encode each hardware encoder
  core/encoder.py    build command, parse `-progress pipe:1`, run, .partial handling
  core/verify.py     duration, audio count, decode, frame count, 3-segment SSIM
  core/batch.py      per-file pipeline, resume, failure isolation, hooks for UIs
tests/               conftest.py generates fixture clips with ffmpeg (testsrc2 + sine)
```

## Invariants (do not break)
1. Sources are never modified or deleted.
2. Encodes write `<name>.partial`; only `commit_output` renames to the final name, and only
   after verification passed. So "final file exists" means "verified" (this is the resume check).
3. Failure or Ctrl+C removes the partial; one failed file never stops a batch.
4. An explicit `--encoder` is never silently downgraded; only `auto` falls back.
5. Output extension is always lowercase; non-MP4/MKV/MOV/M4V sources are written as `.mkv`.
6. Output is HEVC tagged `hvc1` (MP4/MOV), audio copied, metadata and chapters mapped,
   output mtime set to the source's.

## Commands
```powershell
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
ruff check . ; ruff format --check . ; pyright ; pytest
clipdump scan <path>
clipdump compress <path> --out <dir> --preset archive --dry-run
```
Run the ruff/pyright/pytest line before every commit.

## Known limits (v0.1)
- A file whose output is larger than the source is re-encoded on every run (no memory yet).
- Skipped files are not copied to the output folder.
- Subtitle/data streams dropped; only the first video stream is mapped; 10-bit sources are
  converted to 8-bit; VFR sources may need `-fps_mode passthrough` if frame checks fail.
- Savings estimates are rough and over-optimistic on tiny files (container overhead).
- Presets are starting values; tune against real clips (QSV balanced scored SSIM 0.996 on
  a synthetic clip).