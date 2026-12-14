"""The four steps: the sidebar, Start and the "next" cards follow `core.journey`, every state
fits at the smallest window, and nothing scans by itself."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from clipdump.core.journey import (
    AddStep,
    CompressStep,
    FreeStep,
    Journey,
    Next,
    ReviewStep,
    StepState,
)
from clipdump.core.overview import LibraryOverview
from clipdump.core.sources import Kind, Layout, save_layout
from clipdump.gui import folder_dialogs, theme
from clipdump.gui.journey_task import Steps
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages.add import AddClipsPage
from clipdump.gui.pages.compress import CompressPage
from clipdump.gui.pages.overview import OverviewPage
from clipdump.gui.pages.quarantine import QuarantinePage
from clipdump.gui.session import Session
from clipdump.gui.steps import Step

from .conftest import Shown
from .support import cut_texts, make_names, press, settle, settle_steps, texts

GB = 2**30
NOW = datetime(2026, 11, 30, 23, 59).astimezone()
ADDED = AddStep(StepState.DONE, games=1234, folders=12)
SCANNED = ReviewStep(StepState.DONE, scanned_at=NOW)
ASKING = ReviewStep(StepState.NEEDS_YOU, scanned_at=NOW, similar=12, blocked=1234, unreadable=56)
NO_FREE = FreeStep(StepState.NOT_STARTED)
DONE = CompressStep(StepState.DONE)
READY = FreeStep(StepState.NOT_STARTED, ready=12345, ready_bytes=1234 * GB)


def made(
    add: AddStep = ADDED,
    review: ReviewStep = SCANNED,
    compress: CompressStep = DONE,
    free: FreeStep = NO_FREE,
    following: Next = Next.ALL_DONE,
) -> Journey:
    return Journey(add, review, compress, free, following)


STATES = {
    "nothing yet": made(
        AddStep(StepState.NOT_STARTED),
        ReviewStep(StepState.NOT_STARTED),
        CompressStep(StepState.NOT_STARTED),
        following=Next.ADD_CLIPS,
    ),
    "drive gone": made(review=ReviewStep(StepState.NOT_STARTED), following=Next.LIBRARY_MISSING),
    "update": made(review=ReviewStep(StepState.NOT_STARTED), following=Next.UPDATE),
    "folder missing, outdated": made(
        AddStep(StepState.NEEDS_YOU, 76, 2, (Path("D:/Captures"),)),
        ReviewStep(StepState.NOT_STARTED, outdated=True),
        CompressStep(StepState.NOT_STARTED),
        following=Next.REVIEW,
    ),
    "to do, checks": made(
        review=ASKING,
        compress=CompressStep(StepState.NOT_STARTED, to_do=12345),
        following=Next.COMPRESS,
    ),
    "problems only": made(
        compress=CompressStep(StepState.NEEDS_YOU, failed=1234), following=Next.COMPRESS
    ),
    "ready to free": made(free=READY, following=Next.FREE_UP),
    "part replaced": made(
        free=FreeStep(StepState.IN_PROGRESS, ready=12345, ready_bytes=GB, replaced=12345),
        following=Next.FREE_UP,
    ),
    "held": made(
        free=FreeStep(
            StepState.NEEDS_YOU,
            replaced=12345,
            held_bytes=1234 * GB,
            apart_bytes=123 * GB,
            apart=(Path("E:/Clips/Anno"),),
        )
    ),
    "all done": made(free=FreeStep(StepState.DONE, replaced=12, freed_bytes=1234 * GB)),
}


@pytest.fixture
def window(qtbot: QtBot, session: Session, tmp_path: Path) -> MainWindow:
    captures = make_names(tmp_path / "Captures", "Anno/a.mp4")
    out = (tmp_path / "out").resolve()
    save_layout(Layout(out).with_source(captures, Kind.COLLECTION))
    session.set_out_dir(out)
    made_window = MainWindow(session)
    qtbot.addWidget(made_window)
    made_window.resize(made_window.minimumSize())
    made_window.show()
    settle_steps(qtbot, session)
    return made_window


def inject(session: Session, journey: Journey) -> None:
    matches = (("Rocket League", "Rocket League (Old recordings)"),) * journey.review.similar
    session.steps = Steps(journey, matches)
    session.steps_changed.emit()
    QApplication.processEvents()


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_every_step_state_fits_on_every_step_page(
    qtbot: QtBot,
    qapp: QApplication,
    window: MainWindow,
    make_overview: Callable[[Session], LibraryOverview],
    dark: bool,
) -> None:
    theme.apply(qapp, dark=dark)
    session = window.session
    for scanned in (False, True):
        if scanned:
            make_overview(session)
        for page in (window.start, window.add, window.overview, window.compress, window.free):
            window._show(window.pages.index(page))
            settle(qtbot, page)
            settle_steps(qtbot, session)
            for name, journey in STATES.items():
                inject(session, journey)
                qtbot.wait(5)
                assert cut_texts(window) == [], f"{page.title}: {name}, scanned={scanned}"
    window.close()


def test_the_sidebar_says_where_each_step_stands(window: MainWindow) -> None:
    session = window.session
    inject(session, STATES["to do, checks"])
    said = {step: button.status.text() for step, button in window.steps.items()}
    assert said[Step.ADD] == "1,234 games in 12 folders"
    assert said[Step.REVIEW] == "1,302 things to check"
    assert said[Step.COMPRESS] == "12,345 clips to do"
    assert window.steps[Step.REVIEW].badge.look == "warn"
    assert window.steps[Step.COMPRESS].badge.look == "next"
    session.set_running(Step.COMPRESS, "212 of 1,386 done")
    assert window.steps[Step.COMPRESS].status.text() == "212 of 1,386 done"
    session.set_running(Step.COMPRESS, None)
    assert window.steps[Step.COMPRESS].status.text() == "12,345 clips to do"
    window.close()


def test_a_click_on_a_steps_words_opens_it(qtbot: QtBot, window: MainWindow) -> None:
    window.steps[Step.COMPRESS].click()
    assert window.current_page is window.compress
    window.close()


def test_start_leads_to_a_scan_only_when_asked(qtbot: QtBot, window: MainWindow) -> None:
    session = window.session
    for page in window.pages:
        window._show(window.pages.index(page))
    assert session.overview is None and not window.overview.busy
    window.show_page(type(window.start))
    settle_steps(qtbot, session)
    press(window.start, "Scan my clips")
    assert window.current_page is window.overview
    settle(qtbot, window.overview)
    assert session.overview is not None
    window.close()


def test_a_finished_step_shows_the_next_and_its_button_leads_there(
    qtbot: QtBot, window: MainWindow, make_overview: Callable[[Session], LibraryOverview]
) -> None:
    session = window.session
    make_overview(session)
    window.show_page(OverviewPage)
    settle_steps(qtbot, session)
    inject(session, STATES["ready to free"])
    assert "Next: Free up space" in texts(window.overview)
    press(window.overview, "Go to Free up space")
    assert window.current_page is window.free
    window.show_page(CompressPage)
    settle(qtbot, window.compress)
    settle_steps(qtbot, session)
    inject(session, STATES["ready to free"])
    assert "Next: Free up space" in texts(window.compress)
    inject(session, STATES["to do, checks"])
    assert "Next: Free up space" not in texts(window.compress)
    window.close()


def test_a_step_that_cannot_do_anything_points_to_the_one_missing(
    qtbot: QtBot, window: MainWindow
) -> None:
    window.show_page(CompressPage)
    settle(qtbot, window.compress)
    press(window.compress, "Go to Review library")
    assert window.current_page is window.overview and not window.overview.busy
    window.close()


def test_a_suggested_library_makes_way_for_a_folder_of_clips(
    qtbot: QtBot,
    session: Session,
    videos: Path,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Path] = []

    def ask(_parent: object, layout: Layout, _folder: Path, _found: object) -> None:
        asked.append(layout.out_dir)

    monkeypatch.setattr(folder_dialogs, "ask_add", ask)
    captures = make_names(tmp_path / "Captures", "Anno/a.mp4")
    page = AddClipsPage(session)
    qtbot.addWidget(page)
    page._save(page.layout_shown.with_source(captures, Kind.COLLECTION))
    assert page.setup is not None and page.setup.out_dir == videos / "clipdump"
    clips = make_names(videos / "clipdump", "Halo/b.mp4")
    page.add(clips / "Halo")
    settle(qtbot, page)
    assert shown.errors == []
    assert len(asked) == 1 and asked[0] != videos / "clipdump"


def test_step_four_says_what_is_missing(
    qtbot: QtBot, window: MainWindow, make_overview: Callable[[Session], LibraryOverview]
) -> None:
    session = window.session
    window.show_page(QuarantinePage)
    settle(qtbot, window.free)
    settle_steps(qtbot, session)
    press(window.free, "Go to Review library")
    assert window.current_page is window.overview and not window.overview.busy
    window.show_page(QuarantinePage)
    settle(qtbot, window.free)
    settle_steps(qtbot, session)
    inject(session, STATES["ready to free"])
    assert not window.free.waiting.isVisible()
    window.close()
