"""Merging and separating games in the app, the library dialog and the blocked clips of step 2.

Clips are only names here; what a merge does to the copies is covered by the core's tests.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QDialog
from pytestqt.qtbot import QtBot

from clipdump.core.merging import CopiesMoved, Merge, MergePreview
from clipdump.core.overview import LibraryOverview
from clipdump.core.sources import Kind, Layout, load_layout, save_layout
from clipdump.gui import folder_dialogs, merge_dialogs
from clipdump.gui.main_window import MainWindow
from clipdump.gui.pages.compress import CompressPage, View
from clipdump.gui.pages.folders import FoldersPage
from clipdump.gui.pages.overview import OverviewPage
from clipdump.gui.session import Session

from .conftest import GAMES, Shown
from .support import cut_texts, make_names, press, settle, settle_steps, texts

LONG = "Tom Clancy's Rainbow Six Siege Operation Deadly Omen"


def library(tmp_path: Path, session: Session, *names: str) -> Path:
    root = make_names(tmp_path / "Captures", *names)
    out = (tmp_path / "out").resolve()
    save_layout(Layout(out).with_source(root, Kind.COLLECTION))
    session.set_out_dir(out)
    return root


def open_folders(qtbot: QtBot, session: Session) -> MainWindow:
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    window.show_page(FoldersPage)
    settle(qtbot, window.folders)
    return window


def shared_names(session: Session) -> dict[str, int]:
    layout = load_layout(session.out_dir or Path())
    found = {layout.name_of(f[0]).name: len(f) for f in layout.folders_by_name().values()}
    return {name: count for name, count in found.items() if count > 1}


def test_the_matches_are_merged_after_the_dialog_alone(
    qtbot: QtBot, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown: Shown
) -> None:
    library(tmp_path, session, "Anno/a.mp4", "[PC] Anno/b.mp4")
    window = open_folders(qtbot, session)
    offered: list[tuple[MergePreview, bool]] = []

    def yes(
        _parent: object, found: Sequence[tuple[MergePreview, bool]], _keep: object
    ) -> list[Merge]:
        offered.extend(found)
        return [preview.merge for preview, _likely in found]

    monkeypatch.setattr(merge_dialogs, "ask_merge", yes)
    press(window.folders, "Check matches...")
    settle(qtbot, window.folders)
    assert len(offered) == 1 and offered[0][1]
    assert list(shared_names(session).values()) == [2]
    assert shown.called("ask_moves") == [] and shown.errors == []
    assert "Separate..." in texts(window.folders)


def test_the_dialog_says_which_copies_move_and_then_they_do(
    qtbot: QtBot, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown: Shown
) -> None:
    root = library(tmp_path, session, "Anno/a.mp4", "Anno (PC)/b.mp4")
    out = session.out_dir or Path()
    shutil.copytree(root, out, dirs_exist_ok=True)  # the finished copies: same times
    window = open_folders(qtbot, session)
    words: list[str] = []

    def yes(
        _parent: object,
        found: Sequence[tuple[MergePreview, bool]],
        keep: Callable[[Merge], bool],
    ) -> list[Merge]:
        dialog = merge_dialogs.MergeDialog(found, keep)
        check(qtbot, dialog)
        words.append(texts(dialog))
        assert dialog.merges() == []  # a label at the end is only a maybe: not ticked
        dialog.choices[0][1].setChecked(True)
        return dialog.merges()

    monkeypatch.setattr(merge_dialogs, "ask_merge", yes)
    press(window.folders, "Check matches...")
    settle(qtbot, window.folders)
    assert shown.errors == [] and len(words) == 1
    assert "1 compressed copy moves from Anno (PC) to Anno." in words[0]
    assert (out / "Anno" / "b.mp4").is_file() and not (out / "Anno (PC)").exists()


def test_no_matches_says_so(qtbot: QtBot, session: Session, tmp_path: Path, shown: Shown) -> None:
    library(tmp_path, session, "Anno/a.mp4", "Rust/b.mp4")
    window = open_folders(qtbot, session)
    press(window.folders, "Check matches...")
    settle(qtbot, window.folders)
    assert shown.titles() == ["No matches"] and shown.called("ask_merge") == []


def test_keep_separate_is_saved_even_if_the_dialog_is_cancelled(
    qtbot: QtBot, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library(tmp_path, session, "Anno/a.mp4", "[PC] Anno/b.mp4")
    window = open_folders(qtbot, session)

    def keep_then_cancel(
        _parent: object,
        found: Sequence[tuple[MergePreview, bool]],
        keep: Callable[[Merge], bool],
    ) -> list[Merge]:
        assert keep(found[0][0].merge)
        return []

    monkeypatch.setattr(merge_dialogs, "ask_merge", keep_then_cancel)
    press(window.folders, "Check matches...")
    settle(qtbot, window.folders)
    assert load_layout(session.out_dir or Path()).kept_apart and shared_names(session) == {}


def test_merging_and_separating_by_hand_ask_before_saving(
    qtbot: QtBot, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown: Shown
) -> None:
    root = library(tmp_path, session, "Anno/a.mp4", "Rust/b.mp4")
    window = open_folders(qtbot, session)
    merged = session.layout.merged([root / "Anno", root / "Rust"], "Anno")
    monkeypatch.setattr(merge_dialogs, "ask_merge_by_hand", lambda _p, _l: merged)
    press(window.folders, "Merge games...")
    settle(qtbot, window.folders)
    # Asked although no copy moves (invariant 13), and "no" saves nothing.
    assert len(shown.called("ask_moves")) == 1 and shared_names(session) == {}

    asked: list[str] = []

    def yes(*_args: object, **kwargs: object) -> bool:
        asked.append(str(kwargs["action"]))
        return True

    monkeypatch.setattr(folder_dialogs, "ask_moves", yes)
    press(window.folders, "Merge games...")
    settle(qtbot, window.folders)
    assert shared_names(session) == {"Anno": 2}

    apart = session.layout.separated(root / "Rust", "Rust")
    monkeypatch.setattr(folder_dialogs, "ask_separate", lambda _p, _l, _f: apart)
    QApplication.processEvents()
    press(window.folders, "Separate...")
    settle(qtbot, window.folders)
    assert shared_names(session) == {} and asked == ["Merge", "Separate"]


def test_step_2_offers_the_matches_and_shows_blocked_clips(
    qtbot: QtBot, session: Session, tmp_path: Path, shown: Shown
) -> None:
    library(tmp_path, session, "Anno/a.mp4", "[PC] Anno/b.mp4")
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    window.show_page(OverviewPage)
    window.overview.scan()
    settle(qtbot, window.overview)
    settle_steps(qtbot, session)
    press(window.overview, "See which")
    [(dialog,)] = shown.called("run")
    assert isinstance(dialog, QDialog)
    check(qtbot, dialog)
    press(window.overview, "Check matches...")
    assert window.current_page is window.folders
    settle(qtbot, window.folders)
    assert len(shown.called("ask_merge")) == 1


# --- Nothing is cut off -----------------------------------------------------------------------


def check(qtbot: QtBot, widget: QDialog | MainWindow, state: str = "") -> None:
    qtbot.addWidget(widget)
    widget.show()
    QApplication.processEvents()
    qtbot.wait(20)
    assert cut_texts(widget) == [], state


def previews(tmp_path: Path, count: int) -> list[tuple[MergePreview, bool]]:
    found: list[tuple[MergePreview, bool]] = []
    for n in range(count):
        folders = (tmp_path / "Captures" / f"{LONG} {n}", tmp_path / "Old" / f"{LONG} {n} (PC)")
        found.append(
            (
                MergePreview(
                    Merge(folders, f"{LONG} {n}"),
                    (CopiesMoved(f"{LONG} {n} (PC)", f"{LONG} {n}", 1234),),
                    3,
                    tuple((folders[1] / f"replay {i}.mp4", "same place") for i in range(9)),
                ),
                n % 2 == 0,
            )
        )
    return found


def test_the_merge_dialog(qtbot: QtBot, tmp_path: Path) -> None:
    kept: list[Merge] = []

    def keep(merge: Merge) -> bool:
        kept.append(merge)
        return True

    dialog = merge_dialogs.MergeDialog(previews(tmp_path, 20), keep)
    check(qtbot, dialog)
    assert dialog.merge_button.text() == "Merge 10 games" and dialog.height() <= 720
    press(dialog, "Keep separate")
    assert len(kept) == 1 and dialog.merge_button.text() == "Merge 9 games"
    check(qtbot, dialog, "after keep separate")
    one = merge_dialogs.MergeDialog(previews(tmp_path, 1), keep)
    check(qtbot, one, "one")


def test_the_merge_by_hand_dialog(qtbot: QtBot, session: Session, tmp_path: Path) -> None:
    library(tmp_path, session, *(f"{game}/a.mp4" for game in (*GAMES, LONG)))
    dialog = merge_dialogs.MergeByHandDialog(session.layout)
    check(qtbot, dialog)
    assert not dialog.merge_button.isEnabled()
    keys = [row.key for row in dialog.table.rows[:2]]
    dialog.table.set_checked(keys)
    assert dialog.name.text() == dialog.table.shown(keys[0])[0]
    assert dialog.merge_button.isEnabled()
    dialog.name.setText("a/b")
    assert not dialog.merge_button.isEnabled() and "cannot" in texts(dialog)
    check(qtbot, dialog, "bad name")


def test_the_separate_rename_library_and_move_dialogs(
    qtbot: QtBot, session: Session, tmp_path: Path
) -> None:
    root = library(tmp_path, session, f"{LONG}/a.mp4", "Anno/b.mp4")
    merged = session.layout.merged([root / LONG, root / "Anno"], "Anno")
    separate = folder_dialogs.NameDialog(merged, root / LONG, "Siege", separate=True)
    check(qtbot, separate, "separate")
    assert separate.use_button.isEnabled()
    rename = folder_dialogs.NameDialog(merged, root / LONG, "Anno")
    assert rename.result_layout is not None
    assert len(rename.result_layout.folders_called("Anno")) == 2  # the whole game, not split
    check(qtbot, rename, "rename")

    used = [
        folder_dialogs.UsedFolder(
            tmp_path / f"{LONG} {n}", "Clips from a, b and c" * 4, n % 2 == 0, "Last used today"
        )
        for n in range(8)
    ]
    forgotten: list[Path] = []
    dialog = folder_dialogs.LibraryDialog(session.out_dir, 2914, used, forgotten.append)
    check(qtbot, dialog, "library")
    assert dialog.height() <= 720
    press(dialog, "Remove from list")
    assert forgotten == [used[0].out]
    check(qtbot, folder_dialogs.LibraryDialog(None, None, [], forgotten.append), "no library")


def test_new_states_fit_the_smallest_window(
    qtbot: QtBot,
    session: Session,
    tmp_path: Path,
    make_overview: Callable[[Session], LibraryOverview],
) -> None:
    root = library(tmp_path, session, *(f"{game}/a.mp4" for game in (*GAMES, LONG)))
    layout = session.layout
    layout = layout.merged([root / LONG, root / GAMES[0]], LONG)
    save_layout(layout.merged([root / GAMES[1], root / GAMES[2]], GAMES[1]))
    session.reload()
    window = open_folders(qtbot, session)
    window.resize(window.minimumSize())
    check(qtbot, window, "folders with merged games")

    overview = make_overview(session)
    window.show_page(OverviewPage)
    page = window.overview
    page.games.set_checked([row.key for row in page.games.rows[:3]])
    assert page.ticked.isVisible()
    check(qtbot, window, "games ticked")
    page.open_game(overview.games[0].folder)
    page.clips.set_checked([row.key for row in page.clips.rows[:4]])
    check(qtbot, window, "clips ticked")

    compress = window.page(CompressPage)
    assert isinstance(compress, CompressPage)
    session.select(())
    window.show_page(CompressPage)
    settle(qtbot, compress)
    compress.games.set_checked([row.key for row in compress.games.rows[:3]])
    assert compress.ticked.isVisible()
    check(qtbot, window, "compress, games ticked")
    compress._view = View.DONE
    compress._show_view()
    assert compress.ticked.isHidden()  # nothing ticked among the (no) results
