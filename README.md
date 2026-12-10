# clipdump

Compress, verify, and organize large libraries of gameplay clips.

clipdump re-encodes your recordings to HEVC with quality-based rate control, **checks every
output before keeping it**, and never touches your originals. It is built for big libraries
(hundreds of GB, dozens of games) and long clips: video is streamed through FFmpeg, never loaded
into memory.

> Status: v0.2 in progress. Core library and CLI only. A GUI and a trim editor are planned.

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

## Usage

### Scan a library (read-only)

```powershell
clipdump scan D:\Clips
clipdump scan D:\Clips --preset archive --summary
```

Shows every video with its size, codec, video bitrate, and an estimated saving, grouped by
game, plus a per-game summary. Files already efficient (HEVC/AV1 at a low bitrate) are marked
as skipped. Estimates are rough; the real result depends on the content.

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

"Potential saving" is what replacing the compressed originals would free. Originals are kept,
so that space is not freed yet.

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
- If the output isn't smaller than the source, it is discarded and the original kept (the
  vault remembers this, so it isn't re-encoded on every run).
- Ctrl+C stops ffmpeg, deletes the partial file, and prints a summary of what finished.
- Re-running the same command resumes. An existing output counts as done only if it has the
  source's modified time (exact; within 2 s on FAT/exFAT drives) and its duration is within
  0.5 s. Anything else is reported as a **conflict** and left untouched: move or delete that
  file to compress the clip again. Outputs made by v0.1 pass this check.
- One failing file never stops the batch; failures are listed at the end.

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

## Development

```powershell
pip install -e ".[dev]"
ruff check . ; ruff format --check . ; pyright ; pytest
```

Tests generate their own tiny clips with FFmpeg, so nothing large is stored in the repo.
Tests that need a hardware encoder skip themselves when none works.

## License

GPL-3.0-only. See [LICENSE](LICENSE).