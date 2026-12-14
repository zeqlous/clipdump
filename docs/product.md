# clipdump: the product

Read in every run. Product feedback from the author goes here in the same run.

## Who it is for
Anyone with a large library of game clips, from any games: their recorder filled a drive and they want the space
back, or they want to send one moment to friends. They need not know what a codec or bitrate is, or ever open a
terminal.

## What it should feel like
Calm and clear: it says where things stand, what it is about to do and what happened, in plain words. Nothing
starts, moves or disappears unless the user asked.

It is a workflow, not a set of features. A clip's journey has four steps: add clips, review the library, compress,
free up space. The app always shows where the user is, each step's state and what comes next. Editing clips is a
separate tool; folders and settings are configuration.

## One library
The app has **one main output folder**, the library, with one folder per game title holding that game's clips from
every source folder. (Decided for v0.6, 2026-12-12; built in 0.6.0.)

- Folders with exactly the same name (ignoring case) belong together. Similar names are only suggested, and merged
  when the user confirms.
- A wrong suggestion is worse than a missing one. A longer title is another game (`Deep Rock Galactic Survivor`);
  only a label at the end (`Valheim modded`) is worth a "Maybe". A suggested name never starts with a tag such as
  `(X)` or `[PC]`.
- A folder taken off the list keeps its name: merging another game into that name stays refused.
- A recorder's temporary folder (Radeon ReLive's `replay_cache`) is not a game.
- Two different clips that would get the same place are shown as a conflict, never overwritten.
- The app continues the library; it does not ask which one to open. The folder is shown and changed in the
  configuration. The command line can work on any folder.
- The folder is suggested on the clips' drive, never in the program's own folder, showing free space next to the
  space the copies need.

## UX principles
1. **Continues where the user left off, never scans on its own.** Start points to the next step; the last scan is
   shown with its date.
2. **Nothing cramped or cut off.** Every label, button and table cell fits at the smallest window size, light and
   dark.
3. **Explain what the user is choosing** before they choose it (for example game folder versus collection), with an
   example.
4. **Guide, don't leave them guessing.** Show the selection's length, how good it will look at a size limit and
   what length still looks good; say what is missing before something can start.
5. **Smooth preview.** Playing and dragging must not stutter. Where it may (very long recordings), say so and offer
   a precise way that works (typed times). The player looks like any other: one timeline, one row of controls,
   rarer actions in a menu and on keys.
6. **Safe by default.** Originals are only read unless the user opts in and confirms that time. New files never
   overwrite existing ones.
7. **Neutral examples.** Examples name varied games; none stands for "a game".
8. **One Undo.** One action gives the original back and removes clipdump's copy, never "go to quarantine first".
   It asks once, with files and sizes; only replace and purge need a typed word. Removed copies go to the Recycle
   Bin.
9. **"Don't compress this again"** can be said for a clip or a game, and taken back.

## Non-goals
- A full video editor (effects, titles, transitions, multiple tracks, timelines of many clips). Cutting, shrinking
  and joining are enough.
- Cloud features: no accounts, uploads, syncing or online sharing. Everything stays on the PC.
