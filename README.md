# clipdump

Compress, verify, and organize large libraries of gameplay clips.

clipdump re-encodes your recordings to HEVC with quality-based rate control, **checks every
output before keeping it**, and never touches your originals unless you ask it to replace
them (and type `replace` to confirm, every time). It also trims clips, exports them under a
size cap (for Discord, say), and joins clips into compilations. It is built for big libraries
(hundreds of GB, dozens of games) and long clips: video is streamed through FFmpeg, never loaded
into memory.

> Status: v0.4.0 (core library, CLI and the desktop app `clipdump-gui`). v0.3.0 was the
> last tagged release; v0.4.0 is tagged once human testing on real clips is done.

## Requirements

- Windows 10/11
- Python 3.12+
- [FFmpeg](https://ffmpeg.org/download.html) with `ffmpeg` and `ffprobe` on your `PATH`
  (a build with `libx265`; hardware encoders are optional)

## Install

```powershell
git clone https://github.com/zeqlous/clipdump.git
cd clipdump
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
clipdump --version
```

For the desktop app as well, install the optional `gui` extra (it adds PySide6):

```powershell
pip install -e ".[gui]"
clipdump-gui            # or: python -m clipdump.gui
```

## The desktop app

The GUI does everything the CLI does, using the same core and the same safety rules; long work
runs in the background with a Cancel button (which stops ffmpeg and removes the unfinished
file, exactly like Ctrl+C). It remembers the last library, output folder, preset and encoder.

- **Library:** pick the library and output folders, scan, and see each game's files, size,
  estimated saving and how many are compressed, larger, failed or skipped, with a bar chart
  of size per game. Double-click a game for its files (codec, bitrate, size, status).
- **Compress:** preset, encoder (auto or any that passes a real test encode), audio, SSIM
  threshold, and which games or files. *Preview* shows the plan without writing anything;
  *Start* shows the current file's progress, speed and ETA, overall progress, and results as
  they come, then a summary with any failures.
- **Clip tools:** open a clip in a preview player (play/pause, scrub, frame step, in/out
  marks with the buttons or the `I`/`O` keys; `Space` plays, arrow keys or `,`/`.` step,
  Shift for a second). Trim losslessly (it shows the keyframe the cut will really start on)
  or precisely; export under a size cap (Discord 10 MB, 8 MB, 25 MB or custom) with the plan
  (resolution, frame rate, bitrates) shown before you start; or compile several clips
  (add, reorder, remove). Outputs are always new files.
- **Quarantine:** find originals that can be replaced by their verified outputs, replace them
  (a dialog shows the count, total size and space freed, and the button only enables once you
  type `replace`), see what is held and when it would be deleted, restore selected or all,
  set the retention period (typing `purge` if that makes originals due at once), and purge.
- **Stats:** per-game storage and a history chart of library size and potential saving, from
  the vault.

## Usage

### Scan a library (read-only)

```powershell
clipdump scan D:\Clips
clipdump scan D:\Clips --preset archive --summary
```

Shows every video with its size, codec, video bitrate, and an estimated saving, grouped by
game, plus a per-game summary. Files already efficient (HEVC/AV1 at a low bitrate) and files
clipdump made itself are marked as skipped. Estimates are rough; the real result depends on the content.

A clip's **game** is the top-level folder under the path you scan, so `D:\Clips\Elden Ring\2024-01\boss.mp4`
belongs to `Elden Ring`. To treat the folders inside a parent folder as games, scan that
parent folder instead.

### Compress

```powershell
clipdump compress D:\Clips --out E:\Compressed --dry-run      # preview the plan
clipdump compress D:\Clips --out E:\Compressed                # do it
clipdump compress D:\Clips --out E:\Compressed --preset archive --encoder qsv
```

| Option | Meaning | Default |
| --- | --- | --- |
| `--out`, `-o` | Output folder (mirrors the source folder structure). Required. | |
| `--preset`, `-p` | `archive`, `balanced`, or `quality` | `balanced` |
| `--encoder`, `-e` | `auto`, `nvenc`, `amf`, `qsv`, or `cpu` | `auto` |
| `--keep-audio-tracks` | `all` or `first` | `all` |
| `--dry-run` | Show the plan and estimated savings; write nothing | off |
| `--ssim-threshold` | Minimum quality score for an output to be kept | the preset's (see below) |
| `--vault` | Vault file (see below) | `<out>\.clipdump\vault.db` |
| `--no-vault` | Run without the vault: no cache, no memory, no log | off |
| `--retry-larger` | Re-encode files whose output was not smaller last time | off |
| `--library-root` | Folder that output paths are measured from (see below) | first folder compressed into `--out` |

`auto` picks the first hardware encoder that passes a real test encode (NVENC, then AMF, then
QSV) and falls back to the CPU (`libx265`). Asking for a specific encoder that doesn't work on
your machine is an error, not a silent fallback.

**Exit codes:** `0` success, `1` some files failed or conflicted, `2` bad arguments or setup, `130` interrupted.

### The library root

Outputs mirror each clip's path relative to the **library root**. The first folder you
compress into an `--out` is recorded as that root (in `<out>\.clipdump\library-root`), so
later compressing one game folder resumes `<out>\Game One\clip.mp4` instead of writing a
second copy at `<out>\clip.mp4`.

- A path outside the root is an error that names the root. Use another `--out`, or pass
  `--library-root` to change it.
- **Make the first run on your whole library.** This also applies to an output folder made by
  v0.1, or after deleting `.clipdump`: pass `--library-root` if you start with a subfolder.
- A single-file run never records a root.
- Changing the root doesn't move outputs already made.

### The vault

`compress` keeps a small SQLite file with its output (`<out>\.clipdump\vault.db`). It:

- **caches probes**, so re-runs don't re-read every file;
- **remembers files whose output came out larger** than the source, and doesn't retry them
  unless the file changed (path, size or modified time), the effective settings changed
  (preset or its values, encoder, audio tracks), or you pass `--retry-larger`;
- **logs** every compressed, larger and failed file (with SSIM scores when measured), and takes
  a per-game storage snapshot at the end of each complete run over the whole library.

The vault is only a cache and a log. Whether a file is done is always decided by its verified
output on disk (see below), so deleting the vault is safe: the next run re-probes and retries the
"larger" files once, but the history shown by `stats` is lost. Dry runs read the vault and
never create or change it.

### Stats

```powershell
clipdump stats --out E:\Compressed                  # storage by game and over time
clipdump stats --out E:\Compressed --game valorant  # one game
clipdump stats --vault E:\Compressed\.clipdump\vault.db --history 0
```

| Option | Meaning | Default |
| --- | --- | --- |
| `--out`, `-o` | Output folder of earlier `compress` runs | |
| `--vault` | Vault file, instead of `--out` | |
| `--game`, `-g` | Only this game (case-insensitive) | all |
| `--history` | Snapshots to list over time; `0` hides the table | `10` |

"Potential saving" is what replacing the compressed originals would free. Originals are kept
until you run `clipdump replace` (see below).

### Trim

```powershell
clipdump trim D:\Clips\Apex\match.mp4 --start 1:02.5 --end 1:30 --out D:\Share\clutch.mp4
clipdump trim D:\Clips\Apex\match.mp4 --start 62.5 --end 90 --out clutch.mkv --precise
```

Cuts a time range into a **new** file; the clip itself is never changed. Times are seconds
(`62.5`) or `[h:]mm:ss(.ms)` (`1:02.500`).

- **Default: lossless.** The video and audio are copied, not re-encoded, so it is instant and
  loses nothing. A copy can only start on a keyframe, so the start moves back to the keyframe
  at or before it, and clipdump prints the range it actually used.
- **`--precise`** re-encodes (HEVC, with `--preset` and `--encoder` as in `compress`) for a
  frame-exact cut.

The output keeps every audio track; chapters are dropped.

### Export under a size cap

```powershell
clipdump export match.mp4 --max-size 10MB --out share.mp4                   # Discord's limit
clipdump export match.mp4 --max-size 10MB --out share.mp4 --start 1:00 --end 1:40
clipdump export match.mp4 --max-size 25MB --out share.mp4 --codec hevc --encoder qsv
```

| Option | Meaning | Default |
| --- | --- | --- |
| `--max-size` | Size cap: `MB`/`KB`/`GB` are powers of 1000, `MiB`/`KiB`/`GiB` of 1024. Required. | |
| `--out`, `-o` | New file to write (`.mp4`, `.mkv`, `.mov`, `.m4v`). Never overwritten. Required. | |
| `--start`, `--end` | Export only this range | the whole clip |
| `--codec` | `h264` (plays everywhere) or `hevc` (smaller for the same quality) | `h264` |
| `--encoder`, `-e` | `cpu` (two-pass, hits the size most accurately), `auto`, `nvenc`, `amf`, `qsv` | `cpu` |
| `--audio` | `mix` all tracks into one stereo track, or keep only the `first` | `mix` |

How the size is hit: 95% of the cap is the budget (the rest covers container overhead and
encoder rate-control error). Audio gets
128 kbps (96 or 64 when the budget is tight); video gets the rest, but never more than the
source's own video bitrate (a short clip then comes out smaller than the cap). If that is too little for
the clip's resolution, the export steps down to 720p, then 480p (60 fps at most once
downscaled), and prints what it changed. If even 480p cannot fit, it refuses up front and tells
you the longest duration that would. If an output still comes out over the cap, it is retried
up to twice at a lower bitrate; nothing over the cap is ever kept.

Each export is verified (decodes cleanly, right length, at or under the cap) and its SSIM
against the source is printed for information, not as a pass/fail bar.

### Compile clips

```powershell
clipdump compile a.mp4 b.mp4 c.mp4 --out best-of.mp4
clipdump compile a.mp4 b.mp4 --out best-of.mp4 --max-size 10MB
```

Joins clips, in the order given, into a new file.

- When every clip has the same codec, resolution, frame rate, pixel format and audio tracks
  (typical for clips from one recorder), they are joined **losslessly**.
- Otherwise every clip is re-encoded to match the first one (other sizes are letterboxed, not
  stretched) using `--preset` and `--encoder` as in `compress`. If a lossless join fails
  verification, clipdump re-encodes instead and says so.
- `--max-size` (with `--codec` and `--audio`) then exports the result under a cap, exactly
  like `export`. `--encoder` defaults to `auto` for re-encoding and `cpu` for that export.

**Exit codes for trim, export and compile:** `0` success, `1` the output failed (nothing was
kept), `2` bad arguments or the output file already exists (nothing was written), `130`
interrupted (the partial file was removed).

### Replace originals (opt-in, with quarantine)

Once `compress` has made verified outputs, you can swap them in for your originals to
actually free the space:

```powershell
clipdump replace --out E:\Compressed            # shows the plan, then asks
clipdump quarantine --out E:\Compressed         # what is held, and the retention period
clipdump quarantine --out E:\Compressed --retention-days 30
clipdump purge --out E:\Compressed --dry-run    # what a purge would delete
clipdump restore --out E:\Compressed --all      # undo every replacement
clipdump restore --out E:\Compressed D:\Clips\Apex\match.mp4
```

- **`replace` asks every time.** It lists how many originals can be replaced, their size and
  the space that will be freed, then waits for you to type the word `replace`. There is no
  flag, setting or environment variable that skips this, and without an interactive terminal
  (a script or scheduled task) it refuses and changes nothing. The GUI asks the same way, in
  a dialog whose button stays disabled until `replace` is typed.
- **Only verified outputs qualify:** files `compress` recorded in the vault whose original
  still has the exact size and modified time it had then, and whose output still has the
  original's modified time, a duration within 0.5 s, and a smaller size.
- **Nothing is deleted.** Each original *moves* into `<library root>\.clipdump-quarantine\`
  (same folders below it), and the output moves into its place, keeping the original's
  modified time. If the extension changed (`.avi` -> `.mkv`), the new file gets the new one.
  Both moves are renames on the same drive: if the output folder or the quarantine is on
  another drive, the file is not offered (a copy could be cut off midway). If the second move
  fails, the first is undone.
- **Retention is yours to set, and off by default.** With it off, quarantined originals are
  kept forever. With `--retention-days N`, any `compress`, `replace`, `quarantine` or `purge`
  run deletes originals that have been in quarantine longer than N days, and lists each one
  (`restore` never does). An original is only deleted if its replacement is still good: the
  size it had when it was put in place, the original's modified time, a duration within 0.5 s
  of the original's, and clipdump's tag. Otherwise it is kept and listed with the reason.
  `--retention-days off` turns it off again.
- **Setting a period never deletes silently.** If the new period makes some originals due at
  once, `quarantine --retention-days N` lists them and deletes them only if you type `purge`.
  Any other answer (or Cancel in the app) changes nothing: the previous period stays and
  nothing is deleted. Without an interactive terminal (a script or scheduled task) the period
  cannot be changed at all. `scan`, `stats` and dry runs never delete.
- **`restore`** moves each replacement back into the output folder (never over an existing
  file) and the original back to where it was.
- The quarantine folder holds `manifest.json`, the record of every move. With the files
  themselves, it is the source of truth; the vault only logs the moves. `scan` and
  `compress` never look inside the quarantine, and `compress` never re-encodes a replaced file.

### Presets

| Preset | CPU (x265 CRF) | NVENC CQ | QSV quality | AMF QP | Skips HEVC/AV1 at or below | Min SSIM | Use for |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `archive` | 28 | 30 | 28 | 32 | 8 Mbps | 0.94 | Smallest files; clips you rarely rewatch |
| `balanced` | 24 | 27 | 26 | 30 | 10 Mbps | 0.95 | Good quality, big saving |
| `quality` | 20 | 23 | 25 | 29 | 14 Mbps | 0.96 | Near-transparent, smaller saving |

QSV and AMF values are calibrated on real 120 fps Apex Legends recordings; CPU and NVENC values
are starting points. Verification tells you if a preset is too aggressive. If you have both
encoders, prefer QSV (`--encoder qsv`): on that footage it gave smaller files than AMF at the
same quality. **Min SSIM** is the
verification bar for that preset (smaller presets accept a little more loss);
`--ssim-threshold` overrides it for one run.

High-motion, high-frame-rate footage (120 fps shooters, for example) scores lower than calm
footage at the same file size: on real Apex Legends clips, QSV `balanced` scored about 0.96–0.97.

## How it keeps your clips safe

- Sources are only ever read. Output goes to a separate folder.
- Each file is encoded to `name.mp4.partial` and renamed to its final name **only after
  verification passes**, and never over an existing file.
- Only one run at a time can work on an output folder, from the command line or the app. A
  second one stops with a message naming the first, and changes nothing. Dry runs, `scan` and
  `stats` only read, so they always work. If a run crashes or is killed, the next one just
  starts; there is no lock file to delete.
- If the output isn't smaller than the source, it is discarded and the original kept (the
  vault remembers this, so it isn't re-encoded on every run).
- Ctrl+C (or Cancel in the GUI) stops ffmpeg, deletes the partial file, and reports what
  finished.
- Re-running the same command resumes. An existing output counts as done only if it has the
  source's modified time (exact; within 2 s on FAT/exFAT drives) and its duration is within
  0.5 s. Anything else is reported as a **conflict** and left untouched: move or delete that
  file to compress the clip again. Outputs made by v0.1 pass this check.
- One failing file never stops the batch; failures are listed at the end.
- Every file clipdump writes (compress, trim, export, compile) is tagged as a clipdump output
  (a `clipdump` metadata tag, in MP4 and MKV alike), and `compress` never re-encodes a tagged
  file.
- `trim`, `export` and `compile` follow the same pattern: write `name.partial`, verify, then
  rename to a name that must not already exist. Their inputs are only read.

### Verification

Cheap checks run first and stop at the first failure:

1. Output is readable.
2. Duration within 0.5 s of the source.
3. Audio track count matches what was requested.
4. A full decode pass with no errors. Frames that decode with out-of-order timestamps fail
   here, with a plain-English explanation.
5. Decoded frame count within 1 frame of the source (or of the constant-rate count, see below).
6. SSIM on three 3-second segments (start, middle, end); the **worst** segment must reach the
   preset's threshold.

**Variable-frame-rate sources on QSV.** Recorders such as AMD ReLive drop frames under load,
which makes a clip variable frame rate (VFR). Next to a gap of 3 or more dropped frames,
`hevc_qsv` stamps two neighbouring frames in the wrong order, and verification rejects the
output. So on QSV only, a VFR source is converted to its nominal frame rate: gaps are filled
with repeats of the previous frame, which is what a player shows anyway. File size stays about
the same, and the frame check then expects the converted count. Other encoders keep the
source's timing.

## Limitations

- Moving or renaming a source file makes the vault forget it, so it is probed again and a
  "larger" file is retried once.
- Two different clips with identical modified times and durations would look alike to the
  resume check. Use one `--out` per library.
- Changing a clip's modified time (or, on FAT32, a daylight-saving change) turns its existing
  output into a conflict.
- Compressing only part of a library takes no `stats` snapshot.
- Skipped files are not copied to the output folder.
- MPEG-TS sources with a start offset, and MKVs written with a timestamp offset, currently
  fail verification (the output is not kept; the source is untouched).
- Subtitle and data streams are dropped, only the first video stream is kept, and 10-bit
  sources are converted to 8-bit.
- `replace` needs the output folder on the same drive as the library.
- `compile --max-size` on clips that don't match encodes twice (re-encode, then export), which
  is slow on long 1080p120 footage.
- Exported audio is mixed with each track scaled down, so a mix of two tracks is quieter than
  either alone.

## Development

```powershell
pip install -e ".[dev]"
ruff check . ; ruff format --check . ; pyright ; pytest
```

Tests generate their own tiny clips with FFmpeg, so nothing large is stored in the repo.
Tests that need a hardware encoder skip themselves when none works. GUI tests use pytest-qt
and run without a screen (`QT_QPA_PLATFORM=offscreen`, set by `tests/conftest.py`).

## License

GPL-3.0-only. See [LICENSE](LICENSE).