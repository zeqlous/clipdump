"""Overview page: scanning, the list of games, one game's clips, and choosing what to compress."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core import overview as core_overview
from clipdump.core.batch import BatchOptions, run_batch
from clipdump.core.encoder import EncodeOptions
from clipdump.core.overview import FileState
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.sources import Kind, load_layout, marker_path, save_layout, sources_path
from clipdump.core.verify import VerifyOptions
from clipdump.gui import dialogs, folder_dialogs, theme
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages.compress import CompressPage
from clipdump.gui.pages.folders import FoldersPage
from clipdump.gui.pages.overview import OverviewPage
from clipdump.gui.session import Session
from clipdump.gui.table import HEADER, ROW

from .conftest import Shown
from .support import cut_texts, press, settle, settle_steps, texts

OPTIONS = BatchOptions(
    encode=EncodeOptions(get_preset("archive"), Encoder.CPU),
    verify=VerifyOptions(ssim_threshold=0.90, segment_seconds=1.0),
)


@pytest.fixture
def ready(session: Session, library: Path, tmp_path: Path) -> Session:
    """Set up with the fixture library (three games, four clips) as a collection."""
    out = (tmp_path / "out").resolve()
    save_layout(load_layout(out).with_source(library.resolve(), Kind.COLLECTION))
    session.set_out_dir(out)
    return session


def open_page(qtbot: QtBot, session: Session) -> OverviewPage:
    page = OverviewPage(session)
    qtbot.addWidget(page)
    page.resize(1080, 800)
    page.show()
    page.scan()
    settle(qtbot, page)
    return page


def files_in(folder: Path) -> dict[str, int]:
    return {str(p): p.stat().st_mtime_ns for p in folder.rglob("*") if p.is_file()}


def folder_of(page: OverviewPage, game: str) -> Path:
    overview = page.session.overview
    assert overview is not None
    return next(g.folder for g in overview.games if g.game == game)


# --- Scanning ---------------------------------------------------------------------------------


def test_a_scan_lists_every_game(
    qtbot: QtBot, ready: Session, tmp_path: Path, shown: Shown
) -> None:
    library, out = ready.layout.sources[0].path, ready.layout.out_dir
    before = files_in(library), files_in(out)
    page = open_page(qtbot, ready)
    assert shown.messages == []
    assert ready.overview is not None
    assert {r.cells[0].text for r in page.games.rows} == {
        "Game One", "Ünïcode Game", "Already Small",
    }  # fmt: skip
    one = page.games.shown(folder_of(page, "Game One"))
    assert one[2] == "2" and one[3] == "0%" and one[4] == "0" and one[6] == "0"
    assert page.tiles[0].value.text() == "4" and page.tiles[0].note.text() == "in 3 games"
    assert page.scanned.text().startswith("Scanned today at")
    assert not page.clips_box.isVisible()
    assert (files_in(library), files_in(out)) == before  # scanning wrote nothing there


def test_opening_a_game_lists_its_clips(qtbot: QtBot, ready: Session) -> None:
    page = open_page(qtbot, ready)
    page.games.opened.emit(folder_of(page, "Game One"))
    assert page.title_label.text() == "Game One"
    assert [r.cells[0].text for r in page.clips.rows] == ["clip a.mp4", "clip b.mp4"]
    assert {r.cells[1].text for r in page.clips.rows} == {"H.264"}
    assert {r.cells[5].text for r in page.clips.rows} == {"Not compressed yet"}
    assert page.state_filter.buttons[1].text() == "Not compressed 2"
    page.state_filter.choose("problems")
    assert page.clips.rows == []
    page.state_filter.choose("all")
    page.clip_search.setText("B.MP4")
    assert [r.cells[0].text for r in page.clips.rows] == ["clip b.mp4"]
    page.go_back()
    assert page.title_label.text() == "Review library" and page.games_box.isVisible()


def test_no_folders_yet(qtbot: QtBot, session: Session, shown: Shown) -> None:
    page = open_page(qtbot, session)
    assert "Choose your folders first" in texts(page) and not page.busy
    page.scan()
    assert not page.busy and shown.messages == []
    with qtbot.waitSignal(page.step_wanted):
        press(page, "Go to Add clips")


def test_a_damaged_list_of_folders_is_explained(
    qtbot: QtBot, session: Session, tmp_path: Path, shown: Shown
) -> None:
    for record in (marker_path, sources_path):
        out = tmp_path / record.__name__
        record(out).parent.mkdir(parents=True)
        record(out).write_text("{not json", encoding="utf-8")
        session.set_out_dir(out)
        page = open_page(qtbot, session)
        assert "The list of folders could not be read" in texts(page)
        page.scan()
        (kind, _title, message) = shown.messages[-1]
        assert kind == "error" and "damaged" in message and "Traceback" not in message


def test_an_output_folder_from_0_4_can_be_looked_at_but_not_used(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path, shown: Shown
) -> None:
    out = tmp_path / "out"
    marker_path(out).parent.mkdir(parents=True)
    record = {"version": 1, "library_root": str(library)}
    marker_path(out).write_text(json.dumps(record), "utf-8")
    session.set_out_dir(out)
    page = open_page(qtbot, session)
    assert "has to be updated first" in texts(page)
    assert page.games.rows and shown.messages == []
    page.games.set_checked([page.games.rows[0].key])
    assert not page.compress_button.isEnabled()


def test_missing_ffprobe_is_reported_per_file_not_as_a_crash(
    qtbot: QtBot, ready: Session, shown: Shown, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipdump.core import probe

    monkeypatch.setattr(probe.shutil, "which", lambda _name: None)
    page = open_page(qtbot, ready)
    assert shown.errors == []
    page.open_game(folder_of(page, "Game One"))
    assert {r.cells[5].text for r in page.clips.rows} == {"Could not be read"}


def test_cancelling_a_scan_keeps_the_old_list(
    qtbot: QtBot, ready: Session, shown: Shown, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_page(qtbot, ready)
    old = ready.overview
    real = core_overview.analyze_file

    def cancelling(*args: object, **kwargs: object) -> object:
        page.cancel_task()  # the user presses Cancel while the first clip is read
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(core_overview, "analyze_file", cancelling)
    press(page, "Scan again")
    assert page.scan_button.text() == "Cancel scan"
    settle(qtbot, page)
    assert shown.errors == [] and "cancelled" in page.scanned.text()
    assert ready.overview is old and len(page.games.rows) == 3


# --- Nothing is scanned unasked ----------------------------------------------------------------


def no_probing(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a clip was read without being asked")

    monkeypatch.setattr(core_overview, "analyze_file", refuse)


def test_the_app_starts_and_opens_its_pages_without_scanning(
    qtbot: QtBot, ready: Session, shown: Shown, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_probing(monkeypatch)
    window = MainWindow(ready)
    qtbot.addWidget(window)
    window.show()
    settle_steps(qtbot, ready)
    assert window.current_page is window.home
    assert "Ready for the first scan" in texts(window.home)
    window.show_page(type(window.start))
    settle_steps(qtbot, ready)
    assert "Review your library" in texts(window.start)
    window.show_page(OverviewPage)
    assert not window.overview.busy and "Not scanned yet" in texts(window.overview)
    assert window.overview.scan_button.text() == "Scan now"
    ready.library_changed.emit()  # nothing to bring up to date
    for page in window.pages:
        window._show(window.pages.index(page))
    assert not window.overview.busy and shown.messages == []
    window.close()


def test_the_last_scan_is_shown_again_without_scanning(
    qtbot: QtBot, ready: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_page(qtbot, ready)
    first = ready.overview
    no_probing(monkeypatch)
    again = Session(ready.settings)
    assert again.overview == first
    page = OverviewPage(again)
    qtbot.addWidget(page)
    page.refresh()
    assert not page.busy and len(page.games.rows) == 3
    assert page.scan_button.text() == "Scan again"
    assert page.scanned.text().startswith("Scanned today at")


def test_folders_used_before_are_offered_when_the_library_is_changed(
    qtbot: QtBot, ready: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = ready.layout.out_dir
    other = (tmp_path / "other").resolve()
    save_layout(load_layout(other).with_source(ready.layout.sources[0].path, Kind.COLLECTION))
    ready.set_out_dir(other)
    assert [e.out for e in ready.recent()] == [other, out]
    window = MainWindow(ready)
    qtbot.addWidget(window)
    window.show()
    window.show_page(FoldersPage)
    settle(qtbot, window.folders)
    offered: list[folder_dialogs.UsedFolder] = []

    def answer(
        _parent: object, _out: Path, _copies: int | None,
        used: list[folder_dialogs.UsedFolder], _forget: object,
    ) -> Path:  # fmt: skip
        offered.extend(used)
        return used[0].out

    monkeypatch.setattr(folder_dialogs, "ask_library", answer)
    files = files_in(out)
    press(window.folders, "Change...")
    assert [u.out for u in offered] == [out] and offered[0].there
    assert ready.out_dir == out and files_in(out) == files
    window.close()


def test_several_games_can_be_chosen_at_once(qtbot: QtBot, ready: Session) -> None:
    page = open_page(qtbot, ready)
    assert page.selection() == () and not page.compress_button.isEnabled()
    wanted = [folder_of(page, "Game One"), folder_of(page, "Ünïcode Game")]
    page.games.set_checked(wanted)
    assert page.compress_button.text() == "Compress 2 games"
    assert page.bar.summary.text() == "2 games selected"
    assert page.bar.note.text().startswith("3 clips not compressed yet")
    page.search.setText("ünï")  # a filter hides rows, it does not drop what was chosen
    assert len(page.games.rows) == 1 and page.compress_button.text() == "Compress 2 games"
    with qtbot.waitSignal(page.compress_wanted):
        press(page, "Compress 2 games")
    assert set(ready.selection) == set(wanted)


def test_nothing_to_do_in_the_selection(qtbot: QtBot, ready: Session) -> None:
    page = open_page(qtbot, ready)
    page.games.set_checked([folder_of(page, "Already Small")])
    assert not page.compress_button.isEnabled()
    assert "Nothing is left to compress" in page.bar.note.text()
    press(page, "Clear selection")
    assert page.bar.summary.text() == "Nothing selected"


def test_single_clips_can_be_chosen_inside_a_game(qtbot: QtBot, ready: Session) -> None:
    page = open_page(qtbot, ready)
    other = folder_of(page, "Ünïcode Game")
    page.games.set_checked([other])
    folder = folder_of(page, "Game One")
    page.open_game(folder)
    assert page.selection() == ()  # the ticked game is another one
    page.clips.set_checked([folder / "clip b.mp4"])
    assert page.selection() == (folder / "clip b.mp4",)
    assert page.compress_button.text() == "Compress 1 clip"
    page.close_game()
    assert page.selection() == (other,)  # kept while the other game was open


def test_one_game_shows_its_clips_right_away(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path
) -> None:
    out = (tmp_path / "out").resolve()
    folder = (library / "Game One").resolve()
    save_layout(load_layout(out).with_source(folder, Kind.GAME))
    session.set_out_dir(out)
    page = open_page(qtbot, session)
    assert len(page.games.rows) == 1 and page.clips_box.isVisible()
    assert not page.filter_box.isVisible()
    assert page.selection() == (folder,) and page.compress_button.isEnabled()
    page.clips.set_checked([folder / "clip a.mp4"])
    assert page.selection() == (folder / "clip a.mp4",)


def test_the_folder_filter(qtbot: QtBot, ready: Session, library: Path) -> None:
    game = (library / "Game One").resolve()
    save_layout(ready.layout.with_source(game, Kind.GAME))
    ready.reload()
    page = open_page(qtbot, ready)
    assert page.folder.isVisible() and len(page.games.rows) == 3
    page.folder.setCurrentIndex(page.folder.findData(str(game)))
    assert [r.key for r in page.games.rows] == [game]


def test_a_game_with_two_folders_is_one_row(
    qtbot: QtBot, ready: Session, library: Path, tmp_path: Path
) -> None:
    one, twin = (library / "Game One").resolve(), (tmp_path / "Old" / "Game One").resolve()
    twin.mkdir(parents=True)
    (twin / "old.mp4").write_bytes((library / "Game One" / "clip a.mp4").read_bytes())
    save_layout(ready.layout.with_source(twin, Kind.GAME))
    ready.reload()
    page = open_page(qtbot, ready)
    assert len(page.games.rows) == 3
    key = folder_of(page, "Game One")
    page.games.set_checked([key])
    assert set(page.selection()) == {one, twin}
    assert page.compress_button.text() == "Compress 1 game"
    assert page.bar.note.text().startswith("3 clips not compressed yet")
    for source in (twin, library.resolve()):  # both folders lead to it
        page.folder.setCurrentIndex(page.folder.findData(str(source)))
        assert key in [r.key for r in page.games.rows]
    page.open_game(key)
    assert len(page.clips.rows) == 3
    page.clips.set_checked([twin / "old.mp4"])
    assert page.selection() == (twin / "old.mp4",)


def test_same_name_games_are_pointed_out(
    qtbot: QtBot, ready: Session, library: Path, tmp_path: Path
) -> None:
    """A folder called like the name the user gave to another one."""
    twin = tmp_path / "Old" / "My game"
    twin.mkdir(parents=True)
    (twin / "clip a.mp4").write_bytes((library / "Game One" / "clip a.mp4").read_bytes())
    named = ready.layout.with_name((library / "Game One").resolve(), "My game")
    save_layout(named.with_source(twin.resolve(), Kind.GAME))
    ready.reload()
    page = open_page(qtbot, ready)
    assert "My game needs a name of its own" in texts(page)
    assert page.games.shown(twin.resolve())[6] == "1"


# --- It stays up to date ----------------------------------------------------------------------


@pytest.mark.slow
def test_the_page_updates_itself_after_a_run(
    qtbot: QtBot, ready: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The v0.4 bug: after a run the list stayed as it was until the next scan."""
    page = open_page(qtbot, ready)
    folder = folder_of(page, "Game One")
    run_batch(None, ready.layout.out_dir, OPTIONS, only=[folder / "clip a.mp4"])
    read: list[object] = []
    real = core_overview.analyze_file
    monkeypatch.setattr(
        core_overview, "analyze_file", lambda *a, **k: read.append(a) or real(*a, **k)
    )
    ready.library_changed.emit()
    settle(qtbot, page)
    assert page.games.shown(folder)[3] == "50%" and page.games.shown(folder)[4] != "0"
    assert read == []  # unchanged clips are not read again


def test_the_quality_chosen_for_compressing_changes_the_estimates(
    qtbot: QtBot, ready: Session
) -> None:
    page = open_page(qtbot, ready)
    estimates = []
    for name in ("archive", "quality"):
        ready.set_preset(name)
        assert ready.overview is not None
        estimates.append(sum(g.estimated_saving for g in ready.overview.games))
    assert estimates[0] > estimates[1] > 0
    assert page.games.rows  # still the same scan


def test_the_window_hands_the_selection_over(qtbot: QtBot, ready: Session) -> None:
    window = MainWindow(ready)
    qtbot.addWidget(window)
    page = window.overview
    window.show_page(OverviewPage)
    assert window.current_page is page
    page.scan()
    settle(qtbot, page)
    page.games.set_checked([folder_of(page, "Game One")])
    page._compress()
    assert isinstance(window.current_page, CompressPage)
    page.folders_wanted.emit()
    assert isinstance(window.current_page, FoldersPage)
    window.close()


def test_the_window_closes_cleanly_while_scanning(
    qtbot: QtBot, ready: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(
        dialogs, "ask_close", lambda _w, running, **_k: asked.append(running) or True
    )
    window = MainWindow(ready)
    qtbot.addWidget(window)
    window.overview.scan()
    assert window.overview.busy
    window.close()
    assert asked == [["Review library: Scanning..."]]
    assert not window.overview.task or not window.overview.task.isRunning()


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_nothing_is_cut_at_the_smallest_window(
    qtbot: QtBot, qapp: QApplication, ready: Session, dark: bool,
    make_overview: Callable[[Session], object],
) -> None:  # fmt: skip
    theme.apply(qapp, dark=dark)
    make_overview(ready)
    window = MainWindow(ready)
    qtbot.addWidget(window)
    window.show_page(OverviewPage)
    window.resize(window.minimumSize())
    window.show()
    make_overview(ready)
    page = window.overview
    page.games.set_checked([r.key for r in page.games.rows[:3]])
    QApplication.processEvents()
    assert cut_texts(window) == []
    page.open_game(folder_of(page, "Anno 1800"))
    QApplication.processEvents()
    states = {r.cells[5].text for r in page.clips.rows}
    assert len(states) == len(FileState)
    assert cut_texts(window) == []
    window.close()


def test_a_long_list_scrolls_inside_its_table_and_a_single_game_takes_one_row(
    qtbot: QtBot, ready: Session, make_overview: Callable[[Session], object]
) -> None:
    page = open_page(qtbot, ready)
    page.resize(1080, 700)
    make_overview(ready)
    qtbot.wait(50)
    assert page.scroller.verticalScrollBar().maximum() == 0
    assert page.games.verticalScrollBar().maximum() > 0
    page.resize(1080, 800)
    overview = ready.overview
    assert overview is not None
    (only,) = [g for g in overview.games if g.game == "Valorant"]
    files = tuple(overview.files_of(only))
    ready.set_overview(replace(overview, games=(only,), files=files))
    qtbot.wait(50)
    assert page.games.height() == HEADER + ROW
    assert page.clips.height() >= 3 * ROW and page.scroller.verticalScrollBar().maximum() == 0
