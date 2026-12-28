"""Overview page: where every game and clip stands, and choosing what to compress.

Reads only: a scan never writes anything into your folders (see core/overview.py). The page
never scans just because it is opened: it shows the last scan, and "Scan now" looks again. After
a run that wrote or moved files, a list that is on screen is brought up to date.
"""

from __future__ import annotations

from collections.abc import Hashable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QSizePolicy

from clipdump.core.cancel import CancelToken
from clipdump.core.overview import (
    FileState,
    FileStatus,
    GameOverview,
    LibraryOverview,
    build_overview,
    work_in,
)
from clipdump.core.presets import get_preset
from clipdump.core.sources import Layout
from clipdump.core.stats import savings_of
from clipdump.core.units import format_bitrate, format_size
from clipdump.core.vault import Vault, default_vault_path
from clipdump.gui import dialogs
from clipdump.gui.clip_actions import ClipActions, Targets, targets_of
from clipdump.gui.controls import (
    Segments,
    Tile,
    button,
    clear_layout,
    column,
    combo,
    field,
    holder,
    legend,
    notice,
    progress_bar,
    row,
    text,
    tiles,
)
from clipdump.gui.pages.base import ActionBar, NextCard, Page
from clipdump.gui.pages.folder_base import link_lines
from clipdump.gui.session import Session
from clipdump.gui.steps import NAMES, Step, following, game_folders
from clipdump.gui.table import ROW_IN_DIALOG, Cell, Column, Row, Table, table_card
from clipdump.gui.tasks import Report
from clipdump.gui.theme import L, M, S
from clipdump.gui.words import STATES, codec, moment, plural, size

PURPOSE = "Where your clips stand, game by game. Scanning only reads your files."
GAME_COLUMNS = [
    Column("Game", stretch=True),
    Column("Size on disk", "bar"),
    Column("Clips", "number", drop=1),
    Column("Compressed", "number"),
    Column("Saved", "number", drop=2),
    Column("Can still save", "number"),
    Column("Problems", "number"),
]
CLIP_COLUMNS = [
    Column("Clip", stretch=True),
    Column("Codec", drop=1),
    Column("Bitrate", "number", drop=2),
    Column("Size", "number"),
    Column("Saved", "number"),
    Column("Status"),
]


@dataclass(frozen=True, slots=True)
class Filter:
    label: str
    states: tuple[FileState, ...]


FILTERS = {
    "all": Filter("All", tuple(FileState)),
    "todo": Filter("Not compressed", (FileState.TO_DO,)),
    "done": Filter("Compressed", (FileState.COMPRESSED, FileState.REPLACED)),
    "problems": Filter(
        "Problems", (FileState.FAILED, FileState.CONFLICT, FileState.UNREADABLE)
    ),
}  # fmt: skip


def scan(
    layout: Layout,
    preset_name: str,
    known: LibraryOverview | None,
    token: CancelToken,
    report: Report,
) -> LibraryOverview:
    """The background work: build the overview, with the vault opened read-only for history.
    A vault that can't be opened only costs the history (the overview says so)."""
    vault = None
    warning = None
    try:
        vault = Vault.open_readonly(default_vault_path(layout.out_dir))
    except Exception as exc:  # a broken vault must not stop the scan
        warning = f"could not open the vault ({exc}); past results are not shown"
    try:
        overview = build_overview(
            layout.out_dir,
            get_preset(preset_name),
            layout=layout,
            vault=vault,
            known=known,
            on_file=lambda i, total, video: report((i, total, video.relative.as_posix())),
            cancel=token,
        )
    finally:
        if vault is not None:
            vault.close()
    if warning is not None and overview.vault_warning is None:
        overview = replace(overview, vault_warning=warning)
    return overview


class OverviewPage(Page):
    title = NAMES[Step.REVIEW]
    step = Step.REVIEW
    compress_wanted = Signal()  # the session's selection says what
    folders_wanted = Signal()
    matches_wanted = Signal()
    edit_wanted = Signal(object)  # the path of a clip to open in Clip editing

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.game: Path | None = None  # the game that is open; None: the list of games
        self._states: dict[Path, FileState] = {}

        self.back = button(
            "\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK} All games", self.close_game, kind="link"
        )
        self.back.hide()
        self.scanned = text("", "small")
        self.scan_button = button("Scan again", self._scan_or_cancel)
        self.open_button = button("Open folder", self._open_folder)
        self.open_button.hide()

        self.progress = progress_bar()
        self.status = text("", tone="text2")
        self.progress_box = holder(column(self.status, self.progress, gap=S))
        self.progress_box.hide()
        self.notices = column(gap=M)
        self.notice_box = holder(self.notices)
        self.notice_box.hide()

        self.tiles = [Tile(c) for c in ("Clips", "Size on disk", "Compressed", "")]
        self.tiles[3].caption.setText("Can still save (estimate)")

        # All games
        self.search = field("Find a game", width=200)
        self.search.textChanged.connect(lambda _t: self._filter_games())
        self.folder = combo([("All folders", "")], self._filter_games, width=180)
        self.games = Table(
            GAME_COLUMNS, mode="check", opens=True, sort=(1, True), empty="No games found."
        )
        self.games.opened.connect(self._open_game)
        self.games.checked_changed.connect(self._show_selection)
        self.filters = row(
            self.search,
            self.folder,
            None,
            legend(("done", "Compressed"), ("rest", "Not compressed yet")),
        )
        self.filter_box = holder(self.filters)
        self.games_box = holder(
            column(self.filter_box, (table_card(self.games), 1), gap=M)
        )  # fmt: skip

        # The clips of one game
        self.clips_title = text("", "section")
        self.state_filter = Segments([(f.label, key) for key, f in FILTERS.items()])
        self.state_filter.changed.connect(lambda _v: self._filter_clips())
        self.clip_search = field("Find a clip", width=200)
        self.clip_search.textChanged.connect(lambda _t: self._filter_clips())
        self.clips = Table(
            CLIP_COLUMNS, mode="check", sort=(0, False), empty="No clips with this status."
        )
        self.clips.checked_changed.connect(self._show_selection)
        self.clips_box = holder(
            column(
                self.clips_title,
                row(self.state_filter, None, self.clip_search),
                (table_card(self.clips), 1),
                gap=M,
            )
        )
        self.clips_box.hide()

        self.clear_button = button("Clear selection", self._clear_selection)
        self.compress_button = button("Compress", self._main_action, kind="primary")
        self.next_card = NextCard()
        self.edit_button = button("Edit this clip", self._edit)
        self.ticked = ClipActions(self, Step.REVIEW, self.edit_button)
        self.bar = ActionBar(self.clear_button, self.compress_button)
        self.content = holder(
            column(tiles(*self.tiles), (self.games_box, 1), (self.clips_box, 1), gap=24)
        )
        self.compose(
            self.title,
            PURPOSE,
            self.progress_box,
            self.notice_box,
            (self.content, 1),
            self.ticked,
            self.next_card,
            right=(self.scanned, S, self.open_button, self.scan_button),
            crumb=holder(self._crumb_row()),
            bar=self.bar,
            gap=L,
        )

        self.busy_changed.connect(lambda _busy: self._show_busy())
        self.busy_changed.connect(lambda _busy: self._show_notices())
        session.overview_changed.connect(self._show_overview)
        session.library_changed.connect(self._rescan)
        session.folders_changed.connect(self._show_overview)
        session.steps_changed.connect(self._show_steps)
        self._show_overview()

    def _crumb_row(self) -> QHBoxLayout:
        return row(self.back, None)

    # --- Scanning ---

    def _rescan(self) -> None:
        """A run changed files. Bring a list the user asked for up to date; the old one stays
        until the new one is there."""
        if self.session.overview is None or not self.session.ready:
            self._show_notices()
            return
        if self.busy:
            self.cancel_task()
        self.when_idle(lambda: self.scan(quick=True))

    def scan(self, *, quick: bool = False) -> None:
        """`quick`: clips that did not change since the last scan are not read again."""
        session = self.session
        if session.layout_error is not None:
            self.show_error(session.layout_error)
            return
        if not session.ready or self.busy:
            return
        layout, preset = session.layout, session.preset_name
        known = session.overview if quick else None
        self.status.setText("Looking for clips...")
        session.set_running(Step.REVIEW, "Scanning...")
        self.progress.setRange(0, 0)
        self.start(
            lambda token, report: scan(layout, preset, known, token, report),
            self._scanned,
            on_progress=self._scan_progress,
            on_cancelled=self._cancelled,
        )

    def _scan_or_cancel(self) -> None:
        if self.busy:
            self.cancel_task()
        else:
            self.scan()

    def _scan_progress(self, update: object) -> None:
        index, total, name = update  # type: ignore[misc]
        self.progress.setRange(0, total)
        self.progress.setValue(index)
        self.status.setText(f"Reading {index:,} of {total:,}: {name}")
        self.session.set_running(Step.REVIEW, f"Scanning {index:,} of {total:,}")

    def _scanned(self, overview: object) -> None:
        assert isinstance(overview, LibraryOverview)
        # The quality may have been changed on the Compress page in the meantime.
        self.session.scanned(overview.for_preset(get_preset(self.session.preset_name)))

    def _cancelled(self) -> None:
        self.scanned.setText(
            "Scan cancelled" if self.session.overview is None else "Scan cancelled, old list shown"
        )

    def _show_busy(self) -> None:
        if not self.busy:
            self.session.set_running(Step.REVIEW, None)
        self.progress_box.setVisible(self.busy)
        idle = "Scan now" if self.session.overview is None else "Scan again"
        self.scan_button.setText("Cancel scan" if self.busy else idle)
        self.scan_button.setEnabled(self.session.ready or self.session.layout_error is not None)

    # --- Showing the result ---

    def _show_overview(self) -> None:
        overview = self.session.overview
        self._show_notices()
        self._show_busy()
        self.content.setVisible(overview is not None)
        if overview is None:
            self.scanned.setText("")
            self.games.set_rows([])
            self.clips.set_rows([])
            self.close_game()
            return
        if overview.scanned_at is not None:
            self.scanned.setText(f"Scanned {moment(overview.scanned_at)}")
        largest = max((g.size_bytes for g in overview.games), default=0)
        first = not self.games.all_rows
        self.games.set_rows(_game_row(g, largest) for g in overview.games)
        if first and len(overview.games) == 1:
            self.games.set_checked([overview.games[0].folder])
        self._show_folder_choice(overview)
        if self.game is not None and overview.game_with(self.game) is None:
            self.game = None
        self._show_view()

    def _show_folder_choice(self, overview: LibraryOverview) -> None:
        wanted = [("All folders", "")]
        wanted += [(s.path.name or str(s.path), str(s.path)) for s in overview.layout.sources]
        box = self.folder
        if [box.itemData(i) for i in range(box.count())] == [value for _label, value in wanted]:
            return
        chosen = box.currentData()
        box.blockSignals(True)
        box.clear()
        for label, value in wanted:
            box.addItem(label, value)
        box.setCurrentIndex(max(box.findData(chosen), 0))
        box.blockSignals(False)
        box.setVisible(len(overview.layout.sources) > 1)
        self._filter_games()

    def _show_notices(self) -> None:
        clear_layout(self.notices)
        shown: list[QFrame] = []
        session, overview = self.session, self.session.overview
        add = button("Go to Add clips", lambda: self.step_wanted.emit(Step.ADD))
        folders = button("Manage folders", self.folders_wanted.emit)
        if session.layout_error is not None:
            shown.append(notice("The list of folders could not be read",
                                text(str(session.layout_error), wrap=True)))  # fmt: skip
        elif not session.ready:
            why = "Say where your clips are, and where compressed copies should go."
            shown.append(notice("Choose your folders first", text(why, wrap=True),
                                row(add, None)))  # fmt: skip
        elif session.layout.needs_update:
            why = (
                "It comes from an older version, or moving its copies was interrupted. You can "
                "look around and restore originals, but not compress or replace."
            )
            shown.append(notice("This output folder has to be updated first",
                                text(why, wrap=True), row(folders, None)))  # fmt: skip
        elif overview is None and not self.busy:
            why = (
                "Press Scan now to see where your clips stand. Scanning only reads your files, "
                "and can take a few minutes for a large library."
            )
            shown.append(notice("Not scanned yet", text(why, wrap=True)))
        elif overview is not None:
            unnamed = [g for g in overview.games if g.name_problem]
            if unnamed:
                names = ", ".join(g.game for g in unnamed)
                verb = "needs a name of its" if len(unnamed) == 1 else "need names of their"
                why = "Another folder has the same name. Until then these clips are left alone."
                shown.append(notice(f"{names} {verb} own", text(why, wrap=True),
                                    row(folders, None)))  # fmt: skip
        if overview is not None:
            shown += self._checks()
            links = [k for k in overview.links if not k.covered(session.layout)]
            if links:
                title = "A link was skipped" if len(links) == 1 else "Some links were skipped"
                manage = button("Manage folders", self.folders_wanted.emit)
                shown.append(notice(title, *link_lines(links), row(manage, None)))
        if overview is not None and overview.vault_warning:
            shown.append(notice("Past results are missing",
                                text(f"{overview.vault_warning}.", wrap=True)))  # fmt: skip
        for frame in shown:
            self.notices.addWidget(frame)
        self.notice_box.setVisible(bool(shown))

    def _checks(self) -> list[QFrame]:
        """What step 2 is amber about."""
        steps = self.session.steps
        if steps is None or steps.journey.review.scanned_at is None:
            return []
        review = steps.journey.review
        shown: list[QFrame] = []
        if steps.matches:
            pairs = "\n".join(game_folders(list(names)) for names in steps.matches[:5])
            if len(steps.matches) > 5:
                pairs += f"\nand {len(steps.matches) - 5} more"
            noun = "match" if review.similar == 1 else "matches"
            why = "These look like one game. Until they are merged, each keeps its own folder."
            check = button("Check matches...", self.matches_wanted.emit)
            shown.append(notice(f"{review.similar:,} {noun} to check", text(why, wrap=True),
                                text(pairs, wrap=True), row(check, None)))  # fmt: skip
        stuck = review.blocked + review.unreadable
        if stuck:
            have = "clip is" if stuck == 1 else "clips are"
            why = "They are left as they are."
            see = button("See which", self.show_blocked)
            shown.append(notice(f"{stuck:,} {have} blocked or could not be read",
                                text(why, wrap=True), row(see, None)))  # fmt: skip
        return shown

    def show_blocked(self) -> None:
        """Every clip that is blocked or cannot be read, with why."""
        overview = self.session.overview
        if overview is None:
            return
        stuck = (FileState.CONFLICT, FileState.UNREADABLE)
        table = Table(
            [Column("Clip"), Column("Why", stretch=True)],
            row_height=ROW_IN_DIALOG,
            sort=(0, False),
        )
        table.set_rows(
            Row(
                f.video.path,
                (
                    Cell(f"{f.video.game}: {f.video.path.name}", tip=str(f.video.path)),
                    Cell(f.detail, tip=f.detail),
                ),
            )
            for f in overview.files
            if f.state in stuck
        )
        close = button("Close", kind="primary")
        shown = dialogs.Dialog(
            "Clips that are left alone",
            text("Point at a reason to read all of it.", tone="text2"),
            table_card(table),
            buttons=(close,),
            width=880,
            parent=self,
        )
        close.clicked.connect(shown.accept)
        dialogs.run(shown)

    def _show_steps(self) -> None:
        self._show_notices()
        self._show_next()
        self._show_selection()

    def _show_next(self) -> None:
        steps, shown = self.session.steps, None
        if steps is not None and self.session.overview is not None and self.game is None:
            shown = following(steps.journey, Step.REVIEW)
        self.next_card.show_card(shown)

    def _onward(self) -> Step | None:
        """Where the main button leads while nothing is ticked."""
        steps = self.session.steps
        if steps is None or self.session.overview is None or self.selection():
            return None
        if self.session.layout.needs_update:
            return None
        found = following(steps.journey, Step.REVIEW)
        return found.step if found is not None else None

    def _main_action(self) -> None:
        onward = self._onward()
        if onward is None:
            self._compress()
        else:
            self.step_wanted.emit(onward)

    def _show_view(self) -> None:
        """Either the list of games (with the clips right below if there is only one), or one
        game."""
        overview = self.session.overview
        if overview is None:
            return
        inside = self.game is not None
        game = overview.game_with(self.game)
        alone = overview.games[0] if len(overview.games) == 1 else None
        self.back.setVisible(inside)
        self.open_button.setVisible(inside)
        self.title_label.setText(game.game if game is not None else self.title)
        self.purpose_label.setText(_folders(game) if game is not None else PURPOSE)
        self.games_box.setVisible(not inside)
        self.filter_box.setVisible(alone is None)
        shown = game or alone
        self.clips_box.setVisible(shown is not None)
        policy = QSizePolicy.Policy  # a single game takes one row, the rest is for its clips
        self.games_box.setSizePolicy(
            policy.Preferred, policy.Maximum if alone is not None else policy.Expanding
        )
        self.clips_title.setVisible(not inside)
        files = list(overview.files) if game is None else overview.files_of(game)
        self._show_tiles(files, len(overview.games), inside)
        if shown is not None:
            self.clips_title.setText(f"Clips in {shown.game}")
            self._show_clips(overview.files_of(shown))
        else:
            self.clips.set_rows([])
        self._show_next()
        self._show_selection()

    def _show_tiles(self, files: Sequence[FileStatus], games: int, inside: bool) -> None:
        clips, on_disk, third, can = self.tiles
        done = savings_of(files)
        todo = sum(f.state is FileState.TO_DO for f in files)
        total = len(files)
        clips.show_value(
            f"{total:,}",
            f"{todo:,} not compressed yet" if inside else f"in {plural(games, 'game')}",
        )
        where = "in this game folder" if inside else "in your game folders"
        on_disk.show_value(format_size(sum(f.video.size_bytes for f in files)), where)
        if inside:
            third.caption.setText("Saved")
            third.show_value(size(done.saved), f"{done.reduction:.0%} smaller on average")
        else:
            third.caption.setText("Compressed")
            share = done.compressed / total if total else 0
            third.show_value(f"{share:.0%}", f"{done.compressed:,} of {plural(total, 'clip')}")
        can.show_value(size(done.can_save), f"from {plural(todo, 'clip')}")

    def _show_clips(self, files: list[FileStatus]) -> None:
        for key, chosen in FILTERS.items():
            count = sum(f.state in chosen.states for f in files)
            self.state_filter.set_label(key, f"{chosen.label} {count:,}")
        self._states = {f.video.path: f.state for f in files}
        self.clips.set_rows(_clip_row(f) for f in files)

    # --- Filters ---

    def _filter_games(self) -> None:
        wanted = self.search.text().strip().casefold()
        source = str(self.folder.currentData() or "")
        layout, overview = self.session.layout, self.session.overview

        def shows(item: Row) -> bool:
            if wanted not in item.cells[0].text.casefold():
                return False
            if not source:
                return True
            game = overview.game_with(Path(str(item.key))) if overview is not None else None
            owners = [layout.owner(f) for f in game.folders] if game is not None else []
            return any(owner is not None and str(owner.path) == source for owner in owners)

        self.games.set_filter(shows)

    def _filter_clips(self) -> None:
        wanted = self.clip_search.text().strip().casefold()
        states = FILTERS[str(self.state_filter.value)].states

        def shows(item: Row) -> bool:
            known = self._states.get(Path(str(item.key)))
            return known in states and wanted in item.cells[0].text.casefold()

        self.clips.set_filter(shows)

    def focus_search(self) -> None:
        (self.clip_search if self.game is not None else self.search).setFocus()

    # --- One game ---

    def _open_game(self, folder: object) -> None:
        self.open_game(Path(str(folder)))

    def open_game(self, folder: Path) -> None:
        self.game = folder
        self.clips.set_rows([])  # ticks of the game that was open before
        self.clip_search.clear()
        self.state_filter.choose("all")
        self._show_view()
        self.scroller.verticalScrollBar().setValue(0)

    def close_game(self) -> None:
        if self.game is not None:
            self.game = None
            self.clips.set_rows([])
            self._show_view()

    def go_back(self) -> None:
        self.close_game()

    def _open_folder(self) -> None:
        if self.game is not None:
            dialogs.open_folder(self.game)

    # --- Selection ---

    def selection(self) -> tuple[Path, ...]:
        """The ticked clips if there are any, else all folders of the ticked games."""
        clips = _paths(self.clips.checked())
        overview = self.session.overview
        if clips or self.game is not None or overview is None:
            return clips
        games = map(overview.game_with, _paths(self.games.checked()))
        return tuple(folder for game in games if game is not None for folder in game.folders)

    def _clear_selection(self) -> None:
        if self.clips.checked():
            self.clips.set_checked([])
        else:
            self.games.set_checked([])

    def _show_selection(self) -> None:
        overview = self.session.overview
        chosen = self.selection()
        of_games = not self.clips.checked() and self.game is None
        noun = "game" if of_games else "clip"
        count = len(self.games.checked()) if of_games else len(chosen)
        picked = overview.pick(chosen) if overview is not None else []
        work = work_in(picked) if overview is not None else None
        done = (FileState.COMPRESSED, FileState.REPLACED)
        readable = [f for f in picked if f.state is not FileState.UNREADABLE]
        self.edit_button.setVisible(not of_games and count == 1 and len(readable) == 1)
        self.ticked.show_for(
            targets_of(chosen, overview) if overview is not None else Targets(),
            f"{plural(count, noun)} ticked",
            can_undo=any(f.state in done for f in picked),
        )
        self.clear_button.setVisible(bool(chosen))
        blocked = self.session.layout.needs_update
        self.compress_button.setEnabled(bool(work and work.clips) and not blocked)
        self.compress_button.setText(f"Compress {plural(count, noun)}" if chosen else "Compress")
        onward = self._onward()
        if onward is not None:
            self.compress_button.setText(f"Go to {NAMES[onward]}")
            self.compress_button.setEnabled(True)
        if not chosen:
            self.bar.say("Nothing selected", f"Tick the {noun}s you want to compress")
        elif work is None or not work.clips:
            self.bar.say(f"{plural(count, noun)} selected", "Nothing is left to compress here")
        else:
            left = plural(work.clips, "clip") + " not compressed yet"
            amount = left if of_games else format_size(work.size_bytes)
            self.bar.say(
                f"{plural(count, noun)} selected",
                f"{amount}, about {size(work.saving)} to save",
            )

    def _edit(self) -> None:
        chosen = self.selection()
        if len(chosen) == 1:
            self.edit_wanted.emit(chosen[0])

    def _compress(self) -> None:
        self.session.select(self.selection())
        self.compress_wanted.emit()


# --- Rows (pure) ------------------------------------------------------------------------------


def _paths(keys: Sequence[Hashable]) -> tuple[Path, ...]:
    return tuple(key for key in keys if isinstance(key, Path))


def _folders(game: GameOverview, separator: str = ", ") -> str:
    return separator.join(map(str, game.folders))


def _game_row(game: GameOverview, largest: int) -> Row:
    share = game.compressed / game.files if game.files else 0
    return Row(
        game.folder,
        (
            Cell(game.game, tip=_folders(game, "\n")),
            Cell(
                format_size(game.size_bytes),
                game.size_bytes,
                length=game.size_bytes / largest if largest else 0,
                part=game.compressed_share,
            ),
            Cell(f"{game.files:,}", game.files),
            Cell(f"{share:.0%}", share),
            Cell(size(game.saved_bytes), game.saved_bytes),
            Cell(size(game.estimated_saving), game.estimated_saving),
            Cell(f"{game.failed:,}", game.failed, "error" if game.failed else "text"),
        ),
    )


def _clip_row(status: FileStatus) -> Row:
    words, tone = STATES[status.state]
    bitrate = status.bitrate or 0
    saved = status.saved_bytes
    return Row(
        status.video.path,
        (
            Cell(status.video.inside.as_posix(), tip=str(status.video.path)),
            Cell(codec(status.codec)),
            Cell(format_bitrate(bitrate) if bitrate else "unknown", bitrate),
            Cell(format_size(status.video.size_bytes), status.video.size_bytes),
            Cell(size(saved), saved),
            Cell(words, tone=tone, tip=status.detail),
        ),
    )
