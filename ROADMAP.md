# clipdump: decisions and roadmap

## Product direction

clipdump is a **supplemental storage tracker and visualizer** plus targeted **clip prep and
compression**. It is not a file mover. Typical uses:
- One-off or periodic cleanups of a large library (scan, estimate, selectively compress).
- On-demand single-clip work: trim, size-capped export (for example under 10 MB for Discord),
  and compilations of selected clips.
- A desktop app with storage visualization over the same core (done, v0.4/0.5).

Distribution and licensing (GPL-3.0-only today; a possible paid or packaged build later) are
**deliberately deferred until the personal build is finished.** Revisit then, including the
x265 and Steam licensing questions.

## Decisions made in v0.1

**Architecture**
- All logic lives in the UI-free `clipdump.core`; `cli.py` is a thin client that passes
  callbacks (`BatchHooks`) and renders with Rich. A GUI can reuse the core unchanged.
- Every module that wraps a subprocess splits into a pure layer and a thin runner.
- `core/analyze.py` was added beyond the original layout so `scan` stays a renderer.

**Safety**
- Sources are only read. Encodes write `<name>.partial`; only `commit_output` renames, and
  only after verification passes.
- **Changed in v0.2:** resume was a plain existence check, which reported another source's
  output (or a stale one) as done. Output paths are now relative to a recorded library root,
  and an output is done only if its mtime_ns and duration match the source; otherwise it is a
  conflict that is never overwritten.
- Failure or Ctrl+C deletes the partial. ffmpeg runs in its own process group so Python alone
  handles Ctrl+C. One failed file never stops a batch.
- An explicit `--encoder` is never silently downgraded; only `auto` falls back to CPU.

**Encoding**
- HEVC with quality-based rate control (x265 CRF, NVENC `-rc vbr -cq` with `-b:v 0`, AMF CQP,
  QSV global_quality). MP4/MOV outputs are tagged `hvc1`. Audio is copied, never re-encoded.
- Output mirrors the full relative path under `--out`. Game = top-level folder under the scan
  root (**changed in v0.5:** see invariant 13). Extensions are lowercased; AVI/FLV/WebM/etc. become `.mkv`.
- Hardware detection is two-stage: parse `ffmpeg -encoders`, then run a real test encode.

**Verification**
- Cheapest checks first, stop at the first failure: probe, duration (0.5 s), audio track
  count, full decode with zero errors, frame count (within 1), then SSIM on 3 segments judged
  by the worst one. The threshold is per preset (archive 0.94, balanced 0.95, quality 0.96);
  `--ssim-threshold` overrides it. SSIM pairs frames by their real timestamps: each output
  frame with the nearest source frame (MKV's millisecond timestamps broke "latest at or
  before"), except constant-rate outputs, whose fill frames copy the latest source frame.
- On `hevc_qsv` only, a VFR source (average rate more than 0.1% below nominal, nominal 1-240
  fps, average at least half of it) is converted to its nominal rate. Reason: QSV with B-frames
  mis-orders frames next to gaps of 3+ dropped frames, which the decode check rightly fails;
  turning off B-frames instead costs 33-64% in size. The frame check then expects
  `(video end - file start) x rate`, still within 1.

## Safety rules for destructive features (decided, applies from v0.3)

Files are never deleted or replaced unless the user opts in. When they do:
- **Asked every time.** A confirmation prompt on every run that would replace originals,
  showing how many files and how much space. No config toggle, no default, no `--yes`.
  In the GUI (v0.4): a modal dialog with the file count, total size and space freed, whose
  button only enables once `replace` (or `purge`) is typed. Both clients go through the
  core's confirmation callback, which checks the word itself.
- **No terminal, no replace.** A run without an interactive terminal (script, scheduled task)
  refuses to replace anything, and to change the retention period.
- **Only after verification,** and only for outputs that passed every check and are recorded
  in the vault.
- **Quarantine, not deletion.** The original moves into an app-managed quarantine folder that
  mirrors the folder structure. The vault logs the swap so it can be audited and undone.
  The output keeps the source's mtime.
- **Timed purge, user-controlled.** The user sets a retention period in days. Until they set
  one, nothing is auto-deleted. Purge runs whenever a clipdump command other than `restore`
  works on the library (clipdump is not a background service) and prints what it removed. It
  first checks that the replacement is still good. `clipdump purge --dry-run` previews it.
- **Settled in v0.3:** quarantine lives inside the library root (same drive; other drives are
  refused); `scan` excludes it; `clipdump restore` puts originals back. Details in
  `docs/history/v0.3-decisions.md`.
- **Size-capped exports, trims and compilations never delete sources.** They produce new files.

## Done

| Version | What it added | Record |
| --- | --- | --- |
| 0.1 | Core and CLI: batch HEVC compression with verification | decisions above |
| 0.2.0 | SQLite vault, "larger" memory, `stats`, conflict rules, calibration on real clips (QSV VFR fix, per-preset SSIM, QSV/AMF values) | the decisions above |
| 0.3.0 | Trim, size-capped export, compilations, replace with quarantine | `docs/history/v0.3-*` |
| 0.4.0 | PySide6 app over the same core; hardening after a critical review | `docs/history/v0.4-*` |
| 0.5.0 | Usability: source folders (output paths depend on the clip), one-time update of old output folders, a redesigned app | `docs/history/v0.5-*`, `docs/ux/` |
| 0.5.1 | Polish: smooth preview, start screen that never scans unasked, quality hint for size caps, playback controls and timeline zoom, theme setting | `docs/v0.5.1-decisions.md`, `docs/product.md` |
| 0.6.0 | One library and a clear workflow: four numbered steps, several game folders as one game (merge and separate), Undo and "don't compress again", one play bar with a zoomable timeline | `docs/history/v0.6-progress.md`, `docs/ux/v0.6-proposal.md` |

Open leftovers from these versions (those not already under v0.8):
- MPEG-TS with a start offset fails SSIM measurement, and an MKV with `-output_ts_offset` fails
  the duration check. Both fail safe.
- Cross-drive `replace`: copy to `.partial` on the library's drive, verify its hash, rename into
  place after the original is quarantined, delete the output copy last.
- `compile --max-size` on mismatched clips: one filter graph instead of two encodes.
- Smarter audio mix than `amix` scaling each track down.
- The preview steps by one frame's duration, so on VFR clips a step can land between frames.
- Savings estimates: balanced AMF and QSV ratios are not measured yet.
- Undo has no Cancel button or progress bar in the app.

## Now: v0.7, two areas and a better opening

Design: `docs/ux/v0.7-proposal.md`; progress: `docs/v0.7-progress.md`. Three runs:
1. Desktop shortcuts, Storage optimization and Clip editing as two areas with a sidebar each, and
   one clear highlight for the open page (built).
2. Home (choose an area on every start) and reopening: last clip, window place, one window (built).
3. An app icon and a first Windows `.exe` with PyInstaller, for the author's own PCs (built). It uses
   the FFmpeg on PATH.

**Decided: clip editing stays in this app.** Two apps would need the same core (encoding, checks,
and the tag that keeps `compress` off edited clips) and two downloads, settings and releases. A
second exe from this repo stays possible: the editing page needs no library.

## Next: v0.8, encoder choice

The plan is `docs/v0.8-plan.md` (written for v0.5, moved three times). Recommended scope:
1. FFmpeg included in the `.exe` download, with its license files.
2. Config file with the encoder order, and savings estimates per encoder.
3. Exact frame step on VFR clips from a table of real timestamps.
4. Scan uses the vault's probe cache.

Cross-drive `replace` comes after that and needs its own design review. With one main output folder
(v0.6) it matters more: originals on any other drive cannot be replaced without it. The v0.4 review
leftovers are ranked in section 7 of the plan; v0.5 fixed M3 and L2 and eased M7.

Further candidates:
- Evaluate libmpv for the preview (exact frame stepping, every codec ffmpeg plays).
- Possibly a GUI-only distribution for people who never use a terminal.

## Later / out of scope for now

- Important-moment detection (a future idea, not planned): suggest the part of a long recording
  worth keeping, for example from loud moments in the audio or bursts of motion. It would only
  propose marks; the user decides.
- Folder watcher for the OBS output folder: opt-in only, with file-stability detection (size
  unchanged, file not locked) so it never touches a recording in progress. Needs the vault first.
- Parallel jobs (`--jobs`): benchmark single-stream throughput first; hardware encoders,
  disk I/O and thermals limit the gains.
- Keep subtitle/data streams and multiple video streams.
- Optional copy of skipped files into the output tree.
- Better savings estimate (container overhead on tiny files).
- NVENC hardware tests (QSV and AMF are tested on the author's desktop; NVENC never).
- Config file for default preset/encoder/threshold.
- Auto-update, packaging, Steam, and the licensing review.