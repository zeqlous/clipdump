# clipdump: known limits

- The vault keys files by path, size and mtime: a moved or renamed source is forgotten.
- An output folder from 0.4 (a `library-root` marker, no `sources.json`) can be looked at and
  restored from, but compress, replace and purge stop until `migrate` (or the app) updated it.
  One from 0.1 has no marker: `migrate --root <old library root>`.
- `sources.json` is version 3 since 0.6; 0.5 refuses it. Before the first save as version 3 the
  version 2 file is copied to `<out>/.clipdump/sources.v2.json` (never overwritten; no copy, no
  save). `sources.write_sources` is the only writer of the file. Going back: README.
- A clip on an unplugged drive is not seen by `claims.py`: another folder's clip can take the path
  they share. The returning clip is then blocked, or its restore refused, until they are separated.
- Two different clips with the same mtime and a duration within 0.5 s still look alike to the
  resume check.
- Touching a source's mtime turns its existing output into a conflict. FAT32 stores local
  time, so daylight-saving changes can do the same.
- `scan` does not use the vault's probe cache yet.
- Vault schema changes go in a new `MIGRATIONS` entry; never edit a released one.
- Skipped files are not copied to the output folder.
- A scan skips `paths.SKIP_DIRS`, which includes ReLive's `replay_cache`. A layout move only skips
  `SYSTEM_DIRS`: 0.5 may have made copies from such a folder. NVIDIA's buffer folder is not known.
- `suggest.py` goes by names only: a label it does not know (`_LABELS`, `sources.looks_like_part`)
  counts as another title, so that pair is not suggested.
- The CLI prints text through `cli.escape`, never Rich's own: that one loses a backslash before `[`.
- Subtitle/data streams dropped; only the first video stream is mapped; 10-bit sources are
  converted to 8-bit.
- VFR sources are converted to constant rate on QSV only (`encoder.cfr_rate`); encode and
  verify must get the same rate (the batch passes one value to both). A VFR source whose
  nominal rate is implausible is left as is, so QSV may still fail verification on it.
- Savings estimates are rough: over-optimistic on tiny files (container overhead), and one
  ratio per preset set for AMF (see `presets.py`), so QSV saves more than scan promises.
- QSV and AMF presets are calibrated on real clips (see the comment in `presets.py`); CPU and
  NVENC values are still starting values.
- SSIM pairing (`measure_ssim`): nearest timestamp for normal encodes, latest-at-or-before for
  constant-rate outputs. Don't go back to `setpts=PTS-STARTPTS`: it misaligns MP4s whose video
  starts a fraction of a frame late. `tests/test_verify.py` covers both.
- MPEG-TS sources with a start offset fail SSIM measurement mid-file; MKVs written with
  `-output_ts_offset` fail the duration check. Both fail safe; not fixed yet.
- A synthetic file that reproduces QSV's out-of-order timestamps is hard to make: ffmpeg's
  best-effort timestamp guess hides a lone inversion in a short clip. The decode check's
  message is unit-tested instead; the real case is the QSV hardware test on the VFR fixture.
- Quarantine events are logged in the vault as runs whose `preset` is the action
  (`replace`/`restore`/`purge`), with outcome statuses `replaced`/`restored`/`purged`. No schema
  change was made for v0.3.
- `replace` refuses files whose output or quarantine would be on another drive (no copying).
- Export's size margin is 5% (`export.SIZE_MARGIN = 0.95`). At 3%, every H.264 encoder needed
  one retry on a 120 fps clip (x264 two-pass ran 2.7% over its bitrate target).
- `compile --max-size` on mismatched clips encodes twice (normalise, then export).
- Two clips replaced before their games were merged can want one place for their copies. The second
  restore is refused, with the original still in quarantine, until the folders are separated
  (`quarantine._place_is_taken` writes the message).
- A game is grouped by its output name (`overview.summarize`, `stats.by_game`), never by folder; a
  folder whose name has a problem stays alone. Vault snapshots stay per folder.
- The quarantine confirmation gate is `quarantine.confirm_and_replace`; tests stand in for the
  terminal by patching `sys.stdin`/`builtins.input` (core) or `cli._is_interactive` (CLI).
- No-overwrite is enforced by the rename itself (`outputs.move_new`); an `exists()` check before
  `os.replace` leaves a race.
- One run at a time per output folder: anything that changes it (compress, replace, restore,
  purge, quarantine settings) holds `lock.output_lock` for the whole command, and whatever moves
  or deletes originals also locks the quarantine. Dry runs and other reads take no lock.
- Paths are absolute from entry on (`--out`, library root, vault, manifest). A relative path
  found in the vault or manifest is refused, never resolved against the current folder.
- A purge (and its preview) runs ffprobe on each due original and its replacement. A replacement
  without the `clipdump` tag (compressed before v0.3, or remuxed) is never purged automatically.
- `ffmpeg.exe` may be a launcher (Chocolatey) with the real ffmpeg as its child: stop it only
  through `cancel.stop_process`, which ends the whole process tree.
- Undo knows a copy by compress's tag, the original's modified time and length. A copy made before
  0.3 has no tag and is left alone.
- `undo --cancel` removes nothing and never moves a restored original back into quarantine (that
  is a replace and needs the typed word), so what was already undone stays undone.
- `recycle.bin_problem` treats every drive that is not a fixed disk as having no Recycle Bin, and
  reads Windows' per-volume settings from the registry. If it is wrong the other way, Windows shows
  its own "delete permanently?" warning.
- Excluded clips are stored by path: a moved or renamed clip is compressed again. A game is
  excluded through its folders and their name.
- After an Undo, `replace` lists the clip as skipped ("its output is gone"): the vault still has
  the old record.
- App: Undo planning and Undo itself have no Cancel button or progress bar. Closing the app waits
  for them; an Undo that is cut short is offered again when Storage optimization is next opened.
- App: the merge dialog works out each match on its own. Two matches cannot share a clip, so the
  total after "Merge 3 games" is the same, but it is moved as one journaled move.
- App: Savings counts excluded clips under "Excluded", also if a saved scan is older than the
  exclusion.
- App: two clipdump windows open if the first one does not answer for 10 seconds (`gui/single.py`).
- App: a very long folder path without spaces (about 130 characters) is cut off on the Summary.
- The exe: PyInstaller's loader sets a DLL folder that ffmpeg would inherit. Every entry point that is
  packed has to call `proc.keep_own_dlls_private` first (`gui/app.py` does).
- The exe takes its version from what pip noted at install time: after changing the version in
  `pyproject.toml`, install again (`build-exe.ps1` refuses otherwise).
- App: a dropped folder is refused; only files with a known video extension are taken.
- The lock file stays behind, empty, after a run; its existence means nothing (see `lock.py`).
- GUI preview: QMediaPlayer cannot step decoded frames; frame step seeks by 1/fps.
- GUI preview draws through `QGraphicsVideoItem`. Don't go back to `QVideoWidget`: it showed about
  100 of a 120 fps clip's frames a second (measurements in `docs/v0.5.1-decisions.md`). Qt Quick
  used about a third of the CPU in v0.6 but held more pictures too long (`docs/history/v0.6-progress.md`).
- GUI preview: the keys under "All keys" in the player are only shown there; `keyPressEvent` handles them, so
  a new action needs both (`ACTIONS` and `_action_for`).
- Qt stores StrEnum values in combo boxes as plain `str`: store `.value`, convert back.
- CI note: Typer forces colored output on GitHub Actions, so CLI tests that read help text
  strip ANSI codes first (`plain()` helper in tests/test_cli.py).