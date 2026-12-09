# clipdump: v0.1 decisions and what's next

## Decisions made in v0.1

**Architecture**
- All logic lives in the UI-free `clipdump.core`; `cli.py` is a thin client that passes
  callbacks (`BatchHooks`) and renders with Rich. A GUI can reuse the core unchanged.
- Every module that wraps a subprocess splits into a pure layer (parse JSON, build a command,
  parse progress) and a thin runner, so most logic is unit-tested without ffmpeg.
- `core/analyze.py` was added beyond the original layout so `scan` could stay a renderer.

**Safety**
- Sources are only read. Encodes write `<name>.partial`; only `commit_output` renames, and
  only after verification passes. "Final file exists" therefore means "verified", which makes
  resume a plain existence check with no database.
- Failure or Ctrl+C deletes the partial. ffmpeg runs in its own process group so Python alone
  handles Ctrl+C. One failed file never stops a batch.
- An explicit `--encoder` is never silently downgraded; only `auto` falls back to CPU.

**Encoding**
- HEVC with quality-based rate control (x265 CRF, NVENC `-rc vbr -cq` with `-b:v 0`, AMF CQP,
  QSV global_quality). MP4/MOV outputs are tagged `hvc1`. Audio is copied, never re-encoded.
- Output mirrors the full relative path under `--out`. Game = top-level folder under the scan
  root. Extensions are lowercased; AVI/FLV/WebM/etc. become `.mkv`.
- Hardware detection is two-stage: parse `ffmpeg -encoders`, then run a real test encode.

**Verification**
- Cheapest checks first, stop at the first failure: probe, duration (0.5 s), audio track count,
  full decode with zero errors, frame count (within 1), then SSIM on 3 segments judged by the
  worst one (default threshold 0.95).
- The decode pass doubles as the exact output frame count. Source frame counts come from the
  container or a packet count, never a decode.

## v0.2 candidates

**Correctness and robustness**
- Remember "output was larger than source" so those files aren't retried every run
  (natural fit for the SQLite vault).
- Better savings estimate: account for container overhead on tiny files, or calibrate the
  per-preset ratios from real runs.
- VFR sources: add `-fps_mode passthrough` if real OBS clips fail the frame check.
- 10-bit/HDR sources: keep bit depth (`p010`/`main10`) instead of converting to 8-bit.
- Keep subtitle/data streams and multiple video streams where present.
- Optional copy of skipped files into the output tree so it is a complete library.
- Hardware-encoder tests on NVENC and AMF (only QSV has been tested on real hardware).
- Tune preset values against real clips using the SSIM data.

**Features (from the original plan)**
- SQLite vault: per-clip records, resume state, tags, search.
- PySide6 GUI over the same core.
- libmpv trim UI and lossless trimming.

**Housekeeping**
- Parallel encodes for CPU/hardware combos, `--jobs`.
- Config file for default preset/encoder/threshold.
- Release workflow and PyPI/winget packaging.