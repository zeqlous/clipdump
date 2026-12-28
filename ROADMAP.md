# clipdump: roadmap

A **storage tracker and visualizer** plus targeted **clip prep and compression**, not a file mover: occasional
cleanups of a large library, single-clip work (trim, size-capped export, compilations) and a desktop app over the
same core.

## Done

| Version | What it added |
| --- | --- |
| 0.1 | Core and CLI: batch HEVC compression with verification |
| 0.2.0 | Vault, `stats`, conflict rules, calibration on real clips |
| 0.3.0 | Trim, size-capped export, compilations, replace with quarantine |
| 0.4.0 | Desktop app; hardening after a critical review |
| 0.5.0 | Source folders (output paths depend on the clip), redesigned app |
| 0.5.1 | Smoother preview, no unasked scans, quality hint, timeline zoom, themes |
| 0.6.0 | One library, four-step workflow, merging games, Undo, exclude |
| 0.7.0 | Two areas (Storage optimization, Clip editing), Home and reopening, new timeline, app icon, a first `.exe` |

Records and proposals of these versions are in `docs/history/`.

The `.exe` of 0.7 has to be built by hand and needs FFmpeg on the PC; a download comes with v0.8.

**Decided: clip editing stays in this app.** Two apps would need the same core (encoding, checks, and the tag that
keeps `compress` off edited clips) and two downloads, settings and releases. A second exe from this repo stays
possible: the editing page needs no library.

## Next: v0.8, a download anyone can use

See `docs/v0.8-proposal.md`: stricter checks of copies, a zip with FFmpeg in it, help at the first start and a log, and
the order in which encoders are tried.

## Later

- Exact frame steps on clips with a varying frame rate: seek to the real timestamps, read once with ffprobe.
- Faster repeated scans with the vault's probe cache.
- Cross-drive `replace` (needs its own design review): copy to `.partial` on the library's drive,
  verify its hash, rename into place after the original is quarantined, delete the output copy last. It matters
  more with one output folder.
- libmpv for the preview (exact frame stepping, every codec ffmpeg plays).
- MPEG-TS with a start offset and MKVs with `-output_ts_offset` fail verification (safely).
- `compile --max-size` on mismatched clips in one encode.
- Smarter audio mix than `amix` scaling each track down.
- Cancel button and progress bar for Undo in the app.
- Important-moment detection (not planned): propose marks from loud audio or bursts of motion; the user decides.
- Watcher for the OBS output folder: opt-in, only files that are stable and unlocked. Needs the vault.
- Parallel jobs (`--jobs`): benchmark single-stream throughput first.
- Keep subtitle/data streams and multiple video streams.
- Optionally copy skipped files into the output tree.
- Better savings estimate (container overhead on tiny files).
- NVENC hardware tests (never done).
- Default preset and threshold for the command line, in v0.8's config file.
- Auto-update and an installer.
