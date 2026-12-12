# Heuristic review of the v0.4 app

Every page of the current app against Nielsen's 10 usability heuristics. The app was driven for
real: scan, compress (5 clips, Intel QSV), replace, stats, then the switch to the parent folder,
on copies of the clips in `C:\clipdump-test\clips`. Screenshots are in [`before/`](before/).

**About the screenshots.** They are rendered offscreen with the Windows 11 Qt style, as on your
PC. Qt cannot read the Windows theme offscreen, so the dark colors and your accent were set by
hand from your screenshot. Borders look a little brighter than on your screen; layout, texts and
truncation are real. The clip preview stays black because offscreen Qt shows no video.

**Severity:** 4 = blocks the task, 3 = major, 2 = minor, 1 = cosmetic.

The heuristics: **H1** visibility of status, **H2** match with the real world, **H3** control and
freedom, **H4** consistency, **H5** error prevention, **H6** recognition over recall, **H7**
efficiency, **H8** minimalist design, **H9** error recovery, **H10** help.

## The five that matter most

| # | Problem | Severity | Fixed by (see [proposal.md](proposal.md)) |
|---|---------|----------|------|
| 1 | Choosing the parent folder is an error, and the message offers a CLI flag (`--library-root`) that does not exist in the app | 4 | Output paths that depend on the clip, not on the folder picked |
| 2 | Nothing explains what folder to pick, or what the choice means for the output | 4 | Folders page with game folder / collection and a preview of the result |
| 3 | You cannot choose several games where you see them; selection lives on another page, where everything starts ticked | 3 | Checkboxes and "Compress 3 games" on the Overview |
| 4 | Pages show old facts as if they were current (after compressing, and after replacing) | 3 | Pages update themselves after every run |
| 5 | Numbers are hard to understand: "Potential saving", "Larger", `-` for zero, and nothing about disk space really freed | 3 | Savings page with plain labels |

## Library

![Library, one game](before/library-one-game.png)

| H | Problem | Sev. |
|---|---------|------|
| H2 | "Library" does not say what the page is for. "Library root" in the status line is an internal idea the user never chose. | 3 |
| H10, H5 | First start ([screenshot](before/library-first-start.png)): two empty fields and the hint "The folder your clips are in". A game folder and the folder above it both fit that text, but lead to different output paths, and the first one picked becomes permanent. | 4 |
| H9, H3 | Switching to the parent fails ([dialog](before/dialog-outside-library-root.png)): "outside this output folder's library root … pass `--library-root`". Both suggested ways out mean giving up the choice or starting a new output folder. | 4 |
| H3 | After that error the last good scan is gone and the tables are empty ([screenshot](before/library-after-error.png)). | 3 |
| H7 | A game row cannot be ticked or sent to Compress. Double-click only lists its files. | 3 |
| H4 | Selection paints each cell as its own rounded box, in a bright accent color, so one row reads as eight buttons. The Windows 11 style does this; the table itself already selects rows. | 2 |
| H8 | One game takes half the window: an empty table, plus a chart repeating the name and size from that table. | 3 |
| H8, H6 | Cells have almost no padding, so text touches the lines. On your library "Apex…ends" and "22…MB" were cut while "Skipped" and "Detail" had hundreds of unused pixels, because the last column takes the spare width. | 3 |
| H2 | "Larger" and "Skipped" are states of the program, not words for what happened to a clip. | 2 |
| H1 | `-` means zero in one column and "unknown" in another. | 2 |
| H6 | Estimates depend on the preset chosen on another page. The hint says so, but not which preset it is. | 2 |
| H10 | "Double-click a game to list its files" is the only sign that this is possible, and it disappears after the first use. | 2 |

## Compress

![Compress, running](before/compress-running.png)

| H | Problem | Sev. |
|---|---------|------|
| H1 | After a finished run the list still says "0/5 done" and "not compressed" ([screenshot](before/compress-finished.png)). Only a new scan on another page updates it. | 3 |
| H5, H7 | Every clip starts ticked. With 50 games, choosing three means "Select none" first, then finding them in a tree. | 3 |
| H8 | Settings, selection, progress, results, summary and a failure log are always on screen. Half of it is empty before a run and the other half is disabled during one. | 3 |
| H2 | "Minimum SSIM 0.950", "qsv (hevc_qsv)" and "Retry files whose output was not smaller" sit beside the preset as if equally important. | 2 |
| H6 | What a preset means ("balanced", "archive") is only in a tooltip, and nothing shows what each one would save. | 2 |
| H6 | File names in the tree are cut at the end, exactly where ReLive puts the part that differs. | 2 |
| H1 | The two progress bars are 3 px lines with their text at the far end. | 2 |
| H4 | "Start" is not marked as the main action; it looks the same as "Preview". | 2 |
| H9 | A failure appears in the table *and* in a separate text box, with no way to show only the problems. | 2 |

Good, and kept: the promise that originals are not changed, Preview, and cancelling without
leaving a partial file.

## Clip tools

![Clip tools](before/clip-tools-trim-export.png)

| H | Problem | Sev. |
|---|---------|------|
| H2 | "Clip tools", "Compile" and "Export under a size cap" are the program's words. People want to cut a clip, share it on Discord, or join clips. | 2 |
| H8 | Trim and export are both fully open, with two similar buttons ("Trim…", "Export…"), although you do one at a time. | 2 |
| H8 | The video touches the panel edges; the side panel starts right against it. | 2 |
| H1 | The result appears as one line under the progress bar, with no way to open the new file or its folder. | 2 |
| H6 | Compile ([screenshot](before/clip-tools-compile.png)) lists names only. Length, resolution and codec decide whether the join is lossless but are not shown. | 2 |
| H4 | "Codec (with a size cap)" is enabled although it does nothing without a cap. | 2 |
| H6 | Re-encodes use the preset and encoder of the Compress page. | 2 |

Good, and kept: I and O keys, the plan that updates while you mark, and the exact keyframe note.

## Quarantine

![Quarantine after replacing](before/quarantine-held.png)

| H | Problem | Sev. |
|---|---------|------|
| H1 | After replacing 5 of 5, the left side still says "5 original(s), 799.4 MB, can be replaced" above an empty table. | 3 |
| H8 | Two tasks (replace, restore) and a setting (retention) share one screen, so both tables are narrow. | 3 |
| H7 | Replace is all or nothing: no way to choose games or files. | 3 |
| H1 | You must press "Find replaceable originals" before the page shows anything useful. | 2 |
| H2 | "Retention" and "Purge now" are storage-admin words, and "until a retention period you set has passed" is hard to follow. | 2 |
| H10 | Two full paths at the top take the best place on the page and answer no question. | 1 |

The replace dialog ([screenshot](before/dialog-replace.png)) has the right content, but as one
paragraph: the three numbers that matter (files, size, space freed) have to be picked out of it.

## Stats

![Stats](before/stats.png)

| H | Problem | Sev. |
|---|---------|------|
| H2, H10 | "Potential saving" hides the main fact: the space is not free yet, because the originals are still there. | 3 |
| H1 | After a replace, the numbers do not change until the next complete compress run, so space that was won is never shown. | 3 |
| H3 | Only the library folder of the latest snapshot can be shown. The app mentions "snapshots for 2 other folders" but offers no way to see them. | 3 |
| H1 | A run on a *selection* writes no snapshot. Once you can choose games, the page would hardly ever update. | 3 |
| H6 | Missing: average size reduction, time spent, runs and what they did, space really freed, files per status. | 3 |
| H8 | With one snapshot the chart is two dots on an empty grid, and the same numbers appear in the table, the total line, the chart and the history table. | 2 |
| H8 | The "Change" heading is cut off and the table needs a horizontal scroll bar. | 2 |

## Everywhere

| H | Problem | Sev. |
|---|---------|------|
| H4 | The style follows the PC: the same page looks different on Windows 10, Windows 11 and in the tests. | 3 |
| H4 | Group boxes, splitters, tabs and tables each have their own spacing (0, 4, 8 and 11 px). | 2 |
| H2 | `file(s)`, `original(s)`, `day(s)`: the program could count. | 1 |
| H8 | Headings are only 1.4 times the normal text, so pages have no clear starting point. | 2 |
| H7 | No search in any table, and no shortcuts between pages. | 2 |
