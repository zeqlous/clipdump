# clipdump: project context for Claude Code

Open-source (MIT), free Windows tool that compresses, trims and organizes large libraries of gameplay clips. Author:
zeqlous (amateur SWE; learning project: keep code readable, explain non-obvious decisions in 2-3 sentences).

**Read docs/product.md in every run** (who the app is for, UX principles).

## Scope
- v0.7.0 is finished. **Next, v0.8:** `docs/v0.8-proposal.md`, state in `docs/v0.8-progress.md`.
- The repo is public (`zeqlous/clipdump`). Commit with the GitHub no-reply address, never a personal one, and never
  push commits from a clone made before 2026-12-27 or from the private backup `clipdump-old`: the history was rewritten.
- While a version is being built, its files are `docs/vX.Y-*.md`; when it is finished they move to
  `docs/history/`. Versions and later ideas: `ROADMAP.md`.

## Environment
- Windows 10/11, PowerShell, Python 3.12, venv `.venv` (activate first), FFmpeg/ffprobe 9.1 on PATH.
- Desktop: AMD RX 6700 XT + Intel UHD 770; AMF and QSV work (hardware tests run both), NVENC fails.
  Laptop: Intel graphics; QSV only. NVENC has never been hardware-tested.
- Real test clips (copies, never the library): `C:\clipdump-test\clips`; scratch output only under
  `C:\clipdump-test\scratch`. Both only when the user gives those paths in the conversation (invariant 11).

## Stack and layout
Python 3.12, hatchling, Typer + Rich, stdlib `sqlite3`, PySide6 (extra `gui`, also in `dev`) with QtMultimedia,
pytest (+ qt, timeout), ruff, pyright, pyinstaller (extra `build`, only for the exe). ffmpeg/ffprobe by subprocess
only. **Ask before adding any dependency.**

```
src/clipdump/cli.py   Typer app; thin client
src/clipdump/core/    all logic, UI-free. Where the name is not enough:
  sources.py     source folders, output names, sources.json (only write_sources writes it)
  claims.py      the one rule for who gets an output path several clips want (invariant 13)
  migrate.py     the only mover of finished copies; journaled layout move
  undo.py        get the original back, remove the copy; journaled (invariant 14)
  recycle.py     Windows Recycle Bin
  quarantine.py  replace/restore/purge and the typed-word confirmation
  proc.py        the only way to start ffmpeg/ffprobe (no console windows, not our DLL folder)
  cancel.py      stops ffmpeg and its process tree
  journey.py     the four steps' states; never scans
  overview_cache.py  last scan, for display only
src/clipdump/gui/     thin client: pages/ (one per page), theme/controls/table (all looks). Also:
  sidebar.py     the two areas, their sidebars, the steps' badges
  single.py      one window per profile (lock file and local socket)
  check.py       `clipdump.exe --check <report>`: the built exe tests itself, no window
tools/                check.py (every check, before a push), make-shortcut.ps1, build-exe.ps1 (what is packed:
                      clipdump.spec), make-icon.py
tests/, tests/gui/    fixtures are generated with ffmpeg
```
Pattern everywhere: a pure layer (parse/build/decide) plus a thin subprocess or I/O runner.

## Invariants (do not break; ask before changing any of these)
1. Sources are never modified or deleted by default. Undo never deletes one either (invariant 14).
2. Encodes write `<name>.partial`; only `commit_output` renames to the final name, only after verification passed,
   and never over an existing file. The only other thing that moves a finished output inside the output folder is a
   confirmed layout move (the one-time update, or an edit of the source folders, including merging and separating
   games); it never overwrites, never leaves the output folder and never touches a source. A finished output is
   removed only by Undo (invariant 14). A final file counts as done only if its mtime_ns matches the source's
   (2 s on FAT/exFAT output volumes) and its duration is within 0.5 s; any other existing file is a conflict,
   never overwritten or deleted.
3. Failure or Ctrl+C removes the partial; one failed file never stops a batch.
4. An explicit `--encoder` is never silently downgraded; only `auto` falls back.
5. Output extension is always lowercase; non-MP4/MKV/MOV/M4V sources are written as `.mkv`.
6. Output is HEVC tagged `hvc1` (MP4/MOV), audio copied, metadata and chapters mapped, output mtime set to the
   source's.
7. **Originals are only ever replaced or deleted when the user opts in, and is asked, on every run.** Replace and
   the immediate purge on setting a retention period require interactive confirmation on every run: in the CLI, the
   typed prompt (refused without an interactive terminal, where the CLI also refuses to change the retention period
   at all and saves nothing); in the GUI, a modal dialog showing the file count, total size and space freed, where
   the user must type `replace` (or `purge`) before the button enables. No setting, checkbox or "don't ask again"
   may skip it, and there is no flag (such as `--yes`). Both clients go through the core's confirmation callback
   (`quarantine.confirm_and_replace` / `confirm_and_set_retention`), which checks the typed word itself and refuses
   when no callback is given.
8. Replacement never deletes immediately: the original moves into an app-managed quarantine folder inside its own
   source game folder first. Auto-purge only happens if the user explicitly set a retention period (days); with none
   set, nothing is ever auto-deleted. The period is set per output folder and applies only to originals replaced
   from that output folder. Purge runs when a clipdump command that works on the output folder runs (`compress`,
   `replace`, `quarantine`, `purge`; never `restore`), and it reports what it removed. Right before deleting an
   original it checks the replacement again: same size as when it was put in place, the original's mtime and
   duration (as resume does), and the `clipdump` tag. If any check fails, the original is kept.
9. Size-capped exports, trims and compilations create new files. They never delete or replace their sources.
10. The vault is a ledger and cache, not the source of truth. The filesystem stays authoritative; deleting the
    vault must never corrupt anything or change what counts as "verified".
11. **Tests and agent runs never touch the user's real library.** Use pytest `tmp_path` and generated fixtures
    only. Never run clipdump against paths outside this repo or temp dirs unless the user explicitly gives you the
    path in that conversation.
12. Every file clipdump writes carries the `clipdump` container tag (`outputs.tag_args`; MP4/MOV need
    `use_metadata_tags`). `compress` never re-encodes a tagged file or a path that the manifest of any quarantine
    folder known for any folder of its game lists as a replacement.
13. **An output path depends only on the clip: `<out>\<game>\<path inside its game folder>`.** It is the same
    whichever source folder the clip was reached through. `<game>` is the game folder's own name unless another name
    is on record for it. **Several game folders may share one `<game>`: automatically only if their names are exactly
    the same (ignoring case) and no other name is on record, otherwise only after the user confirmed the merge.** Two
    different source files never share an output: **if clips in a game's folders have the same path inside, a
    finished copy stays with the clip it belongs to, and every other one is reported as a conflict and never
    compressed or replaced until the user renames one or separates the folders. Merging and separating move finished
    copies only through the confirmed, journaled layout move (invariant 2).** `sources.json` records the folders,
    names and merges; it is never used to decide whether a clip is done.
14. clipdump deletes a finished file it made only through Undo, after the user confirmed, only while the original is
    in its place (put back first if it was replaced, as one journaled action), and moves it to the Recycle Bin where
    the volume has one. Undo never deletes an original. Giving up an unfinished Undo (`undo --cancel`) removes
    nothing and never puts an original back into quarantine (that would be replacing it, invariant 7).

## GUI rules
- No business logic in `gui/`: pages collect choices, call `clipdump.core` and show results. Missing logic goes
  into the core, with tests.
- Long work (scan, compress, trim, export, compile, replace, restore, purge) runs in a `Task` (worker thread) with
  the page's CancelToken; the UI thread never blocks on ffmpeg. Short read-only lookups use `Page.lookup`. Tasks
  have no Qt parent (Python owns them).
- Replace and the retention purge ask only through the core's callback, answered by `gui/confirm.py` via
  `ConfirmBridge`. Never add a way around the typed word.
- Looks come from `theme.py`, `controls.py` and `table.py` only (`docs/ux/design-system.md`): no colors, fonts or
  pixel sizes in pages (`tests/gui/test_theme.py`). Drop-downs come from `controls.combo` only. Zeros show as `0`.
- No text may be cut: `support.cut_texts` runs over every page and dialog at the smallest window size, light and
  dark, and `test_gui_layout.py` walks every page state at the default size. Add new pages, states and dialogs.
- After anything that changes files, emit `session.library_changed`; every page listens to it.
- Two areas that never share a sidebar: Storage optimization and Clip editing (`sidebar.Area`). Clip editing needs
  no library and has its own quality and encoder. Exactly one sidebar entry is highlighted, the open page; badges
  are outlines, never filled. Home belongs to neither and has no sidebar.
- Work that takes long is announced with `session.set_running` or `set_clip_job`: the other area, Home and the
  question before closing read it. Dropped files are only ever taken as a copy.
- One library (`session.out_dir`). Pages ask the window for another page through `step_wanted`; step states come
  from `session.steps`, never worked out in a page.
- The app never scans on its own (not at launch, not when a page or folder is opened). It scans when the user asks
  (Scan now, finishing a setup), and refreshes a list on screen after a run that changed files.
- QSettings stores only recent output folders, the last one, the last clip with its marks, the window's place and
  choices (preset, encoder, theme, ...), never anything that changes what counts as verified. Source folders live in
  `sources.json`, shared with the CLI.
- Core errors are shown with `dialogs.show_error` (plain message, details folded away), never as tracebacks.
- GUI tests are offscreen (`QT_QPA_PLATFORM=offscreen`). `tests/gui/conftest.py` stubs every dialog entry point
  (they record and answer "cancelled"), fails the test on any real modal and makes stdin raise. New dialog
  functions go into that stub list. Offscreen screenshots need `QT_QPA_FONTDIR=C:\Windows\Fonts`.

## Token and time budget
- A version is split into runs: a design proposal (Opus, plan only), one run per phase (Sonnet), a sabotage review.
  Each run starts with /clear and continues from `docs/vX.Y-progress.md`. Core changes that affect where files go
  get their own run, separate from UI work.
- **Each run has one stop point: commit, push, report, stop.** Never continue into the next phase.
- Read only files the current task needs; search code instead of reading whole files; never read `docs/history/`
  unless asked.
- **Never use subagents or Task agents.** Sabotage checks run in the main session from a ready list (guard, file,
  test file) and a runner script that breaks one guard, runs only that test file, restores the file and prints one
  line. No reading docs or diffs for it.
- **Every pytest call gets a hard time limit** (one file 3 min, fast suite 10 min, full 20 min; `tools/check.py`
  limits each of its parts itself). A run that hits it is stopped and the stuck test fixed or reported, never waited on.
- No screenshots or image review unless the author asks; layout is checked by the tests and by the author.
- Reports are short: what changed, decisions for the author, test results, "Needs human testing". No restating
  the plan.

## Workflow
- Work on a branch per feature (`git switch -c v0.2-vault`); never commit to `main`. Small, logical commits.
- Before every commit, fix until clean: `ruff format . ; ruff check . ; pyright ; pytest -m "not slow"`.
  (or `python tools/check.py --fast`, the same in parallel).
- **Before every push: `python tools/check.py`**, everything including the slow tests, about two minutes. Push only
  when it says "All good.". CI is a short second check on a clean machine: it leaves out the slow tests, which only run
  there when started by hand (Actions > CI > Run workflow > full).
- Write tests alongside code. Mark a test `slow` when it encodes or decodes real video. Hardware tests must skip
  when no encoder works.
- For anything that touches an invariant, the CLI's public behavior or the vault schema: propose the design first
  (plan mode) and wait for approval.
- Before changing code, read the `docs/known-limits.md` sections for the modules you touch.
- Keep README.md, ROADMAP.md, docs/known-limits.md and this file in sync with what you change.
- Product feedback from the author goes into `docs/product.md` in the same run.
- Examples use neutral, varied game names (docs, UI text, tests); no single game stands for "a game". A test uses a
  real file's name only if it needs that file.
- A finished feature's report has a **"Needs human testing"** list: exact PowerShell commands to run on real clips
  and the expected output (tests cannot press Ctrl+C or prove QSV on real hardware).
- A run that changes the GUI ends its report with a short self-check against docs/product.md's UX principles, page
  by page, naming anything the author may find unclear (text only).
