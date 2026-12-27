# clipdump

Make a large library of gameplay clips smaller, without risking a single one.

clipdump is a Windows app (and a command line tool) that compresses your recordings to HEVC and
**checks every copy against its original before keeping it**. Your originals are never touched,
unless you ask clipdump to replace them and type `replace` to confirm, every time. It also cuts
clips, makes them small enough to share (10 MB for Discord, say), and joins several into one. It is
built for big libraries: hundreds of GB, dozens of games, recordings of an hour.

> Version 0.6.0. Windows only. NVIDIA encoding has never been tested on real hardware.

## The app

The app opens on **Home**, with its two areas to choose from. A button at the bottom of the sidebar
switches between them, and work that is running goes on when you switch. Under *Settings* you can let
the app open on one of them instead.

**Storage optimization** makes a whole library smaller. The sidebar shows the four steps a library
goes through, each with where it stands.

| Page | What it is for |
| --- | --- |
| **Summary** | Continue where you left off: the next step with its button, the four steps, what was saved, and where your library is. |
| **1 Add clips** | Say where your recordings are. The first time also: where the compressed copies go, with a suggestion and the room they need. *Manage folders* opens your game folders and collections, merging and separating games, and the output folder (*Change...* switches to another one, also to one used before). |
| **2 Review library** | Every game with its size, how much is compressed and what can still be saved, and anything that needs a look: games that look like one (*Check matches...*) and clips that are left alone (*See which*). Click rows to select games, then *Compress 3 games*. Open a game (double click or Enter) to see its clips; tick one and press *Edit this clip* to cut it. |
| **3 Compress** | The chosen games, how much each quality would save, and *Start compressing*. *Preview* shows the plan without writing anything. *Cancel* keeps finished copies and removes the unfinished one. |
| **4 Free up space** | Optional. Swap originals for their compressed copies, game by game. Originals are set aside in quarantine first; get them back with *Restore*, or let clipdump delete them after a number of days you choose. |
| **Savings** | What you saved, what is already free on your disk, and what you can still save: per game, per run and over time. |

**Clip editing** works on single clips. It needs no folders and no scan. Drop a clip on the window or on
the desktop shortcut to open it (several at once go to *Join clips*). *Continue* on Home brings back
the last clip with its marks.

| Page | What it is for |
| --- | --- |
| **Cut or share** | Cut a clip (without quality loss, or at the exact frame) or make it small enough to share. Drag the two ends of the timeline to the part to keep, or play to a moment and press *Start here* or *End here* (`I`, `O`). *Play part* plays only that. Point at anything to read what it does. The magnifier buttons or the mouse wheel on the timeline zoom (`Shift`+wheel moves sideways); a strip below then shows the whole clip. *All keys* lists every action and its key. When sharing, it says how good the clip will look at the size limit. |
| **Join clips** | Put several clips together, in the order you choose. |

Both always make a new file. They have a quality and an encoder of their own, apart from the ones
for the library. **Settings** (what the app opens on, and the theme) is in both areas.

Opening the app twice brings the open window forward. Closing it while something runs asks first.

Wherever clips or games are ticked (steps 2, 3 and 4), a row under the list offers *Undo
compressing...* and *Don't compress again* (and *Allow compressing* to take that back). Undo shows
every file and size and asks once; see [Undo compressing](#undo-compressing).

The app has the same core and the same safety rules as
the command line, and both can work on the same output folder (not at the same moment).

## Install

You need Windows 10 or 11, Python 3.12 or newer, and
[FFmpeg](https://ffmpeg.org/download.html) with `ffmpeg` and `ffprobe` on your `PATH` (a build with
`libx265`; encoders of your graphics card are used if they work).

```powershell
git clone https://github.com/zeqlous/clipdump.git
cd clipdump
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[gui]"
clipdump-gui            # the app
clipdump --version      # the command line tool
```

Without the app (no PySide6): `pip install -e .`

To open the app with a double-click, run `.\tools\make-shortcut.ps1` once. It puts two shortcuts on
your desktop: **clipdump**, and **clipdump (test)**, which has settings of its own, for trying things
out without opening your real library (`clipdump-gui --profile test`).

### As an exe, without Python

```powershell
pip install -e ".[build]"
.\tools\build-exe.ps1
```

This makes `dist\clipdump\clipdump.exe` in about half a minute, and the app then checks itself without
opening a window. Copy the whole `dist\clipdump` folder to use it on another PC: the exe does not work
without the files beside it. That PC needs no Python, but it needs FFmpeg on its `PATH`. The exe and the
installed app share their settings and count as one app, so only one of them is open at a time.

The exe has only the app, not the command line. There is no download yet: license texts and a bundled
FFmpeg come first (see [ROADMAP.md](ROADMAP.md)).

## First start

Choose **Storage optimization** on Home. The app never scans by itself. The first time, **Add clips** asks two
things:

1. **Where are your clips?** Pick the folder your recorder saves to. clipdump looks inside and says
   what it found: a *game folder* or a *collection*. If it is not sure, it asks.
2. **Your library:** where the compressed copies go. clipdump suggests `clipdump` in your Videos
   folder, or at the top of the drive your clips are on, and shows the free space next to what the
   copies need. *Change...* picks another folder.

*Scan my clips* then shows where everything stands.

### Game folders and collections

| | What it is | Example |
| --- | --- | --- |
| **Game folder** | One game. Its clips are inside, also in subfolders. | `D:\Captures\Rocket League` |
| **Collection** | A folder of game folders. Each folder inside is its own game. | `D:\Captures` |

You can add as many of both as you like, in any order. **Every game has one folder in the output
folder, and it does not matter how you added the game:**

| Clip | Compressed copy |
| --- | --- |
| `D:\Captures\Rocket League\clip.mp4` | `D:\Compressed\Rocket League\clip.mp4` |
| `D:\Captures\Rocket League\2026\win.mp4` | `D:\Compressed\Rocket League\2026\win.mp4` |

So you can start with only `Rocket League`, add all of `Captures` later, and nothing is compressed
twice. If two folders have exactly the same name (say, a `Minecraft` folder on an old drive), they
are one game, and their copies go into one folder. To keep them apart, give one of them another
name, for example `Minecraft (Old recordings)`. This only names the folder inside the output folder;
your recordings keep their names.

If both folders have a clip at the same place (`Minecraft\2025\clip.mp4`), clipdump never mixes them
up: a finished copy stays with the clip it was made from, and the other clip is reported as a
conflict until you rename it or give its folder another name.

### Coming from version 0.4 or older?

Older versions arranged the output folder by the first folder you compressed. The app offers to
update it once: it shows every compressed copy that would move, and moves them after you agree, only
inside the output folder. Nothing is compressed again, overwritten or deleted, and an interrupted
update can be finished or undone. Until then you can look around and restore originals, but not
compress or replace. The same on the command line: `clipdump migrate --out <dir>`.

### Going back to 0.5

Version 0.6 writes the list of your folders (`sources.json`) in a new format that 0.5 refuses. Before
it does so for the first time, it keeps the old file as `sources.v2.json`. To go back:

1. In 0.6, separate the games you merged (`clipdump sources separate`), so their copies move
   back to their old folders. Finish or undo any interrupted move. Close clipdump.
2. In `<output folder>\.clipdump`, rename `sources.json` to `sources.v3.json` and copy
   `sources.v2.json` to `sources.json`.
3. Install 0.5. **Check the number of days for deleting held originals before you compress or replace
   anything:** the old file brings back the setting from before the update.

The list is then as it was before the update, so folders you added and names you changed since have
to be entered again. No clip or copy is lost: a copy that 0.5 does not find at its place stays where
it is, and the clip only counts as not compressed.

## The command line

### Source folders

`compress` adds a new folder to the output folder's list by itself, with the kind it detects. To see
or change the list:

```powershell
clipdump sources --out E:\Compressed
clipdump sources add D:\Captures --out E:\Compressed --as collection
clipdump sources add "D:\Old\Minecraft" --out E:\Compressed --as game --name "Minecraft (old)"
clipdump sources remove D:\Captures --out E:\Compressed     # deletes no clip and no copy
```

Game folders with exactly the same name are one game and share one folder in the output folder. Other
names can be put together, and taken apart again:

```powershell
clipdump sources merge "D:\Captures\Valheim" "D:\Old\Valheim modded" --name Valheim --out E:\Compressed --dry-run
clipdump sources merge "D:\Captures\Valheim" "D:\Old\Valheim modded" --name Valheim --out E:\Compressed
clipdump sources separate "D:\Old\Valheim modded" --out E:\Compressed
```

Both show which compressed copies move (only inside the output folder, never over another file) and
ask first; `--dry-run` only shows it. `clipdump sources` suggests games that look like one
(less certain ones under "Maybe"), with the command to merge them. If two
folders of a game have a different clip at the same path inside, the one with the finished copy keeps
it and the other is not compressed until you rename it or separate the folders.

### Scan a library (read-only)

```powershell
clipdump scan D:\Clips
clipdump scan D:\Clips --preset archive --summary
```

Lists every video with its size, codec, bitrate and estimated saving, by game. Files that are
already efficient (HEVC/AV1 at a low bitrate) or that clipdump made are marked as skipped.
Estimates are rough; the real result depends on the content.

### Compress

```powershell
clipdump compress D:\Clips --out E:\Compressed --dry-run      # preview the plan
clipdump compress D:\Clips --out E:\Compressed                # do it
clipdump compress --out E:\Compressed                         # every folder on the list
clipdump compress "D:\Clips\Hades" --out E:\Compressed --preset archive --encoder qsv
```

| Option | Meaning | Default |
| --- | --- | --- |
| `--out`, `-o` | Output folder; every game gets its own folder in it. Required. | |
| `--as` | What a new folder is: `game` or `collection` | detected; asked if not clear |
| `--preset`, `-p` | `archive`, `balanced`, or `quality` | `balanced` |
| `--encoder`, `-e` | `auto`, `nvenc`, `amf`, `qsv`, or `cpu` | `auto` |
| `--keep-audio-tracks` | `all` or `first` | `all` |
| `--dry-run` | Show the plan and estimated savings; write nothing | off |
| `--ssim-threshold` | Minimum quality score for an output to be kept | the preset's (see below) |
| `--vault` | Vault file (see below) | `<out>\.clipdump\vault.db` |
| `--no-vault` | Run without the vault: no cache, no memory, no log | off |
| `--retry-larger` | Re-encode files whose output was not smaller last time | off |

`auto` picks the first hardware encoder that passes a real test encode (NVENC, then AMF, then
QSV) and falls back to the CPU (`libx265`). Asking for a specific encoder that doesn't work on
your machine is an error, not a silent fallback.

**Exit codes:** `0` success, `1` some files failed or conflicted, `2` bad arguments or setup, `130` interrupted.

### The vault and stats

`compress` keeps a small SQLite file with its output (`<out>\.clipdump\vault.db`). It caches
probes, remembers files whose copy came out larger than the source (retried when the file or the
settings change, or with `--retry-larger`), and logs every run for `stats`. It is only a cache and
a log: whether a file is done is always decided by the copy on disk, so deleting it is safe, but
the history is lost.

```powershell
clipdump stats --out E:\Compressed                  # storage by game and over time
clipdump stats --out E:\Compressed --game valorant  # one game; see --help for more
```

### Trim

```powershell
clipdump trim D:\Clips\Valorant\match.mp4 --start 1:02.5 --end 1:30 --out D:\Share\clutch.mp4
clipdump trim D:\Clips\Valorant\match.mp4 --start 62.5 --end 90 --out clutch.mkv --precise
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

`MB` is a power of 1000, `MiB` of 1024. The default is H.264 on the processor (it hits the size
most accurately) with all sound tracks mixed into one; `--codec hevc`, `--encoder` and
`--audio first` change that. When the size is too small for the clip's resolution, the export steps
down to 720p, then 480p, and says so; if even that cannot fit, it refuses and names the longest
length that would. Nothing over the cap is ever kept.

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
clipdump replace --out E:\Compressed --game "Rocket League" --game Valorant   # all their folders
clipdump quarantine --out E:\Compressed         # what is held, and the retention period
clipdump quarantine --out E:\Compressed --retention-days 30
clipdump purge --out E:\Compressed --dry-run    # what a purge would delete
clipdump restore --out E:\Compressed --all      # undo every replacement
clipdump restore --out E:\Compressed D:\Clips\Valorant\match.mp4
```

- **`replace` asks every time.** It lists how many originals can be replaced, their size and
  the space that will be freed, then waits for you to type the word `replace`. There is no
  flag, setting or environment variable that skips this, and without an interactive terminal
  (a script or scheduled task) it refuses and changes nothing. The GUI asks the same way, in
  a dialog whose button stays disabled until `replace` is typed.
- **Only verified outputs qualify:** files `compress` recorded in the vault whose original
  still has the exact size and modified time it had then, and whose output still has the
  original's modified time, a duration within 0.5 s, and a smaller size.
- **Nothing is deleted.** Each original *moves* into the `.clipdump-quarantine` folder of its own
  game folder (same folders below it), and the output moves into its place, keeping the original's
  modified time. If the extension changed (`.avi` -> `.mkv`), the new file gets the new one.
  Both moves are renames on the same drive: if the output folder or the quarantine is on
  another drive, the file is not offered (a copy could be cut off midway). If the second move
  fails, the first is undone.
- **A restore never overwrites.** If you merged games after replacing, the compressed copy of another
  clip can be where this clip's copy has to go. Then the original stays in quarantine, and the
  message names that clip and the `sources separate` command that makes room.
- **Retention is yours to set, and off by default.** With it off, quarantined originals are
  kept forever. With `--retention-days N`, any `compress`, `replace`, `quarantine` or `purge`
  run deletes originals that have been in quarantine longer than N days, and lists each one
  (`restore` never does). An original is only deleted if its replacement is still good: the
  size it had when it was put in place, the original's modified time, a duration within 0.5 s
  of the original's, and clipdump's tag. Otherwise it is kept and listed with the reason.
  `--retention-days off` turns it off again. The period belongs to one output folder: originals
  replaced from another output folder are left alone.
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

### Undo compressing

```powershell
clipdump undo --out E:\Compressed D:\Clips\Valorant\match.mp4 --dry-run   # what it would do
clipdump undo --out E:\Compressed D:\Clips\Valorant\match.mp4
clipdump undo --out E:\Compressed --game Hades
```

The original is back in its place and clipdump's copy is removed, in one step, also for originals
you replaced. It lists the files and sizes and asks once. Removed copies go to the Recycle Bin; on a
drive without one (a network drive, a USB stick) it asks again before deleting for good. A copy is
never removed if it is the only file left for its clip, for example after the original was purged.
If it is cut short, `undo --resume` finishes it, or `undo --cancel` gives it up without removing
anything.

### Don't compress something again

```powershell
clipdump exclude --out E:\Compressed D:\Clips\Hades\bossfight.mp4
clipdump exclude --out E:\Compressed --game Valorant
clipdump exclude --out E:\Compressed                     # what is excluded
clipdump include --out E:\Compressed --game Valorant     # take it back
```

`compress` leaves these alone and says so. `clipdump scan <folder> --out E:\Compressed` shows them
as skipped; the app shows them as "Excluded".

### Presets

| Preset | CPU (x265 CRF) | NVENC CQ | QSV quality | AMF QP | Skips HEVC/AV1 at or below | Min SSIM | Use for |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `archive` | 28 | 30 | 28 | 32 | 8 Mbps | 0.94 | Smallest files; clips you rarely rewatch |
| `balanced` | 24 | 27 | 26 | 30 | 10 Mbps | 0.95 | Good quality, big saving |
| `quality` | 20 | 23 | 25 | 29 | 14 Mbps | 0.96 | Near-transparent, smaller saving |

QSV and AMF values are calibrated on real 120 fps gameplay recordings; CPU and NVENC values
are starting points. Verification tells you if a preset is too aggressive. If you have both
encoders, prefer QSV (`--encoder qsv`): on that footage it gave smaller files than AMF at the
same quality. **Min SSIM** is the
verification bar for that preset (smaller presets accept a little more loss);
`--ssim-threshold` overrides it for one run.

High-motion, high-frame-rate footage (120 fps shooters, for example) scores lower than calm
footage at the same file size: on real gameplay clips, QSV `balanced` scored about 0.96–0.97.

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

- Moving or renaming a source makes the vault forget it.
- Changing a clip's modified time (or, on FAT32, a daylight-saving change) turns its existing
  copy into a conflict. Two different clips with the same modified time and length look alike.
- If a game has folders on two drives and one is unplugged, its clips cannot be seen. A clip with
  the same path in the other folder may then get the copy's place; the first one is reported as a
  conflict when it is back.
- Skipped files are not copied to the output folder.
- Only the first video stream is kept, subtitle and data streams are dropped, and 10-bit sources
  become 8-bit.
- MPEG-TS sources with a start offset, and MKVs written with a timestamp offset, fail
  verification (nothing is kept; the source is untouched).
- `replace` needs the output folder on the same drive as the clips. With one output folder, clips
  on other drives can be compressed but not replaced.
- `compile --max-size` on clips that don't match encodes twice.

## Development

```powershell
pip install -e ".[dev]"
ruff format . ; ruff check . ; pyright ; pytest -m "not slow"   # before a commit
pytest                                                         # everything, as CI does
pytest -m recycle_bin                                          # on request: uses the real Recycle Bin
```

Tests generate their own tiny clips with FFmpeg and never touch real recordings. Design notes and
project rules are in [CLAUDE.md](CLAUDE.md), decisions and plans in [ROADMAP.md](ROADMAP.md), the
record of earlier versions in [docs/history/](docs/history/).

## License

GPL-3.0-only. See [LICENSE](LICENSE).