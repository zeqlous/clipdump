"""gui/table.py: whole-row selection, keyboard, sorting, and columns that are never cut."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QVBoxLayout, QWidget
from pytestqt.qtbot import QtBot

from clipdump.gui.table import CHECK_WIDTH, HEADER, ROW, Cell, Column, Row, Table, table_card

COLUMNS = [
    Column("Game", stretch=True),
    Column("Size", "bar"),
    Column("Clips", "number", drop=2),
    Column("Saved", "number", drop=1),
]
SIZES = {"Apex": 30, "Halo": 10, "Valorant": 20, "Doom": 5}


def rows(**sizes: int) -> list[Row]:
    return [
        Row(
            name,
            (
                Cell(name),
                Cell(f"{size}.0 GB", size, length=size / 30, part=0.5),
                Cell(str(size * 3), size * 3),
                Cell("0", 0),
            ),
        )
        for name, size in sizes.items()
    ]


@pytest.fixture
def table(qtbot: QtBot) -> Table:
    widget = Table(COLUMNS, mode="check", opens=True, sort=(1, True))
    qtbot.addWidget(widget)
    widget.set_rows(rows(**SIZES))
    widget.resize(900, 400)
    widget.show()
    return widget


def click(
    qtbot: QtBot,
    table: Table,
    name: str,
    x: int = 300,
    modifier: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    point = QPoint(x, table.rowViewportPosition(table.row_of(name)) + 10)
    qtbot.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, modifier, point)


def test_a_click_anywhere_on_a_row_ticks_the_whole_row(qtbot: QtBot, table: Table) -> None:
    for x in (20, 300, 890):  # checkbox, name, last column
        click(qtbot, table, "Halo", x)
        assert table.checked() == ["Halo"] and table.is_selected(table.row_of("Halo"))
        click(qtbot, table, "Halo", x)
        assert table.checked() == []


def test_shift_click_ticks_a_range_and_ctrl_a_all(qtbot: QtBot, table: Table) -> None:
    click(qtbot, table, "Apex")
    click(qtbot, table, "Halo", modifier=Qt.KeyboardModifier.ShiftModifier)
    assert table.checked() == ["Apex", "Valorant", "Halo"]
    qtbot.keyClick(table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    assert len(table.checked()) == 4


def test_space_ticks_the_current_row_and_enter_opens_it(qtbot: QtBot, table: Table) -> None:
    table.set_current("Valorant")
    qtbot.keyClick(table, Qt.Key.Key_Space)
    assert table.checked() == ["Valorant"]
    with qtbot.waitSignal(table.opened) as opened:
        qtbot.keyClick(table, Qt.Key.Key_Return)
    assert opened.args == ["Valorant"]


def test_double_click_opens_without_changing_the_selection(qtbot: QtBot, table: Table) -> None:
    click(qtbot, table, "Doom")
    opened: list[object] = []
    table.opened.connect(opened.append)
    for name in ("Doom", "Apex"):
        point = QPoint(300, table.rowViewportPosition(table.row_of(name)) + 10)
        qtbot.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=point)
        qtbot.mouseDClick(table.viewport(), Qt.MouseButton.LeftButton, pos=point)
        assert table.checked() == ["Doom"]
    assert opened == ["Doom", "Apex"]


def test_headings_sort_and_the_first_one_ticks_everything(qtbot: QtBot, table: Table) -> None:
    assert [r.key for r in table.rows] == ["Apex", "Valorant", "Halo", "Doom"]
    table._heading_clicked(1)  # the name column: A to Z first
    assert [r.key for r in table.rows] == ["Apex", "Doom", "Halo", "Valorant"]
    table._heading_clicked(1)
    assert [r.key for r in table.rows] == ["Valorant", "Halo", "Doom", "Apex"]
    table._heading_clicked(3)  # numbers: largest first
    assert [r.key for r in table.rows] == ["Apex", "Valorant", "Halo", "Doom"]
    table._heading_clicked(0)
    assert len(table.checked()) == 4
    table._heading_clicked(0)
    assert table.checked() == []


def test_new_rows_keep_the_ticks_and_the_order(table: Table) -> None:
    table.set_checked(["Halo", "Doom"])
    table.set_rows(rows(Halo=50, Apex=30, Tekken=1))
    assert [r.key for r in table.rows] == ["Halo", "Apex", "Tekken"]
    assert table.checked() == ["Halo"]


def test_rows_hidden_by_a_filter_keep_their_ticks(qtbot: QtBot, table: Table) -> None:
    table.set_checked(["Halo"])
    table.set_filter(lambda row: "o" in str(row.key).casefold().replace("halo", ""))
    assert [r.key for r in table.rows] == ["Valorant", "Doom"]
    table._heading_clicked(0)
    assert table.checked() == ["Valorant", "Halo", "Doom"]
    table._heading_clicked(0)
    assert table.checked() == ["Halo"]
    qtbot.keyClick(table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    table.set_filter(lambda _row: True)
    assert len(table.rows) == 4 and table.checked() == ["Valorant", "Halo", "Doom"]


def test_a_totals_row_stays_on_top(qtbot: QtBot) -> None:
    table = Table(COLUMNS, sort=(1, True))
    qtbot.addWidget(table)
    cells = (Cell("All games"), Cell("65 GB", 65), Cell("0", 0), Cell("0", 0))
    table.set_rows([*rows(**SIZES), Row("all", cells, pinned=True)])
    table.sort_by(0, descending=True)
    assert table.rows[0].key == "all" and table.rows[1].key == "Valorant"


def test_columns_fit_their_content_and_narrow_windows_drop_them_in_order(
    qtbot: QtBot, table: Table
) -> None:
    def visible() -> list[str]:
        return [c.title for i, c in enumerate(COLUMNS) if not table.isColumnHidden(i + 1)]

    assert visible() == ["Game", "Size", "Clips", "Saved"]
    everything = CHECK_WIDTH + sum(table.needed_width(i) for i in range(4))
    for width, expected in (
        (900, ["Game", "Size", "Clips", "Saved"]),
        (everything - 1, ["Game", "Size", "Clips"]),
        (everything - table.needed_width(3) - 1, ["Game", "Size"]),
        (900, ["Game", "Size", "Clips", "Saved"]),
    ):
        table.resize(width, 400)
        assert visible() == expected, width
        for i, column in enumerate(COLUMNS):
            if column.title in expected and not column.stretch:
                assert table.columnWidth(i + 1) >= table.needed_width(i)


def test_few_rows_make_a_short_table_and_many_scroll(qtbot: QtBot) -> None:
    holder = QWidget()
    qtbot.addWidget(holder)
    table = Table(COLUMNS)
    layout = QVBoxLayout(holder)
    layout.addWidget(table_card(table), 1)
    holder.resize(800, 600)
    holder.show()
    table.set_rows(rows(Apex=1, Halo=2))
    qtbot.waitUntil(lambda: table.height() == HEADER + 2 * ROW)
    table.set_rows(rows(**{f"G{i}": i for i in range(1, 60)}))
    qtbot.waitUntil(lambda: table.height() > 500)
    assert table.verticalScrollBar().maximum() > 0


def test_dragging_reports_moves_and_one_row_is_selected(qtbot: QtBot) -> None:
    table = Table(COLUMNS, mode="one", reorder=True, sortable=False)
    qtbot.addWidget(table)
    table.set_rows(rows(**SIZES))
    table.resize(800, 300)
    table.show()
    moves: list[tuple[int, int]] = []
    table.moved.connect(lambda a, b: moves.append((a, b)))
    left = Qt.MouseButton.LeftButton
    qtbot.mousePress(table.viewport(), left, pos=QPoint(50, 10))
    assert table.current_key() == "Apex" and table.is_selected(0)
    qtbot.mouseMove(table.viewport(), QPoint(50, ROW + 10))
    qtbot.mouseMove(table.viewport(), QPoint(50, 2 * ROW + 10))
    qtbot.mouseRelease(table.viewport(), left, pos=QPoint(50, 2 * ROW + 10))
    qtbot.mouseMove(table.viewport(), QPoint(50, 10))
    assert moves == [(0, 1), (1, 2)]


def test_the_header_box_tells_all_some_and_none_apart(table: Table) -> None:
    def box() -> bytes:
        header = table.horizontalHeader()
        image = header.grab(header.rect().adjusted(0, 0, CHECK_WIDTH - header.width(), 0)).toImage()
        return bytes(image.constBits())

    pictures = []
    for names, state in (([], "none"), (["Halo"], "some"), (list(SIZES), "all")):
        table.set_checked(names)
        assert table.ticked() == state
        pictures.append(box())
    assert len(set(pictures)) == 3  # it was painted as "some" even with everything ticked
