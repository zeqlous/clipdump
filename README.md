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
| `--ssim-threshold` | Minimum quality score for an output to be kept | `0.95` |
| `--vault` | Vault file (see below) | `<out>\.clipdump\vault.db` |
| `--no-vault` | Run without the vault: no cache, no memory, no log | off |
| `--retry-larger` | Re-encode files whose output was not smaller last time | off |

`auto` picks the first hardware encoder that passes a real test encode (NVENC, then AMF, then
QSV) and falls back to the CPU (`libx265`). Asking for a specific encoder that doesn't work on
your machine is an error, not a silent fallback.

**Exit codes:** `0` success, `1` some files failed, `2` bad arguments or setup, `130` interrupted.

### The vault

`compress` keeps a small SQLite file with its output (`<out>\.clipdump\vault.db`). It:

- **caches probes**, so re-runs don't re-read every file;
- **remembers files whose output came out larger** than the source, and doesn't retry them
  unless the file changed (path, size or modified time), the effective settings changed
  (preset or its values, encoder, audio tracks), or you pass `--retry-larger`;
- **logs** every compressed, larger and failed file (with SSIM scores when measured), and takes
  a per-game storage snapshot at the end of each complete run over a folder.

The vault is only a cache and a log. Whether a file is done is always decided by its verified
output existing on disk, so deleting the vault is safe: the next run re-probes and retries the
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

| Preset | CPU (x265 CRF) | NVENC CQ | Skips HEVC/AV1 at or below | Use for |
| --- | --- | --- | --- | --- |
| `archive` | 28 | 30 | 8 Mbps | Smallest files; clips you rarely rewatch |
| `balanced` | 24 | 27 | 10 Mbps | Good quality, big saving |
| `quality` | 20 | 23 | 14 Mbps | Near-transparent, smaller saving |

AMF and QSV use equivalent quality values. These are starting points; tune them on your own
clips, since verification will tell you if a preset is too aggressive.

## How it keeps your clips safe

- Sources are only ever read. Output goes to a separate folder.
- Each file is encoded to `name.mp4.partial` and renamed to its final name **only after
  verification passes**. A final file therefore always means "verified".
- If the output isn't smaller than the source, it is discarded and the original kept (the
  vault remembers this, so it isn't re-encoded on every run).
- Ctrl+C stops ffmpeg, deletes the partial file, and prints a summary of what finished.
- Re-running the same command resumes: files whose verified output already exists are skipped.
- One failing file never stops the batch; failures are listed at the end.

### Verification

Cheap checks run first and stop at the first failure:

1. Output is readable.
2. Duration within 0.5 s of the source.
3. Audio track count matches what was requested.
4. A full decode pass with no errors.
5. Decoded frame count within 1 frame of the source.
6. SSIM on three 3-second segments (start, middle, end); the **worst** segment must reach the
   threshold.

## Limitations

- Moving or renaming a source file makes the vault forget it, so it is probed again and a
  "larger" file is retried once.
- **Use one `--out` per source folder.** Output paths are relative to the folder you compress,
  so a second folder (or a single game folder of a library) sharing an `--out` can write
  duplicates, or report a clip as "already done" because another clip has the same relative
  path. Check this before deleting any original.
- Skipped files are not copied to the output folder.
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