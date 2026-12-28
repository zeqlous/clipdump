# Design system

One set of rules for every page. The pages follow exactly these values; `tests/gui/test_theme.py`
and the layout tests hold them to it.

## One Qt style

**Fusion on every PC, plus one palette and one stylesheet** (`gui/theme.py`), light and dark.
Fusion is part of Qt, looks the same on Windows 10, Windows 11 and in offscreen tests, and follows
our palette. The Windows 11 style is what paints every selected cell as its own rounded box, and it
takes its colors from the PC, so contrast could not be promised. Cost: the app no longer picks up
your Windows accent color. It follows the Windows light/dark setting, also while running.

Colors exist only in `theme.py`. No page sets a color or font size of its own. Spacing
comes from the constants in `theme.py`; only a few fields get a fixed width where they are made.

## Spacing: 8 px grid

| Step | Use |
|------|-----|
| 4 | Between a label and its value or field |
| 8 | Between controls in a row, between related lines |
| 12 | Between a section heading and its content; inside small boxes |
| 16 | Inside cards; between cards side by side |
| 24 | Between sections; page top and bottom; inside dialogs |
| 32 | Page left and right |

- Sidebar 232 px wide, its entries 40 px high (the steps 48) with 12 px text inset.
- Every page is built the same way: title, one-line purpose, content, and (if the page has an
  action) a bar fixed at the bottom with *what is selected* on the left and the action on the right.
- **One filled button per page**, bottom right. Everything else is outlined or a link. Home has two,
  one for each of its choices, because neither is the usual one.
- Cards: 1 px border, 8 px corners. No group boxes with a title in the border, no nested cards.
- Design size 1280 × 800, minimum 1080 × 720. Pages taller than the window scroll as a whole.

## Control sizes

| Control | Size |
|---------|------|
| Button, text field, drop-down | 32 px high, 16 px text inset for buttons, 10 px for fields, 6 px corners |
| Drop-down list | 32 px per item; up to 10 items show without scrolling |
| Checkbox, radio button | 18 px box; the click area is the whole row or label, at least 32 px high |
| Segmented switch (tabs inside a page) | 36 px |
| Table header / row | 36 px / 40 px (32 px in dialogs) |
| Progress bar, inline size bar | 8 px / 10 px |

Buttons are as wide as their text. Nothing has a fixed width that could cut a translation.

## Type

Segoe UI, sizes in px at 100% scaling (Qt scales them with Windows).

| Role | Size | Weight | Use |
|------|------|--------|-----|
| Title | 24 | 600 | Page and dialog titles |
| Figure | 24 | 600 | The number in a stat tile |
| Section | 16 | 600 | Section headings |
| Strong | 14 | 600 | Key facts, the selected page |
| Body | 14 | 400 | Everything else, table cells |
| Small | 12 | 400 (600 in table headers) | Captions and help, never the only place for something important |

Wording: sentence case, no `(s)`, plain words (see the word list in [proposal.md](../history/v0.5-proposal.md)).
Dates as `2026-12-09 22:14`.

## Color

| Token | Light | Dark | Use |
|-------|-------|------|-----|
| page | `#F4F6F7` | `#15181A` | Window background |
| surface | `#FFFFFF` | `#1E2326` | Cards, tables, sidebar |
| hover | `#EDF1F2` | `#282E32` | Row or button under the pointer |
| sunken | `#E3E8EA` | `#343C40` | Empty part of a progress bar, switch background |
| border / grid | `#D3D9DC` / `#E1E6E8` | `#363E43` / `#2E3539` | Card outline / lines between rows |
| control | `#79838A` | `#7D888E` | Outline of fields, buttons, checkboxes |
| text / text2 | `#15191B` / `#525B61` | `#F0F3F4` / `#AAB4B9` | Main / secondary text |
| accent | `#0B706B` | `#55CFC3` | Main button, ticked box, focus ring, links |
| soft | `#D6EDEA` | `#17423F` | Selected row, selected page |
| good / warn / error | `#1A6B3A` / `#855000` / `#B3261E` | `#6FCF8E` / `#F2B65C` / `#FF8F85` | Status text |
| warn background | `#FBF0DC` | `#3A2F1B` | "Please check" box |
| bar: compressed / rest | `#008C78` / `#B4BEC3` | `#1FA59A` / `#59646A` | Inline size bars |
| chart: second line | `#E06320` | `#E76624` | Size on disk in the history chart |

Contrast, calculated for every background the color is used on (worst case shown). WCAG AA asks
4.5:1 for text and 3:1 for controls and graphics. All pass:

| What | Needs | Light | Dark |
|------|-------|-------|------|
| Body text | 4.5 | 14.46 | 9.98 |
| Secondary text | 4.5 | 5.67 | 5.27 |
| Accent as text or link | 4.5 | 4.84 | 5.88 |
| Main button label | 4.5 | 5.93 | 8.91 |
| Good / warning / error text | 4.5 | 5.35 / 5.46 / 5.34 | 5.82 / 6.16 / 5.04 |
| Outline of a control | 3.0 | 3.57 | 4.37 |
| Focus ring, ticked box | 3.0 | 5.47 | 8.39 |
| Bar, compressed part | 3.0 | 3.42 | 3.66 |

Two deliberate exceptions, both allowed by WCAG: disabled controls, and the gray "rest" part of a
size bar (its value is always printed beside it). The two chart colors also pass a color-blindness
check in both themes, and `tests/gui/test_theme.py` keeps the table above true.

**Color never carries a meaning alone.** A status is always a word. Error red is only for things
that need you.

## Tables

1. **Selecting:** a click anywhere on a row selects the whole row: one continuous `soft`
   background, a 3 px accent line at the left, no boxes around cells. Shift+click selects a range.
   Where several items can be chosen, the first column is a checkbox and *the checkbox is the
   selection*: there is only one idea of "selected". Space toggles the current row, Ctrl+A all.
2. **Opening:** double-click or Enter opens a game's page. A `›` appears under the pointer.
3. **Column widths:** numbers, dates, codecs and statuses are exactly as wide as their longest
   value or heading, measured after filling. They are never cut. The one name column takes all
   remaining space.
4. **Cutting text:** only the name column may shorten text, in the middle, and only when the window
   is too narrow. The full name is in the tooltip.
5. **Narrow windows:** columns disappear in a fixed order instead of being squeezed (Overview:
   Saved, then Clips).
6. **Zero is `0`.** A dash is never used. Something unknown is written as a word ("not measured").
7. Numbers are right-aligned, and so is their heading; text is left-aligned, and so is its heading.
8. Lines between rows only. No vertical lines, no striped rows.
9. **Height:** a table with few rows is only as high as its rows. A long one fills the page and
   scrolls.
10. A click on a heading sorts. The sorted column shows ▾ or ▴. The order is remembered.

## Charts and bars

- A bar's length is the game's size compared with the largest game. The colored part is what is
  already compressed, with a 2 px gap between the parts. The size is printed beside it.
- The history chart has one axis (GB), 2 px lines, thin grid lines, a legend, the latest value at
  the end of each line, and the exact values on hover. The same numbers are in the Runs table.
- With fewer than 3 points there is no chart, but a sentence saying when it will appear.

## Sidebar

1. It shows the pages of one area: Storage optimization or Clip editing. Its name is at the top, the
   switch to the other one at the bottom, with a line above it for work that runs over there.
2. **The open page is the only strong mark:** a 4 px accent bar at the left, a `soft` background and a
   bold name. The tint alone is too pale to be seen (1.2 to 1); the bar has 4.8 to 1 or more.
3. **Badges are outlines, never filled:** grey number (not started), teal number (next), teal arc
   (running), teal tick (done), amber number (needs you). The line below says the same in words.
4. A page that is not in the sidebar highlights the entry it belongs to (Manage folders: step 1).
5. Home belongs to neither area, so it has no sidebar. The link *Home* at the top left leads there.

## Timeline

1. The timeline and what acts on it are one card, without reserved empty space:
   - The first row mirrors the timeline: *Start here* at the left, Play (round, larger) exactly in the
     middle with 5 seconds back and forward beside it, *End here* at the right.
   - The second row is for finer work: *Play part* and *Clear*, one frame back and forward around the
     time, *All keys*.
   - The last line explains what the pointer is on, or shows the whole clip while zoomed. The zoom
     buttons are beside it, not among the playing buttons.
   - No "..." menu: an action has a button, or it is in *All keys*, which lists every one.
2. **Handles are always there**, at the clip's own ends while nothing is marked. They lie outside the
   part to keep, so the playhead never covers one; the playhead is taken by its grip in the ruler.
3. **Cursors:** sideways arrows on a handle, open hand on the playhead (closed while held), pointing
   hand on the track. No clip open: the usual arrow, and nothing reacts.
4. A label over the ruler gives the exact time of what is pointed at or dragged. The line below says
   what a press does, also for every button, with its key.
5. The icons of *Start here* and *End here* look like the handles. With the pointer on one of them,
   the timeline shows the handle where it would go.

## Keyboard and focus

Every control can be reached with Tab and shows a 2 px accent ring. In the sidebar, Tab goes to the
open page's entry; Up and Down move the ring, Enter or Space opens. Pages have no shortcuts of their
own. Ctrl+F goes to the search field, Esc closes a dialog without doing anything. In the replace and
delete dialogs Enter still means *Cancel* until the word is typed, as today.
