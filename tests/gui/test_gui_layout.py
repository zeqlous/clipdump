"""Every page, in the states a user sees, at the window's default size: nothing is cut.

This replaces looking at screenshots. `support.cut_texts` measures every label, button, heading,
table cell and drop-down entry with its font against the room it has.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget
from pytestqt.qtbot import QtBot

from clipdump.core import quarantine as q
from clipdump.core.batch import FileResult, Status
from clipdump.core.hwdetect import HardwareReport
from clipdump.core.overview import LibraryOverview
from clipdump.core.presets import Encoder
from clipdump.core.sources import Kind, Layout, save_layout
from clipdump.core.vault import GameSnapshot, Vault, default_vault_path
from clipdump.gui import controls
from clipdump.gui.controls import ElidedText
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages import compress, edit
from clipdump.gui.pages.compress import View
from clipdump.gui.pages.quarantine import QuarantineState
from clipdump.gui.pages.settings import SettingsPage
from clipdump.gui.session import Recent, Session

from .conftest import GAMES, Shown
from .support import cut_texts, make_names, settle, settle_steps

CPU_ONLY = HardwareReport(listed=frozenset({Encoder.CPU}), working=frozenset({Encoder.CPU}))
GB = 2**30


@pytest.fixture(autouse=True)
def cpu_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compress, "detect_encoders", lambda: CPU_ONLY)
    monkeypatch.setattr(edit, "detect_encoders", lambda: CPU_ONLY)
    monkeypatch.setattr(edit, "detect_export_encoders", lambda _codec: CPU_ONLY)


def history(out: Path, root: Path) -> None:
    """Three recorded runs, for the Savings page."""
    with Vault.open(default_vault_path(out), clock=lambda: datetime(2026, 12, 1, tzinfo=UTC)) as v:
        for done in (0, 40, 1234):
            run = v.start_run(out_dir=str(out), preset="balanced", encoder="cpu", audio="all")
            v.add_snapshot(
                run,
                [
                    GameSnapshot(
                        game=name,
                        files=2000,
                        source_bytes=900 * GB,
                        compressed_files=done,
                        compressed_source_bytes=done * GB,
                        output_bytes=done * GB // 2,
                        skipped=3,
                        larger=2,
                        failed=1,
                        folder=str(root / name),
                    )
                    for name in GAMES[:4]
                ],
            )


def held_and_ready(root: Path, out: Path) -> tuple[QuarantineState, q.ReplacePlan]:
    """Made-up quarantine contents: many games, long names, large numbers."""
    entries, candidates = [], []
    for index, game in enumerate(GAMES):
        home = root / game
        name = f"{game}_replay_2026.11.30-23.59.59.mp4"
        kept = home / ".clipdump-quarantine" / name
        entries.append(
            q.Entry(
                str(index),
                str(home / name),
                str(kept),
                str(home / name),
                str(out / game / name),
                9 * GB,
                2 * GB,
                0,
                "2026-11-30T12:00:00+00:00",
                q.State.REPLACED,
            )
        )
        candidates.append(
            q.Candidate(
                home,
                game,
                home / name,
                out / game / name,
                home / name,
                kept,
                1234 * GB,
                456 * GB,
                0,
            )
        )
    state = QuarantineState(tuple(entries), 30, q.PurgeReport(30, (), True))
    skipped = (q.Skipped(root / "a.mp4", "the original changed"),)
    return state, q.ReplacePlan(out, tuple(candidates), skipped)


def test_no_page_cuts_text_at_the_default_size(
    qtbot: QtBot,
    session: Session,
    tmp_path: Path,
    clip_single_audio: Path,
    make_overview: Callable[[Session], LibraryOverview],
    shown: Shown,
) -> None:
    root = make_names(tmp_path / "Captures", *(f"{game}/a.mp4" for game in GAMES[:3]))
    other = make_names(tmp_path / "Old recordings", "Anno 1800/b.mp4")
    out = tmp_path / "out"
    layout = Layout(out).with_source(root, Kind.COLLECTION).with_source(other, Kind.COLLECTION)
    save_layout(layout)
    history(out, root)
    session.set_out_dir(out)
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    assert (window.width(), window.height()) == (1280, 800)

    def check(state: str) -> None:
        QApplication.processEvents()
        qtbot.wait(20)
        assert cut_texts(window) == [], state

    def open_page(page: object) -> None:
        window._show(window.pages.index(page))  # type: ignore[arg-type]
        settle(qtbot, page)  # type: ignore[arg-type]

    # Recent folders with many sources and long names, and one that is gone.
    long = tmp_path / ("Compressed recordings from the old computer " * 2).strip()
    save_layout(Layout(long).with_source(other, Kind.COLLECTION))
    session.set_out_dir(long)
    session.set_out_dir(tmp_path / "gone")
    session._write_recent([*session.recent(), Recent(tmp_path / "missing drive", None)])
    session.set_out_dir(out)
    window.start.refresh()
    settle_steps(qtbot, session)
    check("summary")
    window.open_home()
    settle(qtbot, window.home)
    check("home")
    open_page(window.add)
    check("add clips, set up")
    open_page(window.folders)
    check("manage folders")
    open_page(window.page(SettingsPage))
    check("settings")

    open_page(window.overview)
    check("overview, not scanned yet")
    overview = make_overview(session)
    games = window.overview.games
    games.set_checked([row.key for row in games.rows[:3]])
    check("overview")
    window.overview.open_game(overview.games[0].folder)
    window.overview.clips.set_checked([window.overview.clips.rows[0].key])
    assert window.overview.edit_button.isVisible()
    check("overview, one game, one clip ticked")

    page = window.page(compress.CompressPage)
    assert isinstance(page, compress.CompressPage)
    open_page(page)
    page.games.set_checked([row.key for row in page.games.rows[:3]])
    page._toggle_more()
    check("compress")
    page._view = View.RUN
    states = list(Status)
    page._results = [
        FileResult(f.video, states[i % len(states)], "some detail " * 9, None, 90_000_000, 75.0)
        for i, f in enumerate(overview.files[:60])
    ]
    page._show_results()
    page._show_view()
    check("compress, results")
    page._view = View.DONE
    page._show_view()
    page.results.set_checked([row.key for row in page.results.rows[:3]])
    assert page.ticked.isVisible() and page.ticked.targets.files
    check("compress, results ticked")

    cut = window.page(edit.EditPage)
    assert isinstance(cut, edit.EditPage)
    open_page(cut)
    cut.open_clip(clip_single_audio)
    settle(qtbot, cut)
    cut.player.set_marks(0.5, 2.0)
    check("edit, same quality")
    cut.precise.setChecked(True)
    check("edit, exact")
    cut.player.zoom_to_selection()
    check("edit, zoomed")
    cut.player._duration_changed(3_600_000)  # an hour: the long note and the longest times
    cut.player.timeline.zoom_in()
    check("edit, long clip, zoomed")
    cut.player._error(cut.player.player.error(), "unsupported format")
    check("edit, preview cannot play")
    cut.player.status.hide()
    cut.player.timeline.set_view(None)
    cut.make.choose("share")
    cut._toggle_more()
    cut.limit.combo.setCurrentIndex(cut.limit.combo.findData(None))  # "other": a field shows
    settle(qtbot, cut)
    check("edit, share")
    cut.show_view(edit.JOIN)
    cut.add_clip(clip_single_audio)
    cut.add_clip(clip_single_audio)
    cut.join_size.combo.setCurrentIndex(1)
    settle(qtbot, cut)
    check("edit, join")

    held = window.free
    open_page(held)
    state, plan = held_and_ready(root, out)
    held._stale = False  # type: ignore[attr-defined]
    held._show_state(state)  # type: ignore[attr-defined]
    held._show_plan(plan)  # type: ignore[attr-defined]
    check("quarantine, ready")
    held.games.opened.emit(held.games.rows[0].key)  # type: ignore[attr-defined]
    check("quarantine, one game")
    assert held.ticked.targets.games == (held.game,)  # type: ignore[attr-defined]
    held.clips.set_current(held.clips.rows[0].key)  # type: ignore[attr-defined]
    held._show_actions()  # type: ignore[attr-defined]
    assert held.ticked.targets.files == (held.clips.rows[0].key,)  # type: ignore[attr-defined]
    check("quarantine, one clip")
    held.go_back()
    held.view.choose("held")  # type: ignore[attr-defined]
    held.held.set_checked([row.key for row in held.held.rows])  # type: ignore[attr-defined]
    assert len(held.ticked.targets.files) == len(GAMES)  # type: ignore[attr-defined]
    check("quarantine, held")

    savings = next(p for p in window.pages if p.title == "Savings")
    open_page(savings)
    session.set_overview(overview)
    settle(qtbot, savings)
    check("savings, per game")
    savings.view.choose("runs")  # type: ignore[attr-defined]
    settle(qtbot, savings)
    check("savings, runs")

    assert shown.errors == []
    window.close()


def test_the_check_notices_cut_text(qtbot: QtBot) -> None:
    """A check that can never fail would prove nothing."""
    holder = QWidget()
    qtbot.addWidget(holder)
    words = ElidedText("A sentence that needs far more room", tone="text2")
    label, narrow = QLabel("A label with no room", holder), QPushButton("Start compressing", holder)
    words.setParent(holder)
    box = controls.combo([("Short", 1), ("A much longer entry than the box holds", 2)])
    box.setParent(holder)
    holder.show()
    for widget in (words, label, narrow, box):
        widget.setFixedWidth(40)
    QApplication.processEvents()
    found = "\n".join(cut_texts(holder))
    for expected in ("text shortened", "text cut", "button cut", "drop-down cut"):
        assert expected in found
