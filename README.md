# clipdump

![Version 0.7.0](https://img.shields.io/badge/version-0.7.0-blue)
![Windows 10 and 11](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D6)
![Python 3.12 or newer](https://img.shields.io/badge/Python-3.12%2B-3776AB)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

clipdump is a Windows app for people whose game recordings (ReLive, ShadowPlay, OBS and others) are filling up their
drive. It has two parts:

- **Storage optimization:** makes smaller copies of your whole clip library and checks each one against its original,
  so you can get the space back.
- **Clip editing:** cuts out a moment, shrinks it to a size limit (under 10 MB for Discord, say) or joins several clips.

Free and open source. Everything happens on your PC: no account, no upload, no ads.

It is a young project by one person. It works with AMD and Intel graphics, or with the processor alone. NVIDIA cards are
supported too, but not yet tested on real hardware.

## Your clips are safe

- Your originals are only read, unless you choose to replace them and type `replace` to confirm.
- A copy is kept only after it passes checks for length, sound, playback and picture quality.
- Replaced originals go to a "quarantine" folder first, where you can restore them. They are deleted only if you set a
  number of days for that.
- **Undo** gives you the original back and removes the copy.
- Nothing already on your disk is overwritten by a new copy, clip or export.

## Install

There is no ready-made download yet (it is planned), so clipdump runs with Python for now.

1. Install [Python 3.12 or newer](https://www.python.org/downloads/windows/).
2. Install [FFmpeg](https://ffmpeg.org/download.html): run `winget install Gyan.FFmpeg` in PowerShell, then open
   PowerShell again.
3. Get clipdump: **Code > Download ZIP** at the top of this page, and unzip it.
4. Open PowerShell in the clipdump folder and run:

```powershell
py -m venv .venv
.\.venv\Scripts\pip install -e ".[gui]"
.\.venv\Scripts\clipdump-gui
```

The last line starts the app. Run `.\tools\make-shortcut.ps1` once to get desktop shortcuts: **clipdump**, and
**clipdump (test)** for trying things out with separate settings.

**To update,** unzip the new version over the same folder (or `git pull`) and run the `pip install` line again.

## Using it

**Storage optimization** walks you through four steps. It only looks through your clips when you ask it to.

1. **Add clips:** pick the folder your recorder saves to, and where the smaller copies should go.
2. **Review library:** see how much each game could save, and pick the games you want.
3. **Compress:** pick a quality (`archive` is smallest, `quality` looks closest to the original) and start.
4. **Free up space** (optional): swap originals for their copies. The space is free once the originals are deleted from
   quarantine, after the number of days you choose.

**Clip editing** needs no setup. Drop a clip on the window, then cut it, shrink it or join it with others. It always
makes a new file.

## Questions

**Is anything lost in a copy?** A little picture quality, by design. Also, only the first video stream is kept, subtitle
and data tracks are dropped, and 10-bit video becomes 8-bit. All sound tracks are kept.

**Why is a clip skipped?** It is already small for its length, clipdump made it, or you said "Don't compress again".

**Why can't I replace some originals?** The output folder has to be on the same drive as the clips.

**What if I move or edit files?** clipdump may no longer recognize a clip you moved, renamed or changed. It reports a
conflict rather than overwriting anything.

**Something went wrong?** See the [known limits](docs/known-limits.md), or
[open an issue](https://github.com/zeqlous/clipdump/issues) and say what you did, what happened, and which recorder and
graphics card you use.

## For developers

```powershell
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
python tools/check.py --fast   # before a commit
python tools/check.py          # before a push: also the tests that encode real video
```

- Command line tool: `clipdump --help`. Project rules: [CLAUDE.md](CLAUDE.md). Plans: [ROADMAP.md](ROADMAP.md).
- `pip install -e ".[build]"`, then `.\tools\build-exe.ps1`, makes an app folder that runs without Python (it still
  needs FFmpeg). Please do not pass that folder on yet: it lacks the license texts of parts such as Qt.

## License

[MIT](LICENSE). FFmpeg and Qt are separate projects with licenses of their own, and clipdump does not come with a patent
license for any video format.
