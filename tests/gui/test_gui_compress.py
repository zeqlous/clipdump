"""Compress page: selection, preview, a real run, cancel, and encoder errors."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from pytestqt.qtbot import QtBot

from clipdump.core.hwdetect import HardwareReport
from clipdump.core.overview import build_overview
from clipdump.core.presets import Encoder, get_preset
from clipdump.core.sources import resolve_scope
from clipdump.gui.pages import compress
from clipdump.gui.pages.compress import CompressPage
from clipdump.gui.session import Session

from .conftest import Shown

Held = Callable[..., AbstractContextManager[None]]  # the `held_elsewhere` fixture
CPU_ONLY = HardwareReport(listed=frozenset({Encoder.CPU}), working=frozenset({Encoder.CPU}))


@pytest.fixture(autouse=True)
def cpu_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """No hardware test encodes in these tests: this machine 'has' the CPU encoder only."""
    monkeypatch.setattr(compress, "detect_encoders", lambda: CPU_ONLY)


def ready_page(qtbot: QtBot, session: Session, library: Path, out: Path) -> CompressPage:
    session.set_folders(library, out)
    session.set_overview(
        build_overview(out, get_preset("balanced"), layout=resolve_scope(out, library).layout)
    )
    page = CompressPage(session)
    qtbot.addWidget(page)
    page.refresh()  # tests the encoders, as when the page is first shown
    qtbot.waitUntil(lambda: not page.busy)
    page.preset.setCurrentIndex(page.preset.findData("archive"))
    page.encoder.setCurrentIndex(page.encoder.findData("cpu"))
    page.ssim.setValue(0.9)
    return page


def files_named(page: CompressPage) -> dict[str, object]:
    return {item.text(0): item for item in page._files()}


def check_only(page: CompressPage, *names: str) -> None:
    for name, item in files_named(page).items():
        state = Qt.CheckState.Checked if name in names else Qt.CheckState.Unchecked
        item.setCheckState(0, state)  # type: ignore[attr-defined]


def run(qtbot: QtBot, page: CompressPage, *, dry_run: bool) -> None:
    page.run(dry_run=dry_run)
    qtbot.waitUntil(lambda: not page.busy, timeout=120_000)


def test_encoders_listed_are_auto_and_the_working_ones(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path
) -> None:
    page = ready_page(qtbot, session, library, tmp_path / "out")
    values = [page.encoder.itemData(i) for i in range(page.encoder.count())]
    assert values == ["auto", "cpu"]


def test_selection_maps_to_files_or_the_whole_library(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path
) -> None:
    page = ready_page(qtbot, session, library, tmp_path / "out")
    assert page.selection() is None
    assert "whole library" in page.selection_note.text()
    check_only(page, "clip a.mp4")
    assert page.selection() == (library / "Game One" / "clip a.mp4",)
    page._check_all(False)
    assert page.selection() == ()


def test_preview_writes_nothing_and_shows_the_plan(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path, shown: Shown
) -> None:
    out = tmp_path / "out"
    page = ready_page(qtbot, session, library, out)
    run(qtbot, page, dry_run=True)
    assert shown.messages == []
    assert page.summary.text().startswith("Plan: 3 file(s) to compress")
    assert page.results.rowCount() == 4
    assert not out.exists()


def test_a_real_run_compresses_the_selection(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path, shown: Shown
) -> None:
    out = tmp_path / "out"
    page = ready_page(qtbot, session, library, out)
    check_only(page, "clip a.mp4")
    with qtbot.waitSignal(session.library_changed, timeout=120_000):
        run(qtbot, page, dry_run=False)
    assert shown.messages == []
    assert page.summary.text().startswith("Done: 1 compressed")
    assert (out / "Game One" / "clip a.mp4").is_file()
    assert not (out / "Game One" / "clip b.mp4").exists()
    assert session.choice("encoder", "") == "cpu"  # remembered for next time


def test_cancel_stops_ffmpeg_and_leaves_no_partial(
    qtbot: QtBot,
    session: Session,
    library: Path,
    tmp_path: Path,
    shown: Shown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[subprocess.Popen[str]] = []
    real = subprocess.Popen

    class Recording(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    out = tmp_path / "out"
    page = ready_page(qtbot, session, library, out)

    def cancel_when_encoding(update: object) -> None:
        if isinstance(update, tuple) and update[0] == "progress":
            page._cancel()

    page.run(dry_run=False)
    assert page.task is not None
    page.task.progress.connect(cancel_when_encoding)
    qtbot.waitUntil(lambda: not page.busy, timeout=120_000)

    assert shown.messages == []
    assert page.summary.text().startswith("Cancelled after 0 compressed")
    assert "Cancelled" in page.current.text()
    assert not [p for p in out.rglob("*") if p.name.endswith(".partial")]
    assert not [p for p in out.rglob("*.mp4")]
    assert started and all(p.poll() is not None for p in started)


def test_an_explicit_encoder_that_does_not_work_is_an_error_not_a_downgrade(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path, shown: Shown
) -> None:
    out = tmp_path / "out"
    page = ready_page(qtbot, session, library, out)
    page.encoder.addItem("nvenc", "nvenc")  # as if remembered from another machine
    page.encoder.setCurrentIndex(page.encoder.findData("nvenc"))
    run(qtbot, page, dry_run=False)
    (kind, _title, message) = shown.messages[0]
    assert kind == "error" and "not available" in message
    assert not out.exists()


def test_a_folder_in_use_is_a_plain_error_and_nothing_is_written(
    qtbot: QtBot,
    session: Session,
    library: Path,
    tmp_path: Path,
    shown: Shown,
    held_elsewhere: Held,
) -> None:
    out = tmp_path / "out"
    page = ready_page(qtbot, session, library, out)
    with held_elsewhere(out, "replace"):
        run(qtbot, page, dry_run=False)
        assert shown.titles() == ["That folder is in use"]
        assert "already working on" in shown.messages[0][2]
        assert not list(out.rglob("*.mp4")) and not (out / ".clipdump" / "vault.db").exists()
        run(qtbot, page, dry_run=True)  # a preview only reads
    assert len(shown.messages) == 1


def test_no_folders_or_selection_is_a_warning(
    qtbot: QtBot, session: Session, library: Path, tmp_path: Path, shown: Shown
) -> None:
    page = CompressPage(session)
    qtbot.addWidget(page)
    page.run(dry_run=True)
    assert shown.titles() == ["Choose folders"]
    page2 = ready_page(qtbot, session, library, tmp_path / "out")
    page2._check_all(False)
    page2.run(dry_run=True)
    assert shown.titles()[-1] == "Nothing selected"
