# clipdump: known limits

Read the sections for the modules you are changing.

## Sources, output layout, merging (`sources.py`, `claims.py`, `migrate.py`, `suggest.py`, `exclude.py`)
- An output folder from 0.4 (a `library-root` marker, no `sources.json`) can be looked at and restored from, but
  compress, replace and purge stop until `migrate` (or the app) updated it. One from 0.1 has no marker:
  `migrate --root <old library root>`.
- `sources.json` is version 3 since 0.6; 0.5 refuses it. Before the first save as version 3 the version 2 file is
  copied to `<out>/.clipdump/sources.v2.json` (never overwritten; no copy, no save). `sources.write_sources` is the
  only writer. Going back to 0.5:
  1. In 0.6, `clipdump sources separate` the merged games, finish or undo any interrupted move, close clipdump.
  2. In `<out>\.clipdump`, rename `sources.json` to `sources.v3.json` and copy `sources.v2.json` to `sources.json`.
  3. Install 0.5 and **check the retention days before compressing or replacing**: the old file brings back the old
     setting. Folders added and names changed since the update must be entered again. A copy that 0.5 does not find
     stays where it is, and the clip counts as not compressed.
- `sources.json` also holds the retention period and the exclusions, and the app keeps the list in memory. An edit
  of the folders (`migrate.plan_edit`) never writes those two from memory, and is refused ("try again") if the list
  itself changed since it was read. `Session` reads it again after every run. Save an edit only through `plan_edit`,
  or load, change and save under the output folder's lock.
- A clip on an unplugged drive is not seen by `claims.py`: another folder's clip can take the path they share. The
  returning clip is then blocked, or its restore refused, until they are separated.
- Links inside a source folder are never followed (`paths.walk_videos`, the only way to walk source folders; the
  source folder itself may be one). They are reported, and their clips count once the real folder is added. Copies
  that 0.7 and older made through a link stay in the output folder: nothing removes them. A drive mounted as a folder
  looks like a junction too (not tested). A layout move still follows links inside the output folder.
- A scan skips `paths.SKIP_DIRS`, which includes ReLive's `replay_cache`. A layout move only skips `SYSTEM_DIRS`:
  0.5 may have made copies from such a folder. NVIDIA's buffer folder is not known.
- `suggest.py` goes by names only: a label it does not know (`_LABELS`, `sources.looks_like_part`) counts as
  another title, so that pair is not suggested.
- Excluded clips are stored by path: a moved or renamed clip is compressed again. A game is excluded through its
  folders and their name.
- A game is grouped by its output name (`overview.summarize`, `stats.by_game`), never by folder; a folder whose
  name has a problem stays alone. Vault snapshots stay per folder.

## Resume, scan, batch (`batch.py`, `analyze.py`, `outputs.py`, `lock.py`)
- Two different clips with the same mtime and a duration within 0.5 s look alike to the resume check.
- Touching a source's mtime turns its existing output into a conflict. FAT32 stores local time, so daylight-saving
  changes can do the same.
- `scan` does not use the vault's probe cache yet.
- Skipped files are not copied to the output folder.
- No-overwrite is enforced by the rename itself (`outputs.move_new`); an `exists()` check before `os.replace`
  leaves a race.
- One run at a time per output folder: anything that changes it (compress, replace, restore, purge, quarantine
  settings) holds `lock.output_lock` for the whole command, and whatever moves or deletes originals also locks the
  quarantine. Dry runs and other reads take no lock. The lock file stays behind, empty; its existence means nothing.
- Paths are absolute from entry on (`--out`, library root, vault, manifest). A relative path found in the vault or
  manifest is refused, never resolved against the current folder.

## Encoding and verification (`encoder.py`, `presets.py`, `verify.py`, `cancel.py`)
- If the source's frames cannot be counted, the frame check passes without comparing (`verify.check_frames`). Checks
  have no time limit, and a partial that cannot be removed is not reported. All three: v0.8, run 1.
- Subtitle/data streams are dropped; only the first video stream is mapped; 10-bit becomes 8-bit.
- VFR sources are converted to constant rate on QSV only (`encoder.cfr_rate`); encode and verify must get the same
  rate (the batch passes one value to both). Reason: QSV with B-frames mis-orders frames next to gaps of 3+ dropped
  frames; turning B-frames off costs 33-64% in size. A VFR source with an implausible nominal rate is left as is,
  so QSV may still fail verification on it.
- SSIM pairing (`measure_ssim`): nearest timestamp for normal encodes, latest-at-or-before for constant-rate
  outputs. Don't go back to `setpts=PTS-STARTPTS`: it misaligns MP4s whose video starts a fraction of a frame late.
  `tests/test_verify.py` covers both.
- MPEG-TS sources with a start offset fail SSIM measurement mid-file; MKVs written with `-output_ts_offset` fail
  the duration check. Both fail safe.
- A synthetic file reproducing QSV's out-of-order timestamps is hard to make (ffmpeg's best-effort timestamps hide
  a lone inversion in a short clip). The decode check's message is unit-tested; the real case is the QSV hardware
  test on the VFR fixture.
- `ffmpeg.exe` may be a launcher (Chocolatey) with the real ffmpeg as its child: stop it only through
  `cancel.stop_process`, which ends the whole process tree.
- Savings estimates are rough: over-optimistic on tiny files (container overhead), and one ratio per preset set for
  AMF, so QSV saves more than scan promises.
- QSV and AMF presets are calibrated on real clips (see `presets.py`); CPU and NVENC values are starting values.

## Export and compile (`export.py`, `compile.py`)
- Export's size margin is 5% (`export.SIZE_MARGIN = 0.95`). At 3%, every H.264 encoder needed a retry on a 120 fps
  clip (x264 two-pass ran 2.7% over its bitrate target).
- HEVC that is copied (lossless `trim` and `compile`) is tagged `hvc1` in MP4/MOV. With that tag ffmpeg keeps the
  decoder settings of an MPEG-TS source only once. `.ts` clips with different settings are therefore joined without
  the tag (`compile.copy_tags`) and stay `hev1`. A `.ts` whose settings change halfway fails the decode check of a
  lossless cut to MP4; cut it to `.mkv` instead.
- ffmpeg's seek for a lossless cut is not exact outside MP4/MOV: with B-frames it lands a keyframe early.
  `trim.build_trim_command` therefore drops what comes before the keyframe (`-copypriorss 0`). Don't replace this with
  an `-ss` after `-i`: ffmpeg then drops the wanted keyframe too, and the picture starts late in a file of the right
  length (the `video start` check). H.264 with open GOPs still fails the decode check, and so do
  some 120 fps cuts from `.ts` to `.mkv` (MKV rounds times to 1 ms); `--precise` works.
- `compile --max-size` on mismatched clips encodes twice (normalise, then export).

## Replace, restore, purge (`quarantine.py`)
- `replace` refuses files whose output or quarantine would be on another drive (no copying).
- Two clips replaced before their games were merged can want one place for their copies. The second restore is
  refused, with the original still in quarantine, until the folders are separated (`_place_is_taken` words it).
- The confirmation gate is `confirm_and_replace`; tests stand in for the terminal by patching
  `sys.stdin`/`builtins.input` (core) or `cli._is_interactive` (CLI).
- A purge (and its preview) runs ffprobe on each due original and its replacement. A replacement without the
  `clipdump` tag (compressed before v0.3, or remuxed) is never purged automatically.
- After an Undo, `replace` lists the clip as skipped ("its output is gone"): the vault still has the old record.

## Undo (`undo.py`, `recycle.py`)
- Undo knows a copy by compress's tag, the original's mtime and length. A copy made before 0.3 has no tag and is
  left alone.
- `undo --cancel` removes nothing and never moves a restored original back into quarantine (that is a replace and
  needs the typed word), so what was already undone stays undone.
- `recycle.bin_problem` treats every drive that is not a fixed disk as having no Recycle Bin, and reads Windows'
  per-volume settings from the registry. If it is wrong the other way, Windows shows its own "delete permanently?"
  warning.

## Vault (`vault.py`)
- Files are keyed by path, size and mtime: a moved or renamed source is forgotten.
- Schema changes go in a new `MIGRATIONS` entry; never edit a released one.
- Quarantine events are logged as runs whose `preset` is the action (`replace`/`restore`/`purge`/`undo`), with
  outcome statuses `replaced`/`restored`/`purged`/`undone`, or `<action>-failed`. An Undo that was given up is an
  `undo` run with `undo-given-up`: a run with an unknown `preset` counts as a compress run. No schema change was made
  for v0.3.

## CLI (`cli.py`)
- Print text through `cli.escape`, never Rich's own: that one loses a backslash before `[`.
- Typer forces colored output on GitHub Actions, so CLI tests that read help text strip ANSI codes first
  (`plain()` in `tests/test_cli.py`).

## App (`gui/`)
- Undo planning and Undo have no Cancel button or progress bar. Closing the app waits for them; an Undo cut short is
  offered again when Storage optimization is next opened.
- The merge dialog works out each match on its own. Two matches cannot share a clip, so the total after "Merge 3
  games" is the same, but it is moved as one journaled move.
- Savings counts excluded clips under "Excluded", also if a saved scan is older than the exclusion.
- Preview: QMediaPlayer cannot step decoded frames; frame step seeks by 1/fps.
- Preview draws through `QGraphicsVideoItem`. Don't go back to `QVideoWidget`: it showed about 100 of a 120 fps
  clip's frames a second (`docs/history/v0.5.1-decisions.md`). Qt Quick used about a third of the CPU but held more
  pictures too long (`docs/history/v0.6-progress.md`).
- Preview: the keys under "All keys" in the player are only shown there; `keyPressEvent` handles them, so a new action
  needs both (`ACTIONS` and `_action_for`).
- Two clipdump windows open if the first one does not answer for 10 seconds (`single.py`).
- A dropped folder is refused; only files with a known video extension are taken.
- A very long folder path without spaces (about 130 characters) is cut off on the Summary.
- Qt stores StrEnum values in combo boxes as plain `str`: store `.value`, convert back.

## The exe (`tools/build-exe.ps1`, `tools/clipdump.spec`)
- PyInstaller's loader sets a DLL folder that ffmpeg would inherit. Every entry point that is packed has to call
  `proc.keep_own_dlls_private` first (`gui/app.py` does).
- The version comes from what pip noted at install time: after changing it in `pyproject.toml`, install again
  (`build-exe.ps1` refuses otherwise).
