"""Draw src/clipdump/gui/icons/clipdump.svg into clipdump.ico, in every size Windows asks for.

Run it after changing the drawing: python tools/make-icon.py
The .ico is kept in git, so building the app does not need this.
"""

from __future__ import annotations

import struct
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

ICONS = Path(__file__).resolve().parents[1] / "src" / "clipdump" / "gui" / "icons"
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def draw(renderer: QSvgRenderer, size: int) -> bytes:
    """One size, as the bytes of a PNG file."""
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(buffer.data().data())


def ico(pictures: dict[int, bytes]) -> bytes:
    """An .ico file: a header, one 16-byte entry per picture, then the pictures themselves."""
    head = struct.pack("<HHH", 0, 1, len(pictures))
    offset = len(head) + 16 * len(pictures)
    entries = b""
    for size, png in pictures.items():
        side = size % 256  # one byte; 0 stands for 256
        entries += struct.pack("<BBBBHHII", side, side, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
    return head + entries + b"".join(pictures.values())


renderer = QSvgRenderer(str(ICONS / "clipdump.svg"))
if not renderer.isValid():
    raise SystemExit("clipdump.svg cannot be read")
data = ico({size: draw(renderer, size) for size in SIZES})
(ICONS / "clipdump.ico").write_bytes(data)
print(f"Wrote {ICONS / 'clipdump.ico'} ({len(data):,} bytes)")
