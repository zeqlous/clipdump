# v0.5 proposal: usability and the new folder model

Status: **approved, and built on branch `v0.5-ux`** (pictures of the finished app:
`docs/ux/implemented/`; where it differs: `docs/v0.5-decisions.md`). The text below is the proposal as
approved. Read with
[heuristic-review.md](heuristic-review.md) (what is wrong today) and
[design-system.md](design-system.md) (spacing, colors, tables). Mockups are in [`after/`](after/);
their games and numbers are made up.

Contents: [1 Core redesign](#1-core-redesign) · [2 Invariants](#2-invariants-that-change) ·
[3 Navigation](#3-navigation) · [4 Pages](#4-pages) · [5 CLI](#5-cli-changes) ·
[6 Order of work](#6-order-of-work-and-tests) · [7 Decisions for you](#7-decisions-for-you)

---

## 1. Core redesign

### 1.1 The rule

Today an output path is "the clip's path measured from the library root", and the root is whatever
folder was used first. In future it depends on the clip's own **game folder**:

```
<output folder> \ <name of the game folder> \ <path inside the game folder>
```

You add one or more **source folders**. Each has a kind:

- **Game folder:** one game. Everything inside, at any depth, belongs to it.
- **Collection:** a folder of game folders. Each folder directly inside is a game folder. Clips
  lying loose in the collection itself form one more game, named after the collection.

**Which game folder owns a clip?** If a clip is inside several source folders, *the deepest one in
your list decides*. That single rule gives everything you asked for:

| You have | You add | What happens |
|----------|---------|--------------|
| `Captures\Apex Legends` (game) | `Captures` (collection) | Apex clips keep their path `out\Apex Legends\…`. The other games appear next to it. No error, nothing moves. |
| `Captures` (collection) | `Captures\Apex Legends` (game) | Same paths. The app says it is already included and adds nothing. |
| `Captures` (collection) | `Videos` (the folder above) | Clips under `Captures` keep their paths. |
| `Captures` (collection) | `D:\Old recordings\Apex Legends` | Same name, other place: you are asked for a different name (1.3). |

**Adding a folder above or beside existing ones never changes an existing output path, in any
order.** Only three edits can: adding a folder *inside* one already listed (unless it is simply one
of a collection's games), changing a kind, and removing such an inner folder. If finished outputs are
affected, the app shows
"N compressed copies will move" and does the edit and the move as one confirmed step (the same
code as the migration in 1.7). If you say no, neither happens.

I checked this rule with a throwaway model on 20,000 random folder trees: the order of adding never
matters, adding a folder above never changes a path, game folder and collection give the same path,
and two clips never share an output (except the extension case in 1.3, which is flagged).

### 1.2 Detecting the kind

`detect_kind(folder)` only lists names (no ffprobe) and runs in the background. With *loose* =
videos directly inside and *subfolders* = direct subfolders that contain videos at any depth:

| Loose | Subfolders | Result | Sure? |
|-------|------------|--------|-------|
| some | 0 | Game folder | yes |
| 0 | 2 or more | Collection | yes, unless the names look like parts of one game (below) |
| 0 | 1 | Collection | **ask** |
| some | 1 or more | Game folder if the names look like parts of one game, else collection | **ask** |
| 0 | 0 | "No clips found here". Can still be added. | **ask** |

*Names that look like parts of one game:* years and dates (`2025`, `2025-08`), months, and words
such as `clips`, `highlights`, `raw`, `edited`. A second hint: AMD ReLive and NVIDIA put the game's
name at the start of file names, so a subfolder whose clips start with its own name is a game.

The result is always shown, with the reason and the games it leads to, **before anything is
scanned**, and can be changed. When not sure, the app says "Please check". A folder inside the
output folder or a quarantine folder is refused; an output folder *inside* a source folder is
allowed and skipped while scanning, as today.

### 1.3 Two files never share an output

Three guards, from names to files:

1. **Game folder names are unique per output folder** (ignoring upper and lower case). The first
   folder keeps its name. A second folder with the same name is flagged and cannot be compressed
   until it has another output name; the app suggests one from its parent folder, such as
   `Apex Legends (Old recordings)`. This also covers a game that shows up later inside a
   collection: it appears in the Overview as "needs a name" and the rest keeps working. Merging
   two folders into one is not offered. Names that Windows or clipdump cannot use (`CON`,
   `.clipdump`, empty for a whole drive such as `E:\`) are refused in the same dialog.
2. **Same name, different extension:** `clip.avi` and `clip.mkv` in one folder would both become
   `clip.mkv` (finding L2 of the v0.4 review, still open). Both are now reported as a conflict that
   names the other file, and neither is compressed until one is renamed. The check looks at the
   clip's own folder, so it also works when only one file is selected.
3. **The resume check stays as it is:** an existing file counts as done only with the source's
   mtime_ns and a duration within 0.5 s. Anything else is a conflict and is never overwritten, even
   if the list of folders was lost or is wrong.

### 1.4 The new marker file

`<out>\.clipdump\sources.json` replaces `library-root`. Written like today's marker (temporary
file, then an atomic rename), under the output folder's lock.

```json
{
  "version": 2,
  "sources": [
    {"path": "C:\\Videos\\Captures", "kind": "collection"},
    {"path": "D:\\Old recordings\\Apex Legends", "kind": "game"}
  ],
  "games": [
    {"folder": "C:\\Videos\\Captures\\Apex Legends", "output": "Apex Legends"},
    {"folder": "D:\\Old recordings\\Apex Legends", "output": "Apex Legends (Old recordings)"}
  ],
  "retention_days": null
}
```

- `sources` is what the Folders page shows. `games` records which game folder owns which output
  name. A name is recorded when you choose it, or when the first clip is written there, and stays
  reserved even if the folder is removed from the list.
- It is written when you add, change or remove a folder, and when a run starts. **Scanning still
  writes nothing.**
- It is not the vault and not proof of anything. **Lost:** add your folders again; finished clips
  are recognised from the files on disk (guard 3), and only names you chose yourself must be typed
  again. **Damaged:** the app refuses to compress or replace and says so, instead of guessing.
- The old `library-root` file is replaced by one that v0.4 refuses to use ("damaged library root
  marker"). Otherwise an old version started by accident would compress everything again into the
  old layout.

### 1.5 What replaces "library root" in the code

| Today | v0.5 |
|-------|------|
| `core/library.py`: `LibraryRoot`, `resolve_library_root` | `core/sources.py`: `Source`, `SourceSet`, `detect_kind`, `locate(clip) -> (game folder, output name, path inside)`. Pure, except for reading and writing the file. |
| `VideoFile.root`, `.relative`, `.game` | `VideoFile.game_folder`, `.game` (the output name), `.inside`. `output_path` is the only place that joins them. |
| `scan(path, root=…)` | `scan(sources)`: walks every source once. A clip reached twice is listed once, by its resolved path. |
| `run_batch(path, …, only=…)` | `run_batch(sources, …, games=…, only=…)` |
| "outside the library root" error | gone |

A source folder that is missing (an unplugged drive) is shown as "not connected". Its games keep
their last known numbers and are never treated as deleted.

### 1.6 Quarantine, replace, restore and the vault

**Where originals are kept.** The quarantine folder has to depend on the clip too. If it stayed "in
the library root", the same clip could land in two places depending on how it was reached.
Proposal: one per game folder, `<game folder>\.clipdump-quarantine\<path inside>`.

- It is always on the original's drive, so the move stays a rename.
- Each has its own manifest and lock, as now. Manifests stay small, which also eases finding M7
  (the whole manifest is rewritten for every file).
- **Existing quarantines stay exactly where they are.** clipdump looks for one in every source
  folder, every game folder and the old library root, reads all of them, and adds new originals
  only in the game folder.
- For `Captures\Apex Legends`, the folder you use now, old and new place are the same.

**Replace** works on the games or files you choose, across several game folders, with *one* plan and
*one* typed confirmation showing the totals. It takes the output folder's lock and the lock of every
quarantine involved before the first move; if one is busy, nothing is changed. It now finds the
output by the rule in 1.1 instead of a path stored in the vault, so it keeps working after a move.
The vault must still have recorded the clip as compressed. Replace also compares the output's size
with the recorded size and requires the `clipdump` tag, which closes finding M3. Side effect: copies
made before v0.3 have no tag and can no longer be used to replace (deleting their originals
automatically is already refused today).

**Restore** puts the compressed copy back where the rule says it belongs *now*, not where it was
when it was replaced. Otherwise a restore after the migration would put it in the old place and the
clip would count as not compressed. If the game folder is no longer in the list, the recorded path
is used as today. Nothing is ever overwritten.

**Deleting held originals.** The number of days moves from each quarantine folder to `sources.json`:
one setting per output folder. **An output folder only deletes originals that it replaced itself**
(the manifest records where the compressed copy came from). So a second output folder with a shorter
period can never delete your originals. The update in 1.7 carries your current period over and shows
it; if `sources.json` is lost, the setting is off and nothing is deleted. Damaged manifest: the run refuses to start if one of its
games is affected. Removing a source folder that still holds originals stops scanning it, but it
stays listed on the Quarantine page until they are restored or deleted.

**The vault** stays a cache and a log. Entries are found by the clip's full path, which does not
change, so the probe cache and the "did not get smaller" memory survive. One new migration step:

```sql
ALTER TABLE outcomes  ADD COLUMN source_path TEXT;   -- full path of the clip
ALTER TABLE outcomes  ADD COLUMN game_folder TEXT;
ALTER TABLE snapshots ADD COLUMN game_folder TEXT;
```

Old rows keep NULL there and are read the old way (`source_root` + `relative`). New rows leave
`source_root` empty. **Snapshots become per game:** a run stores one for every game it saw
completely. Today only a run over the whole library stores any, so choosing games would leave the
statistics empty. The history adds up the last known numbers of each game at each date.

### 1.7 One-time update of old output folders

Opening an output folder with a `library-root` file shows [this dialog](after/19-dialog-update-output-folder-light.png)
(CLI: `clipdump migrate`). It shows the detected kind of the old root, which you can correct:

- The old root was a **collection:** games are already in their own folders. Only loose clips move,
  often none.
- The old root was a **game folder** (your case, `Captures\Apex Legends`): every copy moves one
  level down, from `out\x.mp4` to `out\Apex Legends\x.mp4`.

How it works:

1. **Plan (changes nothing).** Takes videos in the output folder that belong to a clip with the same
   mtime, or carry clipdump's `compress` tag (for copies whose original you deleted yourself).
   Anything else, such as your own files or trims, stays and is listed. So does a copy whose target
   already exists.
2. **Ask.** Number of copies, before and after, full list. A plain button is enough here, not a typed
   word: no original is touched, nothing is deleted, and it can be undone by moving the files back.
3. **Move,** under the output folder's lock. Every move is a rename inside the output folder that
   refuses an existing target (`outputs.move_new`) and keeps the mtime. Deepest files go first, so a
   game folder that contains a folder of its own name cannot collide with itself (in my model, plain
   order would have hit a taken path in 1 of 20 trees).
4. **Finish.** The plan is written to `.clipdump\migration.json` before the first move, and
   `sources.json` after the last. After a crash or power cut, the next start continues: each file is
   either still at the old path or already at the new one.

**"Not now"** leaves everything as it is. You can look around and restore originals, but compress,
replace and automatic deleting stay off for this output folder until it is updated, because they
would mix two layouts. Sources, quarantine folders and manifests are never changed by the update.

---

## 2. Invariants that change

Invariants 1, 3, 4, 5, 6, 7, 9, 10 and 11 keep their wording. In particular **7 (typed confirmation
on every run) is unchanged.** New text in bold.

**Invariant 2**, new:
> Encodes write `<name>.partial`; only `commit_output` renames to the final name, only after
> verification passed, and never over an existing file. **The only other thing that moves a finished
> output inside the output folder is a confirmed layout move (the one-time update, or an edit of the
> source folders); it never overwrites, never leaves the output folder and never touches a source.**
> A final file counts as done only if its mtime_ns matches the source's (2 s on FAT/exFAT output
> volumes) and its duration is within 0.5 s; any other existing file is a conflict, never overwritten
> or deleted.

**Invariant 8**, new:
> Replacement never deletes immediately: the original moves into an app-managed quarantine folder
> **inside its own game folder** first. Auto-purge only happens if the user explicitly set a retention
> period (days); with none set, nothing is ever auto-deleted. **The period is set per output folder
> and applies only to originals replaced from that output folder.** Purge runs when a clipdump command
> that works on **the output folder** runs (`compress`, `replace`, `quarantine`, `purge`; never
> `restore`), and it reports what it removed. Right before deleting an original it checks the
> replacement again: same size as when it was put in place, the original's mtime and duration (as
> resume does), and the `clipdump` tag. If any check fails, the original is kept.

**Invariant 12**, new last sentence:
> `compress` never re-encodes a tagged file or a path that **the manifest of any quarantine folder
> known for its game** lists as a replacement.

**Invariant 13**, added:
> **An output path depends only on the clip: `<out>\<game folder name>\<path inside the game folder>`.
> It is the same whichever source folder the clip was reached through. Two different source files never
> map to one output: game folders with the same name get different output names chosen by the user, and
> clips that would still collide are reported as conflicts. `sources.json` records the folders and
> names; it is never used to decide whether a clip is done.**

Not an invariant but a rule in CLAUDE.md that changes: QSettings remembers the last output folder and
choices. The list of source folders lives in `sources.json`, so the app and the CLI share it.

---

## 3. Navigation

| Order | Page | Purpose (shown under the title) | Was |
|-------|------|----------------------------------|-----|
| 1 | **Overview** | Where your clips stand, game by game. | Library |
| 2 | **Compress** | Makes smaller copies in your output folder. Your originals are never changed here. | Compress |
| 3 | **Edit clips** | Cut a clip, make it small enough to share, or join several. Always makes a new file. | Clip tools |
| 4 | **Quarantine** | Swap originals for their compressed copies, and get them back if you change your mind. | Quarantine |
| 5 | **Savings** | What compressing has saved, per game and over time. | Stats |
| – | **Folders** (bottom) | Which folders clipdump reads, and where it writes compressed copies. | box on Library |

The order follows the work: look, compress, use, replace, result. Folders sits apart because you need
it once. The app opens on Folders until a source and an output folder exist, then on Overview.

Words that change everywhere in the app (the CLI keeps its command names):

| Today | New |
|-------|-----|
| library, library root | your clips / source folder / game folder / collection |
| output, output file | compressed copy |
| est. saving | can still save (estimate) |
| potential saving | split into "saved so far" and "waiting for you" |
| larger | did not get smaller, kept as is |
| skipped | already small enough |
| conflict | blocked: another file is in the way |
| retention period / purge | delete held originals after … days |
| SSIM threshold | minimum similarity (under More settings) |
| export under a size cap / compile | make small enough to share / join clips |

---

## 4. Pages

### Folders and setup

[First start](after/01-folders-first-start-light.png) ·
[add a collection](after/02-dialog-add-collection-light.png) ·
[not sure](after/03-dialog-add-unsure-light.png) ·
[same name](after/04-dialog-same-name-light.png) · [set up](after/05-folders-light.png)

1. "Where are your clips?" explains game folder and collection with one example each. **Add a
   folder…** opens the Windows folder picker, then the dialog with the detected kind, the reason, and
   *which games this gives and where their copies go*.
2. "Where should compressed copies go?" asks for an empty folder, or one already used with clipdump.
   It warns if the folder is on another drive than the clips (replacing is not possible then), if
   space is low, or if it holds files clipdump did not make. The clip folder itself is refused.
3. **Scan my clips** opens the Overview.

Later, each folder is a card with its path, its kind as a drop-down, what was found, Open and Remove.
Remove only forgets the folder; the button's question says that no file is touched.

### Overview

[Many games](after/06-overview-many-games-light.png) · [one game](after/07-overview-one-game-light.png) ·
[inside a game](after/08-overview-game-details-light.png) · [small window](after/09-overview-small-window-light.png)

- **One list** replaces table plus chart: checkbox, name, size bar with the compressed part, clips,
  compressed %, saved, can still save, problems. Games from all folders together, with a search field
  and a folder filter.
- **Tick games, press "Compress 3 games".** Compress opens with exactly those. The bar at the bottom
  always says what is selected and what it could save.
- **Few games:** the list is only as high as its rows, and with a single game its clips are listed
  right below. This is your 180-clip case.
- **Opening a game** shows its clips with status filters (All, Not compressed, Compressed, Problems).
  Single clips can be ticked there. "‹ All games" goes back, with the selection kept.
- The page refreshes itself after compress, replace and restore. "Scan again" is for changes made
  outside clipdump. During a scan the old list stays visible, and cancelling keeps it.

### Compress

[Ready](after/10-compress-ready-light.png) · [running](after/11-compress-running-light.png)

- Before a run: the chosen games, where copies go, and the quality, each with its estimated saving.
  Nothing is preselected unless you came from the Overview. Audio, minimum similarity and retry move
  to **More settings**, with today's defaults.
- During a run the settings make room for progress: all clips, this clip, four numbers, and the
  results, with a "Problems" filter instead of the separate text box.
- Afterwards the same page shows the summary and two next steps: "See what can be replaced" and
  "Compress more".
- Quality names: Smallest files (`archive`), Balanced (`balanced`), Best quality (`quality`).

### Edit clips

[Cut or share](after/12-edit-cut-or-share-light.png) · [join](after/13-edit-join-light.png)

- One flow instead of two boxes: set the part to keep, then choose **Same quality** (lossless from
  the nearest keyframe, or exact to the frame) or **Small enough to share** (Discord and other
  sizes). One button, "Save new clip…".
- The preview gets the space. Mark buttons sit under the timeline and name their key.
- Join shows length, picture size and codec per clip, names the clip that prevents a lossless join,
  and shows the format only if a size limit is set.
- When done: "Open" and "Show in folder" for the new file.

### Quarantine

[Ready to replace](after/14-quarantine-ready-light.png) · [held originals](after/15-quarantine-held-light.png) ·
[confirmation](after/16-dialog-replace-light.png)

- Two views instead of two half-width columns. The first fills itself when opened (no "Find"
  button), is grouped by game, and can be limited by ticking games. Opening a game lists its clips.
- Three short steps explain what happens to the originals, and reflect your own delete setting.
- Held originals: what is held, restored and deleted so far, the delete setting in one sentence with
  the next date, and the list with checkboxes for restoring.
- The replace dialog shows the required numbers as a list, plus the delete setting. **The typed word
  is unchanged**, in this dialog and when a new period would delete originals at once.

### Savings

[Per game](after/17-savings-per-game-light.png) · [runs](after/18-savings-runs-light.png)
(the whole page; it scrolls in the app). Filters for folder and game apply to everything on it.

| Number | Meaning | Comes from |
|--------|---------|------------|
| Saved so far | originals minus their compressed copies | last scan, quarantine manifests |
| Already free on your disk | the part whose originals were replaced *and* deleted | manifests |
| Waiting for you | the part that becomes free once originals are replaced and deleted | last scan, manifests |
| Can still save (estimate) | clips not compressed yet, at the chosen quality | last scan |
| Average size reduction | 1 − compressed size ÷ original size, over all compressed clips | same as Saved so far |
| Clips by status | six states that add up to all clips | last scan |
| Time spent compressing | encoding plus checking, over all runs | vault |
| Runs | when, which games, clips, saved, time, quality, encoder, result | vault |

The first is always the sum of the next two. The page says when it was last scanned. Without a vault,
the numbers from the vault read "not recorded" and the rest still works. The vault stays a log: nothing
here decides what counts as done.

---

## 5. CLI changes

| Command | Change |
|---------|--------|
| `clipdump sources --out <dir>` | new: list the source folders and the games they give |
| `clipdump sources add <folder> --out <dir> [--as game\|collection] [--name <name>]` | new: shows the detected kind and asks; without a terminal it refuses when not sure, and `--as` answers |
| `clipdump sources remove <folder> --out <dir>` | new |
| `clipdump migrate --out <dir> [--dry-run]` | new: the one-time update; asks |
| `clipdump compress [<path>…] --out <dir>` | paths become optional (default: all sources) and may be several games or files. An unknown folder is added as above; an unknown single file uses its own folder as the game folder, and says so |
| `--library-root <dir>` | kept for one version: means "add this folder as a collection", with a note |
| `clipdump replace --game <name>` | new option, repeatable |
| `clipdump stats` | all folders together; `--source <folder>` limits it; the numbers of the Savings page |

Exit codes stay the same. An output folder with the old layout makes `compress` and `replace` stop with
exit code 2 and name the `migrate` command, so scheduled runs cannot mix layouts.

---

## 6. Order of work and tests

Each step is a commit series that leaves the app working, with tests alongside.

1. `core/sources.py`: rule, detection, marker file. Property tests with random folder trees (the model
   mentioned in 1.1, rewritten as pytest, no new dependency).
2. The update of old output folders, with a simulated crash after every single step.
3. `scan`, `batch`, `overview` and `VideoFile` on the new model; per-game snapshots; vault migration
   tested on a copy of a real v0.4 vault.
4. Quarantine: folder per game, old places still read, one confirmation over several games, restore
   after an update, delete limited to the own output folder.
5. CLI.
6. `gui/theme.py` and shared widgets (table, tiles, bottom bar), with the contrast table as a test and a
   test that no text is cut at 1080 × 720, in light and dark.
7. Pages: Folders, Overview, Compress, Quarantine, Savings, Edit clips.
8. Your test on real clips, starting with a *copy* of an old output folder.

**Risk:** steps 2 and 4 are the ones that move files. They use only renames that refuse an existing
target, and write down the plan before the first move.

**Known limits that stay:** renaming a game folder on disk makes it a new game (its copies must be
renamed by hand too); replace needs the output folder on the same drive as the clips; exact frame
stepping and packaging are v0.6.

---

## 7. Decisions for you

My recommendation is listed first in each case; "approve" means all of these.

1. **Quarantine per game folder** (1.6). The alternative is one per source folder: fewer hidden
   folders, but where a clip ends up then depends on how it was reached.
2. **The days setting per output folder, limited to its own replacements** (1.6).
3. **Loose clips in a collection** become one game named after the collection. The alternative is to
   flag them and not compress them.
4. **"Not now" on the update switches compress and replace off** for that output folder (1.7). The
   alternative, supporting both layouts side by side, is much more code in the riskiest place.
5. **Fusion with our own colors** instead of the Windows 11 look and your accent color.
6. **The four changed invariants** in section 2 (2, 8, 12, and the new 13).
7. **The page name "Savings".** "Statistics" or "History" would also work.
