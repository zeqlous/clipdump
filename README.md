# clipdump

clipdump is a Windows app for people whose game recordings (ReLive, ShadowPlay, OBS and others) are filling up
their drive. It makes smaller copies of your clips and checks each copy against its original before keeping it, so
you can get the space back. It can also cut out a moment, shrink it enough to share (under 10 MB for Discord, say)
and join several clips into one.

Version 0.7.0. Windows only. Encoding on NVIDIA graphics cards has not been tested on real hardware yet.

## Your clips are safe

- Your original recordings are only read, unless you choose to replace them and type `replace` to confirm.
- A copy is kept only after it passes checks for length, sound, playback and picture quality.
- Replaced originals are first set aside in a "quarantine" folder, where you can restore them. They are deleted
  only if you set a number of days for that.
- **Undo** gives you the original back and sends the copy to the Recycle Bin (on a drive without one, it asks
  before deleting for good).
- Nothing already on your disk is overwritten by a new copy, clip or export.

## Install

You need Windows 10 or 11. A ready-made download is planned.

1. Install [Python 3.12 or newer](https://www.python.org/downloads/windows/).
2. Install [FFmpeg](https://ffmpeg.org/download.html), which does the video work. The easy way is to run
   `winget install Gyan.FFmpeg` in PowerShell, then close PowerShell and open it again.
3. Get clipdump: on GitHub, **Code > Download ZIP**, and unzip it (or `git clone` the repository).
4. Open PowerShell in the clipdump folder and run:

```powershell
py -m venv .venv
.\.venv\Scripts\pip install -e ".[gui]"
.\.venv\Scripts\clipdump-gui
```

The last line starts the app. To open it with a double-click from then on, run `.\tools\make-shortcut.ps1` once. It puts
two shortcuts on your desktop: **clipdump**, and **clipdump (test)**, which has settings of its own, for trying things
out without opening your real library.

### As an exe, without Python

You can build an app folder that runs on a PC without Python:

```powershell
.\.venv\Scripts\pip install -e ".[build]"
.\tools\build-exe.ps1
```

This makes `dist\clipdump\clipdump.exe` in about half a minute, and the app then checks itself without opening a window.
Copy the whole `dist\clipdump` folder to use it on another PC; that PC still needs FFmpeg. The exe and the installed app
share their settings and count as one app, so only one of them is open at a time. It is meant for your own PCs for now:
the license texts that a public download needs are not in it yet.

## Using it

The app opens on **Home**, where you choose what you came for: **Storage optimization** or **Clip editing**. A button at
the bottom of the sidebar switches between them, and work that is running goes on. *Settings* can make the app open on
one of them.

### Storage optimization

It walks you through four steps and shows where you are in each. It only looks through your clips when you ask it to.

1. **Add clips.** Pick the folder your recorder saves to, and where the smaller copies should go. *Manage folders*
   changes this later, and merges or separates games.
2. **Review library.** See each game's size and how much you could save. Pick the games you want.
3. **Compress.** Pick a quality (`archive` is smallest, `balanced` is the default, `quality` looks closest to
   the original) and start. You can cancel; finished copies are kept.
4. **Free up space** (optional). Swap originals for their copies. The originals keep taking up space in
   quarantine until clipdump deletes them after the number of days you choose.

**Savings** shows what you have saved so far. Tick games or clips in steps 2 to 4 to undo compressing or to leave them
out from now on.

### Clip editing

It needs no folders and no scan. Drop a clip on the window or on the desktop shortcut, or open one.

- **Cut or share:** drag the two ends of the timeline to the part to keep, or play to a moment and press `I` (start) or
  `O` (end). Then cut it without losing quality, or shrink it to a size limit.
- **Join clips:** put several clips together, in the order you choose.

Both always make a new file. *Continue* on Home brings back the last clip with its marks.

## Questions

**Game folder or collection?** A game folder holds one game's clips (`D:\Captures\Rocket League`). A collection
holds several game folders (`D:\Captures`). You can add both; no clip is compressed twice.

**Where do the copies go?** Into the output folder you picked, one folder per game:
`D:\Compressed\Rocket League\clip.mp4`. Folders with exactly the same name count as one game. Similar names are
merged only if you agree.

**Why is a clip skipped?** It is already in a space-saving format and small for its length, clipdump made it, or you said "Don't compress
again". A copy that would not be smaller than the original is thrown away. Skipped clips are not copied to the
output folder.

**Is anything lost in a copy?** A little picture quality, by design. Also: only the first video stream is kept,
subtitle and data tracks are dropped, and 10-bit video becomes 8-bit. All sound tracks are kept.

**Why can't I replace some originals?** The output folder has to be on the same drive as the clips.

**What if I move or edit files?** clipdump may no longer recognize a clip you moved, renamed or changed. It
reports a conflict rather than overwriting anything.

## For developers

```powershell
py -3.12 -m venv .venv ; .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
ruff format . ; ruff check . ; pyright ; pytest -m "not slow"   # before a commit
pytest                                                         # everything, as CI does
```

Tests generate their own clips and never touch real recordings. There is a command line tool too:
`clipdump --help`. Project rules are in [CLAUDE.md](CLAUDE.md), plans in [ROADMAP.md](ROADMAP.md).

## License

GPL-3.0-only. See [LICENSE](LICENSE).
