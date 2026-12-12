# clipdump: decisions and roadmap

## Product direction

clipdump is a **supplemental storage tracker and visualizer** plus targeted **clip prep and
compression**. It is not a file mover. Typical uses:
- One-off or periodic cleanups of a large library (scan, estimate, selectively compress).
- On-demand single-clip work: trim, size-capped export (for example under 10 MB for Discord),
  and compilations of selected clips.
- Later: a GUI with storage visualization over the same core.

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
  `docs/v0.3-decisions.md`.
- **Size-capped exports, trims and compilations never delete sources.** They produce new files.

## v0.2: foundation (done, released as 0.2.0)

1. **(done) Real-clip calibration** on AMD ReLive Apex Legends recordings (120 fps H.264 VFR,
   60 fps HEVC). Found: QSV out-of-order frames on VFR sources; AMF values far too high-quality.
2. **(done) Fix what calibration exposes.** Open items below carry over to v0.3 or later:
   - (done) QSV + VFR: constant-rate conversion on QSV, verified against the converted count.
   - (done) Per-preset SSIM thresholds.
   - (done) QSV values: quality 25, balanced 26, archive 28.
   - (done) AMF values: quality 29, balanced 30, archive 32 (highest QP clearing each
     threshold on all three test sources; one set of values for every source codec).
   - (done) SSIM pairing fixed for MKV sources and sources whose video starts late.
   - Open: an MPEG-TS source with a start offset fails SSIM measurement on
     mid-file segments, and an MKV written with `-output_ts_offset` fails the duration check
     (its reported duration includes the offset). Both fail safe (output not kept).
   - Open: on machines with both AMF and QSV, QSV gives better SSIM per size on this content (QSV
     balanced 26 vs AMF QP 32 at the same size on the excerpt: 0.9665 vs 0.9614), but `auto`
     tries AMF first. Consider a config default for the encoder (see "Config file" below).
   - Done (v0.4): `estimated_ratio` calibrated on the test vaults for AMF (archive 0.52,
     balanced 0.70, quality 0.78); QSV results come out smaller than estimated. Balanced AMF
     and quality are scaled, not measured yet. 10-bit preservation: not seen in real clips yet.
3. **(done) `core/vault.py`:** stdlib `sqlite3`, schema versioned with `PRAGMA user_version`.
   Probe cache keyed by path + size + mtime_ns (raw ffprobe JSON, so parser fixes apply to
   cached entries), outcomes (compressed / larger / failed; skips are not logged), and per-game
   storage snapshots.
4. **(done) Vault wired into `batch.py`:** a "larger" result is remembered until the file or
   the *effective* settings change (hash of the real ffmpeg video args + audio mode, so
   calibration changes retry it) or `--retry-larger`. Resume never consults the vault. A
   vault error turns the vault off for that run; it never fails a file.
5. **(done) `clipdump stats`:** storage by game and over time (CLI precursor to the visualizer).
6. **(done) Docs, version 0.2.0, release tag `v0.2.0`.**

Vault location (decision): inside the output folder (`<out>/.clipdump/vault.db`) with a
`--vault` override, since it describes that library. Confirmed.

## v0.3: single-clip workflows (done, released as 0.3.0)

Every design decision is listed, with its reason, in `docs/v0.3-decisions.md`.

1. **(done) Output tag.** Every file clipdump writes carries a `clipdump=<command> <version>`
   container tag (MP4/MOV via `use_metadata_tags`); `compress` never re-encodes a tagged file.
2. **(done) `clipdump trim`:** lossless stream copy with the start snapped back to a keyframe
   (the range used is printed), or `--precise` HEVC re-encode for a frame-exact cut.
3. **(done) `clipdump export --max-size`:** budget = cap x 0.95 (was 0.97); audio 128/96/64k by budget;
   720p then 480p (60 fps max) when the bitrate is too low; refuses with the longest duration
   that fits; CPU two-pass or hardware capped VBR; two retries on overshoot; SSIM reported.
4. **(done) `clipdump compile`:** concat-demuxer copy when the clips match, else re-encode
   normalised to the first clip (a failed copy falls back to it); `--max-size` reuses export.
5. **(done) `replace` / `quarantine` / `purge` / `restore`,** per the safety rules above:
   asked every run (type `replace`), refused without a terminal, originals moved (same drive
   only) into `<library root>/.clipdump-quarantine` with a JSON manifest, retention off by
   default, purge needs the replacement to still exist, restore puts everything back.
6. **(done) Review changes:** export size margin 0.95; setting a retention period asks
   (type `purge`) before deleting anything it makes due at once; invariant 12 approved.
7. **(done) Human testing on real clips, version 0.3.0, release tag `v0.3.0`.**

Leftovers and ideas from v0.3:
- **Later: cross-drive `replace`** (output folder on another drive than the library): copy the
  output to `<name>.partial` on the library's drive, verify its hash against the output, then
  rename it into place after the original is quarantined; delete the output copy last.
- `compile --max-size` on mismatched clips: export straight from the inputs through one
  filter graph instead of re-encoding twice.
- Audio mix level: `amix` scales each track down; a smarter mix (or `--audio` choices) later.
- A trim/export/compile size or SSIM goal ("best quality under 10 MB") is a natural GUI feature.

## v0.4: desktop GUI (done, version 0.4.0; tag `v0.4.0` after human testing)

PySide6 app (`clipdump-gui`) over the unchanged core: Library (scan, per-game table and size
chart, file details), Compress (options, selection, preview, progress, cancel, summary), Clip
tools (QtMultimedia preview with marks; trim, size-capped export, compile), Quarantine (replace
behind the typed-word dialog, restore, retention, purge) and Stats (per-game table, history
chart). Core additions: a cancel token with Ctrl+C's guarantees, the confirmation callback,
`run_batch(only=...)`, a library overview. Decisions: `docs/v0.4-decisions.md`; run log:
`docs/v0.4-progress.md`.

Hardened after a critical review (`docs/v0.4-review.md`): outputs are committed without ever
overwriting, one run at a time per output folder, absolute paths everywhere, stricter purge,
and a test for every safety guard. The review's other findings are ranked in
`docs/v0.5-plan.md`.

Leftovers noticed in v0.4:
- (done) `plan_export` could plan a video bitrate far above the source's for a short clip (it
  spent the whole cap). The video bitrate is now capped at the source's.
- The preview player steps by one frame's duration (QMediaPlayer has no frame step), so on
  VFR sources a step can land between frames.

## v0.5: usability (built on branch `v0.5-ux`; version bump and tag after human testing)

Scope decided by the author after using v0.4 on the real library: make the app easy to
understand, and make output paths depend on the clip instead of on the folder that was picked.
Design: `docs/ux/` (proposal, design system, heuristic review, mockups in `docs/ux/after/`).
Decisions: `docs/v0.5-decisions.md`; run log: `docs/v0.5-progress.md`; sabotage table:
`docs/v0.5-review.md`; the finished app in pictures: `docs/ux/implemented/`.

1. **(done) Folder model.** Source folders with a kind (game folder or collection) in
   `<out>/.clipdump/sources.json`; a clip always goes to `<out>/<game>/<path inside the game>`
   (invariant 13); same-name game folders are flagged and named by the user; one quarantine per
   game folder; `clipdump sources`.
2. **(done) One-time update of old output folders** (`clipdump migrate`, or the app): confirmed,
   inside the output folder only, never overwrites, with a journal to finish or undo it.
3. **(done) New app:** one design system (light and dark, following Windows), first-start setup,
   pages Overview, Compress, Edit clips, Quarantine, Savings and Folders; several games at once;
   totals over all folders; pages refresh after every run.
4. Open: testing on real clips, then version 0.5.0 and the tag.

## v0.6: packaging and encoder choice (was the v0.5 plan)

Moved here unchanged from `docs/v0.5-plan.md`, which keeps its name because other documents
refer to it. Recommended scope:
1. Windows `.exe` with PyInstaller, with and without ffmpeg included.
2. Config file with the encoder order, and savings estimates per encoder.
3. Exact frame step on VFR clips from a table of real timestamps.
4. Scan uses the vault's probe cache.

Cross-drive `replace` comes after that and needs its own design review. The v0.4 review
leftovers are ranked in section 7 of the plan; v0.5 fixed M3 and L2 and eased M7.

Further candidates:
- Evaluate libmpv for the preview (exact frame stepping, every codec ffmpeg plays).
- Package as a Windows `.exe` (ffmpeg alongside or a clear "install ffmpeg" message).
- Possibly a GUI-only distribution for people who never use a terminal.

## Later / out of scope for now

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