# clipdump: the product

Read this in every run. When the author gives product feedback, update it in the same run.

## Who it is for

Anyone with a large library of game clips, from any games: someone whose recorder has filled a
drive and who wants the space back, or who wants to cut one moment out and send it to friends.
They should not need to know what a codec or a bitrate is, or ever open a terminal.

## What it should feel like

Calm and clear. It says where things stand, what it is about to do and what happened, in plain
words. It never surprises: nothing starts, moves or disappears unless the user asked for it.

It does two separate things, and says so in these words: **Storage optimization** and **Clip
editing**. People open it for one or the other; the author often only wants to cut a clip and make it
small. So the two never share a sidebar, neither gets in the way of the other, and opening the app
offers both on **Home**, unless the user chose one of them in Settings.

Storage optimization is a workflow, not a set of features. A clip's journey has four steps: add
clips, review the library, compress, free up space. The app always shows where the user is, what each
step's state is and what comes next. Managing folders is a part of step 1, not a page beside the
steps. Clip editing has no steps and needs no library.

## One library

The app has **one main output folder**, the library. In it, every game title has one folder that
holds that game's clips from every source folder, wherever they were recorded.

- Folders with exactly the same name (ignoring case) belong together. Similar names are suggested,
  and merged only when the user confirms.
- A wrong suggestion is worse than a missing one. A longer title is another game (`Deep Rock
  Galactic Survivor`); only a label at the end (`Valheim modded`) is worth a "Maybe". A suggested
  name never starts with a tag such as `(X)` or `[PC]`.
- A folder taken off the list keeps its name: merging another game into that name stays refused.
- A recorder's temporary folder (Radeon ReLive's `replay_cache`) is not a game.
- Two different clips that would get the same place are shown as a conflict, never overwritten.
- The app continues the library; it does not ask which one to open. The folder is shown on
  the summary and changed under Manage folders (step 1). The command line can still work on any folder.
- It is suggested on the same drive as the clips, never in the program's own folder, with the free
  space next to the space the copies need.

(Author's decisions for v0.6, 2026-12-12; `docs/ux/v0.6-proposal.md`. The steps and the one
library and merging in the app are all built, as of 0.6.0. The two areas: 2026-12-27,
`docs/ux/v0.7-proposal.md`.)

## UX principles

1. **Continues where the user left off, and never scans on its own.** The summary points to the next step;
   the last scan is shown with its date, and scanning happens when asked. Home offers the last clip
   with its marks, and the window comes back where it was. Closing while work runs asks first.
   Questions about the library wait until Storage optimization is opened.
2. **Nothing cramped or cut off.** Every label, button and table cell fits at the smallest window
   size, in light and dark.
3. **Explain what the user is choosing.** A choice says what it means before it is made (for
   example game folder versus collection), with an example.
4. **Guide, don't leave them guessing.** Show the length of the selection, how good it will look
   at a size limit and how long still looks good; say what is missing before something can start.
5. **Smooth preview.** Playing and dragging through a clip must not stutter. Where it may (very
   long recordings), say so and offer a precise way that works (typed times). The timeline can
   be learned by moving the mouse over it: the cursor, a time label and a line of words say what a
   press does before it is made; the ends to pull are always there; and the buttons that act on it
   are right under it, in the same panel. Actions are
   not hidden behind a "...": they have a button, or are listed with their key under *All keys*.
6. **Safe by default.** Originals are only read, unless the user opts in and confirms it that
   time. New files never overwrite existing ones.
7. **Neutral examples.** Examples name varied games; none of them stands for "a game".

8. **One Undo.** Undoing a clip gives the original back and removes clipdump's copy in one action,
   never "go to quarantine first". It asks once, with files and sizes; only replace and purge need a
   typed word. Removed copies go to the Recycle Bin.
9. **"Don't compress this again"** can be said for a clip or a game, and taken back.
10. **One highlight.** The open page is the only thing in the sidebar that is strongly marked. A
    step's state (next, running, done) must never look like "you are here".

## Non-goals

- A full video editor: no effects, titles, transitions, multiple tracks or timelines of many clips.
  Cutting, shrinking and joining are enough.
- Cloud features: no accounts, uploads, syncing or online sharing. Everything stays on the PC.
