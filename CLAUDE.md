# clipdump: project context for Claude Code

Open-source (GPLv3) Windows tool that compresses, trims, and organizes large libraries of
gameplay clips. Author: zeqlous (amateur SWE; learning project, so keep code readable and
explain non-obvious decisions in 2-3 sentences when you report back).

Read ROADMAP.md for the decisions made so far, what each version added and what comes next.
**Read docs/product.md in every run**: who the app is for and the UX principles from the author's
feedback.

## Scope
- **v0.6.0 is finished** (design: `docs/ux/v0.6-proposal.md`). **Now, v0.7:**
  `docs/ux/v0.7-proposal.md` and `docs/v0.7-progress.md`. After that, v0.8: `docs/v0.8-plan.md`.
- The record of each finished version (decisions, run log, reviews) is in `docs/history/`. While a
  version is being built, its files are `docs/vX.Y-*.md`.
- All logic lives in the UI-free core (`clipdump.core`). `cli.py` and `gui/` are thin clients.

## Environment
- Windows 10/11, PowerShell, Python 3.12, venv at `.venv` (activate before running anything),
  FFmpeg/ffprobe on PATH (tested with 9.1).
- Author's machines:
  - Desktop: AMD Radeon RX 6700 XT + Intel UHD 770. AMF and QSV both pass the real test
    encode (hardware tests run both). NVENC fails.
  - Laptop: Lenovo Yoga 7i, integrated Intel graphics. QSV only; NVENC/AMF are compiled into
    ffmpeg but fail the real test encode.
  - NVENC has never been hardware-tested.
- Real test clips (copies, never the library): `C:\clipdump-test\clips`, AMD ReLive recordings
  (120 fps H.264 VFR, 60 fps HEVC). Scratch output only under `C:\clipdump-test\scratch`, and
  only when the user gives those paths in the conversation (invariant 11).
- Library: ~350 GB, 50+ games, clips mostly 1-10 min (some 45-60 min), 20-35 Mbps sources.

## Stack
Python 3.12, hatchling, src layout, Typer + Rich, pytest, ruff, pyright. Stdlib `sqlite3` for
the vault. GUI: PySide6 (optional extra `gui`, also in `dev`), QtMultimedia for the preview,
pytest-qt and pytest-timeout (dev only), pyinstaller (extra `build`, only to build the exe). Subprocess calls to ffmpeg/ffprobe only (no ffmpeg wrappers). **Ask before adding
any dependency.**

## Layout
```
src/clipdump/
  cli.py             Typer app: scan, compress, sources (add, remove, merge, separate), migrate,
                     stats, trim, export, compile, replace, quarantine, purge, restore, undo,
                     exclude, include; Rich tables and progress
  core/paths.py      names of clipdump's own files and folders, video extensions, atomic JSON
  core/probe.py      ffprobe -> typed frozen dataclasses (parse is pure, run is a wrapper)
  core/presets.py    archive/balanced/quality, per-encoder ffmpeg flags, skip rule, estimate
  core/sources.py    the source folders (game or collection), which game a clip belongs to, output
                     names and which folders share one, kind detection,
                     <out>/.clipdump/sources.json and its copy sources.v2.json (invariant 13)
  core/claims.py     who has an output path that several clips want: the one rule used by scan,
                     batch, replace and migrate (invariant 13)
  core/suggest.py    which games look like the same one under two names (from names only)
  core/merging.py    what a merge would move and which clips would be left alone; "keep separate"
  core/scan.py       find the clips of the source folders, output path per clip
  core/migrate.py    move finished copies when their address changes: the update of old (0.4)
                     output folders and edits of the source folders (also merging and
                     separating games), with a journal (resume/undo)
  core/undo.py       get an original back and remove its copy (invariant 14), with a journal
                     (resume/cancel)
  core/recycle.py    the Windows Recycle Bin through ctypes, and whether a volume has one
  core/exclude.py    "don't compress this again", per clip and game, stored in sources.json
  core/lock.py       one run at a time per output folder / quarantine: an OS lock on
                     <out>/.clipdump/clipdump.lock (re-entrant per thread, LockError)
  core/volume.py     timestamp precision of a volume (FAT/exFAT get 2 s)
  core/analyze.py    probe a library + estimate savings (backs `scan`)
  core/overview_cache.py  the last scan, saved to be shown again without scanning (display only)
  core/hwdetect.py   list encoders, then real test-encode each hardware encoder
  core/encoder.py    build command, parse `-progress pipe:1`, run, .partial handling
  core/verify.py     duration, audio count, decode, frame count, 3-segment SSIM
  core/batch.py      per-file pipeline, resume, failure isolation, hooks for UIs
  core/vault.py      SQLite cache + ledger: probes, outcomes, "larger" memory, snapshots
  core/stats.py      aggregate vault snapshots by game and over time (backs `stats`)
  core/outputs.py    the `clipdump` output tag, no-overwrite move/commit (`move_new`)
  core/units.py      parse times (`1:02.5`) and sizes (`10MB`, `8MiB`)
  core/job.py        shared by trim/export/compile: output checks, hooks, basic verify
  core/trim.py       keyframe-snapped lossless cut or --precise re-encode
  core/export.py     size-capped export: plan, quality hint, two-pass/capped VBR, retries, SSIM
  core/compile.py    join clips: concat copy when they match, else normalised re-encode
  core/quarantine.py replace/restore/purge, manifest + retention in .clipdump-quarantine,
                     ConfirmRequest + the confirmation callback (confirm_and_replace;
                     confirm_and_set_retention: a refused new period is not saved)
  core/proc.py       run_process/start_process: the only way to start ffmpeg/ffprobe (hides
                     console windows when there is no console, i.e. the GUI exe; keeps the exe's own
                     DLL folder from them)
  core/cancel.py     CancelToken / Cancelled: stops ffmpeg like Ctrl+C (GUI Cancel button)
  core/overview.py   per-file and per-game state over all source folders (backs Overview, Compress
                     and Savings)
  core/setup.py      what a choice of folders means, before it is saved (first start, add a folder),
                     the suggested output folder and the space the copies need
  core/journey.py    the four steps (add, review, compress, free up): state, numbers, what is next
                     (from the list, the last scan and the manifests; never scans)
  gui/app.py         `clipdump-gui` entry point and its arguments (clips, --profile);
                     gui/__main__.py for `python -m clipdump.gui`
  gui/check.py       `clipdump.exe --check <report>`: the built exe tests itself, no window
  gui/single.py      one window per profile: a lock file and a local socket
  gui/tasks.py       Task (QThread running a core call with a CancelToken), ConfirmBridge
  gui/session.py     what the pages share: output folder, source folders, last scan, selection,
                     what runs now, the last clip; QSettings persistence
  gui/main_window.py the pages of both areas, shortcuts, which page is open and which opens first,
                     dropped clips, asking before closing
  gui/sidebar.py     the two areas (Storage optimization, Clip editing), the sidebar of the one
                     that is open, its entries, the steps' badges and the switch
  gui/steps.py       the four steps in words (sidebar, summary, the "next" cards); pure
  gui/journey_task.py reads `core.journey` in the background for the sidebar and pages
  gui/theme.py       colors (light/dark, following Windows unless Settings says), fonts and the one style sheet
  gui/controls.py    building blocks: text, buttons, cards, tiles, segments, notices
  gui/table.py       the one table: whole-row ticks, sorting, columns that are never cut
  gui/charts.py      bars and the line chart, painted with QPainter
  gui/words.py       states, results, sizes and dates in words
  gui/dialogs.py     the Dialog frame, error/info dialogs (`describe` maps core errors to words)
  gui/folder_dialogs.py  add a folder, same name, rename, separate, update, interrupted move,
                     change the library
  gui/merge_dialogs.py  the matches to merge, and merging by hand
  gui/clip_actions.py  the row under a list: Undo and "don't compress again" for what is ticked
  gui/undo_dialogs.py  the questions of Undo (invariant 14)
  gui/confirm.py     the typed-word dialog for replace/purge (invariant 7)
  gui/player.py      QtMultimedia preview: video view, one row of controls, menu and keys, marks
  gui/timeline.py    the timeline, the overview strip while zoomed, the zoom arithmetic (pure)
  gui/pages/         home, start (the summary), add, overview (step 2), compress, quarantine (step 4),
                     edit (Clip editing), savings, folders (Manage folders, opened from step 1),
                     settings (one Page each; the shared frame with the action bar and the
                     "next" card is in base.py, what add and folders share in folder_base.py)
tools/make-shortcut.ps1  desktop shortcuts to the installed app, and to its test profile
tools/build-exe.ps1  builds dist\clipdump\clipdump.exe (what is packed: tools/clipdump.spec) and
                     runs its check
tools/make-icon.py   draws gui/icons/clipdump.svg into clipdump.ico
tests/               conftest.py generates fixture clips with ffmpeg (testsrc2 + sine)
tests/gui/           pytest-qt tests (offscreen); conftest records dialogs instead of showing them
```
Pattern used everywhere: a pure layer (parse / build / decide) plus a thin subprocess or I/O
runner, so most logic is unit-tested without ffmpeg.

## Invariants (do not break; ask before changing any of these)
1. Sources are never modified or deleted by default. Undo never deletes one either (invariant 14).
2. Encodes write `<name>.partial`; only `commit_output` renames to the final name, only after
   verification passed, and never over an existing file. The only other thing that moves a
   finished output inside the output folder is a confirmed layout move (the one-time update, or
   an edit of the source folders, including merging and separating games); it never overwrites,
   never leaves the output folder and never touches a source. A finished output is removed only by
   Undo (invariant 14). A final file counts as done only if
   its mtime_ns matches the source's (2 s on FAT/exFAT output volumes) and its duration is within
   0.5 s; any other existing file is a conflict, never overwritten or deleted.
3. Failure or Ctrl+C removes the partial; one failed file never stops a batch.
4. An explicit `--encoder` is never silently downgraded; only `auto` falls back.
5. Output extension is always lowercase; non-MP4/MKV/MOV/M4V sources are written as `.mkv`.
6. Output is HEVC tagged `hvc1` (MP4/MOV), audio copied, metadata and chapters mapped,
   output mtime set to the source's.
7. **Originals are only ever replaced or deleted when the user opts in, and is asked, on
   every run.** Replace and the immediate purge on setting a retention period require
   interactive confirmation on every run: in the CLI, the existing typed prompt (refused
   without an interactive terminal, where the CLI also refuses to change the retention period
   at all and saves nothing); in the GUI, a modal dialog showing the file count, total
   size and space freed, where the user must type `replace` (or `purge`) before the button
   enables. No setting, checkbox or "don't ask again" may skip it, and there is no flag (such
   as `--yes`). Both clients go through the core's confirmation callback
   (`quarantine.confirm_and_replace` / `confirm_and_set_retention`), which checks the typed word
   itself and refuses when no callback is given.
8. Replacement never deletes immediately: the original moves into an app-managed quarantine
   folder inside its own source game folder first. Auto-purge only happens if the user explicitly
   set a retention period (days); with none set, nothing is ever auto-deleted. The period is set per
   output folder and applies only to originals replaced from that output folder. Purge runs when a
   clipdump command that works on the output folder runs (`compress`, `replace`, `quarantine`,
   `purge`; never `restore`), and it reports what it removed. Right before deleting an original
   it checks the replacement again: same size as when it was put in place, the original's mtime
   and duration (as resume does), and the `clipdump` tag. If any check fails, the original is kept.
9. Size-capped exports, trims, and compilations create new files. They never delete or replace
   their sources.
10. The vault is a ledger and cache, not the source of truth. The filesystem stays
    authoritative; deleting the vault must never corrupt anything or change what counts as
    "verified".
11. **Tests and agent runs never touch the user's real library.** Use pytest `tmp_path` and
    generated fixtures only. Never run clipdump against paths outside this repo or temp dirs
    unless the user explicitly gives you the path in that conversation.
12. Every file clipdump writes carries the `clipdump` container tag (`outputs.tag_args`;
    MP4/MOV need `use_metadata_tags`). `compress` never re-encodes a tagged file or a path that
    the manifest of any quarantine folder known for any folder of its game lists as a replacement.
13. **An output path depends only on the clip: `<out>\<game>\<path inside its game folder>`.** It
    is the same whichever source folder the clip was reached through. `<game>` is the game folder's
    own name unless another name is on record for it. **Several game folders may share one `<game>`:
    automatically only if their names are exactly the same (ignoring case) and no other name is on
    record, otherwise only after the user confirmed the merge.** Two different source files never
    share an output: **if clips in a game's folders have the same path inside, a finished copy stays
    with the clip it belongs to, and every other one is reported as a conflict and never compressed
    or replaced until the user renames one or separates the folders. Merging and separating move
    finished copies only through the confirmed, journaled layout move (invariant 2).**
    `sources.json` records the folders, names and merges; it is never used to decide whether a clip
    is done.
14. clipdump deletes a finished file it made only through Undo, after the user confirmed, only
    while the original is in its place (put back first if it was replaced, as one journaled
    action), and moves it to the Recycle Bin where the volume has one. Undo never deletes an
    original. Giving up an unfinished Undo (`undo --cancel`) removes nothing and never puts an
    original back into quarantine (that would be replacing it, invariant 7).

## GUI rules
- No business logic in `gui/`: pages collect choices, call `clipdump.core` and show results.
  Missing logic goes into the core, with tests.
- Long work (scan, compress, trim, export, compile, replace, restore, purge) runs in a `Task`
  (worker thread) with the page's CancelToken; the UI thread never blocks on ffmpeg.
  Short read-only side lookups use `Page.lookup`. Tasks have no Qt parent (Python owns them).
- Replace and the retention purge ask only through the core's callback, answered by
  `gui/confirm.py` via `ConfirmBridge`. Never add a way around the typed word.
- Looks come from `theme.py`, `controls.py` and `table.py` only (`docs/ux/design-system.md`): no
  colors, fonts or pixel sizes in pages. `tests/gui/test_theme.py` checks this.
- No text may be cut: `support.cut_texts` runs over every page and dialog at the smallest window
  size, light and dark, and `test_gui_layout.py` walks every page state at the default size. Add new
  pages, states and dialogs. Drop-downs come from `controls.combo` only. Zeros are shown as `0`.
- After anything that changes files, emit `session.library_changed`; every page listens to it.
- Two areas that never share a sidebar: Storage optimization and Clip editing (`sidebar.Area`). Clip
  editing needs no library and uses no choice made for one (it has its own quality and encoder).
  Exactly one sidebar entry is highlighted, the open page; badges are outlines, never filled. Home
  belongs to neither and has no sidebar.
- Work that takes long is announced with `session.set_running` or `set_clip_job`: the other area,
  Home and the question before closing all read it. Dropped files are only ever taken as a copy.
- The app has one library (`session.out_dir`). Pages ask the window for another page through
  `step_wanted`; the steps' states come from `session.steps`, never worked out in a page.
- The app never scans on its own: not at launch and not when a page or a folder is opened. A scan
  runs when the user asks (Scan now, finishing a setup), and a list already on screen is brought up
  to date after a run that changed files.
- QSettings stores only the recent output folders, the last one, the last clip with its marks, the
  window's place and choices (preset, encoder, theme, ...), never anything that changes what counts as verified. The source folders live in
  `sources.json`, shared with the CLI.
- Core errors are shown with `dialogs.show_error` (plain message, details folded away), never
  as tracebacks.
- Tests: `QT_QPA_PLATFORM=offscreen`; `tests/gui/conftest.py` stubs every dialog entry point
  (dialogs, folder_dialogs, merge_dialogs, undo_dialogs, confirm, file pickers: they record and answer "cancelled"; a test that
  needs another answer overrides the stub) and makes any real modal (`QDialog.exec`, `QMessageBox`,
  `QFileDialog`, ...) fail the test at once, naming it. New dialog functions go into that stub list.
  stdin is a guard that raises, so `input()` never waits; patch it for a test that needs an answer.
  Tests cannot hang: `faulthandler_timeout = 120` and pytest-timeout `timeout = 300` (thread method).
  Offscreen screenshots need `QT_QPA_FONTDIR=C:\Windows\Fonts` for text to render.

## How agent runs are sized (token and time budget)
- Each version is split into runs: a design proposal (Opus, plan only), then one run per phase
  (Sonnet), then a sabotage review run. Each run starts with /clear and continues from
  docs/vX.Y-progress.md.
- Core changes that affect where files go get their own run, separate from UI work.
- A run ends at its stop point: commit, push, report, stop. Never continue into the next phase.
- Per commit run `pytest -m "not slow"`; run the full suite at the end of each phase.
- Never use subagents or Task agents. Sabotage checks run in the main session with a ready list
  (guard, file, test file) and a runner script that breaks one guard, runs only that test file,
  restores the file and prints one line. No reading docs or diffs for it.
- No screenshot rendering or image review unless the author asks; layout is checked by the
  layout tests and by the author on a real screen.
- Read only the files the current phase needs.

## Workflow rules for the agent
- When the author gives product feedback, update docs/product.md in the same run.
- Examples use neutral, varied game names (README, docs, UI text, tooltips, tests). No single game
  stands for "a game"; a test uses a real file's name only if it needs that file.
- Work on a git branch per feature (`git switch -c v0.2-vault`). Never commit to `main`
  directly. Commit small, logical steps with clear messages.
- Before every commit run, and fix until clean:
  `ruff format . ; ruff check . ; pyright ; pytest -m "not slow"`
  The full `pytest` runs at the end of each phase (and in CI). Mark a new test `slow` when it
  encodes or decodes real video.
- Write tests alongside code, not afterwards. Hardware tests must skip when no encoder works.
- For anything that touches an invariant, the CLI's public behavior, or the vault schema:
  propose the design first (plan mode) and wait for approval.
- When a feature is done, end your report with a **"Needs human testing"** list: the exact
  PowerShell commands the author should run on real clips and what output to expect. Automated
  tests cannot press Ctrl+C or prove QSV output on real hardware.
- Keep README.md, ROADMAP.md, docs/known-limits.md and this file in sync with what you change.
- Before changing code, read the entries in docs/known-limits.md for the modules you touch.

## Commands
Setup, development and CLI commands are in README.md; `clipdump <command> --help` lists every
option.
