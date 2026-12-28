"""Compress page: selection, quality, preview, a real run, cancel, and encoder errors."""

from __future__ import annotations

import inspect
import re
import shutil
import subprocess
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core import verify
from clipdump.core.batch import FileResult, Status
from clipdump.core.hwdetect import HardwareReport
from clipdump.core.overview import FileState, build_overview
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.quarantine import MoveResult, PurgeReport
from clipdump.core.sources import Kind, load_layout, save_layout
from clipdump.gui import theme
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages import compress
from clipdump.gui.pages.compress import CompressPage, View
from clipdump.gui.session import Session
from clipdump.gui.steps import Step
from clipdump.gui.words import FAILED_CHECKS

from .conftest import Shown
from .support import cut_texts, press, settle, texts, watch_running

Held = Callable[..., AbstractContextManager[None]]  # the `held_elsewhere` fixture
CPU_ONLY = HardwareReport(listed=frozenset({Encoder.CPU}), working=frozenset({Encoder.CPU}))


@pytest.fixture(autouse=True)
def cpu_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """No hardware test encodes in these tests: this machine 'has' the CPU encoder only."""
    monkeypatch.setattr(compress, "detect_encoders", lambda: CPU_ONLY)


@pytest.fixture
def out(tmp_path: Path) -> Path:
    return (tmp_path / "out").resolve()


@pytest.fixture
def ready(session: Session, library: Path, out: Path) -> Session:
    """Set up and scanned, with the fixture library as a collection."""
    save_layout(load_layout(out).with_source(library.resolve(), Kind.COLLECTION))
    session.set_out_dir(out)
    session.set_overview(build_overview(out, get_preset("balanced")))
    return session


def open_page(qtbot: QtBot, session: Session) -> CompressPage:
    page = CompressPage(session)
    qtbot.addWidget(page)
    page.resize(1080, 740)
    page.show()
    page.refresh()  # tests the encoders, as when the page is first shown
    settle(qtbot, page)
    page.quality["archive"].radio.setChecked(True)
    page.encoder.setCurrentIndex(page.encoder.findData("cpu"))
    page.ssim.setValue(0.9)
    return page


def game(session: Session, name: str) -> Path:
    assert session.overview is not None
    return next(g.folder for g in session.overview.games if g.game == name)


def run(qtbot: QtBot, page: CompressPage, *, dry_run: bool) -> None:
    page.run(dry_run=dry_run)
    qtbot.waitUntil(lambda: not page.busy, timeout=120_000)


def copies(out: Path) -> list[str]:
    return sorted(p.relative_to(out).as_posix() for p in out.rglob("*.mp4"))


# --- What and how -----------------------------------------------------------------------------


def test_encoders_listed_are_auto_and_the_working_ones(qtbot: QtBot, ready: Session) -> None:
    page = open_page(qtbot, ready)
    values = [page.encoder.itemData(i) for i in range(page.encoder.count())]
    assert values == ["auto", "cpu"]
    assert page.encoder.itemText(0) == "Automatic (processor)"


def test_nothing_is_chosen_for_the_user(qtbot: QtBot, ready: Session) -> None:
    page = open_page(qtbot, ready)
    names = {r.cells[0].text for r in page.games.rows}
    assert names == {"Game One", "Ünïcode Game"}  # the third game has nothing to do
    assert page.selection() == () and not page.start_button.isEnabled()
    page.games.set_checked([game(ready, "Game One")])
    assert page.selection() == (game(ready, "Game One"),) and page.start_button.isEnabled()
    assert page.bar.summary.text().startswith("2 clips from 1 game")


def test_the_choice_of_the_overview_page_arrives_ticked(qtbot: QtBot, ready: Session) -> None:
    page = open_page(qtbot, ready)
    one, two = game(ready, "Game One"), game(ready, "Ünïcode Game")
    ready.select((one, two))
    assert set(page.selection()) == {one, two}
    page.games.set_checked([two])
    assert page.selection() == (two,)
    ready.select((one / "clip b.mp4",))
    assert page.selection() == (one / "clip b.mp4",)
    assert page.games.shown(one)[1] == "1"


def test_a_game_with_two_folders_is_one_row(
    qtbot: QtBot, ready: Session, library: Path, tmp_path: Path
) -> None:
    one, twin = game(ready, "Game One"), (tmp_path / "Old" / "Game One").resolve()
    twin.mkdir(parents=True)
    (twin / "old.mp4").write_bytes((library / "Game One" / "clip a.mp4").read_bytes())
    save_layout(ready.layout.with_source(twin, Kind.GAME))
    ready.reload()
    ready.set_overview(build_overview(ready.layout.out_dir, get_preset("balanced")))
    page = open_page(qtbot, ready)
    assert len(page.games.rows) == 2
    key = game(ready, "Game One")
    page.games.set_checked([key])
    assert set(page.selection()) == {one, twin}
    assert page.bar.summary.text().startswith("3 clips from 1 game")
    ready.select((twin / "old.mp4",))  # one clip of the second folder
    assert page.selection() == (twin / "old.mp4",) and page.games.checked() == [key]


@pytest.mark.slow
def test_the_scan_after_a_run_is_still_there_at_the_next_start(
    qtbot: QtBot, ready: Session
) -> None:
    """A run puts the names of its games on record. The app went on with the list from before,
    so it saved a scan that the next start did not accept: "Not scanned yet"."""
    window = MainWindow(ready)
    qtbot.addWidget(window)
    page = window.compress
    window.show_page(CompressPage)
    settle(qtbot, page)
    page.games.set_checked([game(ready, "Game One")])
    page.ssim.setValue(0.9)
    run(qtbot, page, dry_run=False)
    settle(qtbot, window.overview)
    assert ready.layout == load_layout(ready.layout.out_dir) and ready.layout.games
    again = Session(ready.settings).overview
    assert again is not None and any(f.state is FileState.COMPRESSED for f in again.files)


@pytest.mark.slow
def test_ticking_a_collections_loose_clips_compresses_only_those(
    qtbot: QtBot, ready: Session, library: Path, out: Path
) -> None:
    shutil.copy2(library / "Game One" / "clip a.mp4", library / "loose.mp4")
    ready.set_overview(build_overview(out, get_preset("balanced")))
    page = open_page(qtbot, ready)
    page.games.set_checked([library.resolve()])
    assert page.bar.summary.text().startswith("1 clip from 1 game")
    run(qtbot, page, dry_run=False)
    assert copies(out) == [f"{library.name}/loose.mp4"]


def test_every_quality_shows_what_it_would_save(qtbot: QtBot, ready: Session) -> None:
    page = open_page(qtbot, ready)
    page.games.set_checked([game(ready, "Game One")])

    def asides() -> list[str]:
        found = [choice.aside.text() for choice in page.quality.values() if choice.aside]
        return found

    before = asides()
    assert all(a.startswith("saves about") for a in before) and len(set(before)) == 3
    page.quality["quality"].radio.setChecked(True)
    assert ready.preset_name == "quality" and asides() == before
    assert page.ssim.value() == pytest.approx(get_preset("quality").ssim_threshold, abs=1e-3)
    assert page.games.checked() == [game(ready, "Game One")]  # still ticked


def test_clips_that_did_not_get_smaller_need_the_retry_setting(
    qtbot: QtBot, ready: Session, make_overview: Callable[[Session], object]
) -> None:
    page = open_page(qtbot, ready)
    make_overview(ready)
    anno = game(ready, "Anno 1800")
    before = int(page.games.shown(anno)[1])
    page.retry_larger.setChecked(True)
    assert ready.overview is not None
    larger = [f for f in ready.overview.pick([anno]) if f.state is FileState.LARGER]
    assert larger and int(page.games.shown(anno)[1]) == before + len(larger)


def test_no_folders_or_selection_is_a_warning(
    qtbot: QtBot, session: Session, library: Path, out: Path, shown: Shown
) -> None:
    page = open_page(qtbot, session)
    assert "Not ready to compress" in texts(page)
    page.run(dry_run=True)
    assert shown.titles() == ["Choose folders"]
    save_layout(load_layout(out).with_source(library.resolve(), Kind.COLLECTION))
    session.set_out_dir(out)
    session.set_overview(build_overview(out, get_preset("balanced")))
    page.run(dry_run=True)
    assert shown.titles()[-1] == "Nothing selected" and not page.busy


# --- Running ----------------------------------------------------------------------------------


def test_preview_writes_nothing_and_shows_the_plan(
    qtbot: QtBot,
    ready: Session,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = open_page(qtbot, ready)
    ready.select((game(ready, "Game One"), game(ready, "Already Small")))
    running = watch_running(monkeypatch, compress, "run_compress", ready)

    def files() -> dict[Path, int]:
        found = [p for p in tmp_path.rglob("*") if p.name != "settings.ini"]
        return {p: p.stat().st_mtime_ns for p in found}

    before = files()
    run(qtbot, page, dry_run=True)
    assert shown.messages == []
    assert page.title_label.text() == "2 clips would be compressed"
    assert len(page.results.rows) == 3 and "1 already small" in page.kept.note.text()
    assert files() == before
    assert running == [{}]  # nothing is lost by closing: no question
    press(page, "Back")  # the choices are still there
    assert len(page.games.checked()) == 2 and page.start_button.isEnabled()


@pytest.mark.slow
def test_a_real_run_compresses_the_selection(
    qtbot: QtBot, ready: Session, out: Path, shown: Shown, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_page(qtbot, ready)
    ready.select((game(ready, "Game One") / "clip a.mp4",))
    running = watch_running(monkeypatch, compress, "run_compress", ready)
    with qtbot.waitSignal(ready.library_changed, timeout=120_000):
        run(qtbot, page, dry_run=False)
    assert shown.messages == []
    assert page.title_label.text() == "Done: 1 clip compressed"
    assert running == [{Step.COMPRESS: "Starting..."}] and ready.running == {}
    assert copies(out) == ["Game One/clip a.mp4"]
    assert ready.choice("encoder", "") == "cpu"  # remembered for next time
    (row,) = page.results.rows
    assert row.cells[1].text == "Compressed" and row.cells[2].text != "0"
    assert page.next_button.isVisible() and page.next_button.isEnabled()
    press(page, "Compress more")
    assert page._view is View.SETUP and page.games.checked() == []


@pytest.mark.slow
def test_several_games_in_one_run(qtbot: QtBot, ready: Session, out: Path) -> None:
    page = open_page(qtbot, ready)
    ready.select((game(ready, "Game One"), game(ready, "Ünïcode Game")))
    run(qtbot, page, dry_run=False)
    assert page.title_label.text() == "Done: 3 clips compressed"
    assert len(copies(out)) == 3


@pytest.mark.slow
def test_cancel_stops_ffmpeg_and_leaves_no_partial(
    qtbot: QtBot, ready: Session, out: Path, shown: Shown, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[subprocess.Popen[str]] = []
    real = subprocess.Popen

    class Recording(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    page = open_page(qtbot, ready)
    ready.select((game(ready, "Game One"),))

    def cancel_when_encoding(update: object) -> None:
        if isinstance(update, tuple) and update[0] == "progress":
            page._cancel()

    page.run(dry_run=False)
    assert page.task is not None and page.cancel_button.isVisible()
    page.task.progress.connect(cancel_when_encoding)
    qtbot.waitUntil(lambda: not page.busy, timeout=120_000)

    assert shown.messages == []
    assert page.title_label.text() == "Cancelled after 0 clips"
    assert "unfinished one was removed" in page.purpose_label.text()
    assert not [p for p in out.rglob("*") if p.name.endswith(".partial")]
    assert copies(out) == []
    assert started and all(p.poll() is not None for p in started)


def test_an_explicit_encoder_that_does_not_work_is_an_error_not_a_downgrade(
    qtbot: QtBot, ready: Session, out: Path, shown: Shown
) -> None:
    page = open_page(qtbot, ready)
    ready.select((game(ready, "Game One"),))
    page.encoder.addItem("NVIDIA graphics", "nvenc")  # as if remembered from another machine
    page.encoder.setCurrentIndex(page.encoder.findData("nvenc"))
    run(qtbot, page, dry_run=False)
    (kind, _title, message) = shown.messages[0]
    assert kind == "error" and "not available" in message
    assert copies(out) == [] and not (out / ".clipdump" / "vault.db").exists()
    assert page._view is View.SETUP and page.games.checked()  # ready for another try


def test_a_folder_in_use_is_a_plain_error_and_nothing_is_written(
    qtbot: QtBot, ready: Session, out: Path, shown: Shown, held_elsewhere: Held
) -> None:
    page = open_page(qtbot, ready)
    ready.select((game(ready, "Game One"),))
    with held_elsewhere(out, "replace"):
        run(qtbot, page, dry_run=False)
        assert shown.titles() == ["That folder is in use"]
        assert "already working on" in shown.messages[0][2]
        assert copies(out) == [] and not (out / ".clipdump" / "vault.db").exists()
        run(qtbot, page, dry_run=True)  # a preview only reads
    assert len(shown.messages) == 1


# --- What is shown while it runs --------------------------------------------------------------


def test_problems_can_be_read_in_full(qtbot: QtBot, ready: Session, shown: Shown) -> None:
    page = open_page(qtbot, ready)
    assert ready.overview is not None
    videos = [f.video for f in ready.overview.files]
    long = "verification failed: frames: output 100, source 120 (and so on and on)"
    page._view = View.DONE
    page._results = [
        FileResult(videos[0], Status.COMPRESSED, output_bytes=10),
        FileResult(videos[1], Status.FAILED, long),
        FileResult(videos[2], Status.CONFLICT, "a different file is in the way"),
    ]
    page._show_results()
    assert [r.key for r in page.results.rows] == [v.path for v in reversed(videos[:3])]
    page.result_filter.choose("problems")
    assert len(page.results.rows) == 2 and page.failed.value.text() == "2"
    assert page.results.shown(videos[1].path)[1] == "Failed: missing or extra frames"  # not cut
    page.results.opened.emit(videos[1].path)
    assert long in shown.messages[-1][2]


def test_every_check_has_short_words() -> None:
    source = inspect.getsource(verify)
    names = set(re.findall(r'\bCheck\("(\w+)"', source))
    assert names == set(FAILED_CHECKS)


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_nothing_is_cut(
    qtbot: QtBot,
    qapp: QApplication,
    ready: Session,
    make_overview: Callable[[Session], object],
    dark: bool,
) -> None:
    theme.apply(qapp, dark=dark)
    page = open_page(qtbot, ready)
    page.resize(880, 720)  # what the smallest window leaves for a page
    make_overview(ready)
    page.games.set_checked([r.key for r in page.games.rows[:3]])
    page._toggle_more()
    qtbot.wait(50)
    assert cut_texts(page) == []
    assert ready.overview is not None
    page._view = View.RUN
    states = [s for s in Status]
    page._results = [
        FileResult(f.video, states[i % len(states)], "some detail " * 9, None, 90_000_000, 75.0)
        for i, f in enumerate(ready.overview.files[:60])
    ]
    page._show_purge(PurgeReport(30, (MoveResult(Path("C:/a/b.mp4"), True, "deleted"),), False))
    page._show_results()
    page._show_view()
    qtbot.wait(50)
    assert cut_texts(page) == []
