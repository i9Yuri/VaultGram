"""Ícones vetoriais com a mesma espessura e grade óptica."""

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from .theme import NAVY

BRAND = Path(__file__).with_name("assets") / "vaultgram.svg"

PATHS = {
    "drive": "M5 6h14l3 9v4H2v-4z M2 15h20 M6 17h1m3 0h1",
    "folder": "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z",
    "file": "M6 3h8l4 4v14H6z M14 3v5h4 M9 13h6m-6 4h6",
    "image": "M4 5h16v14H4z M4 16l5-5 5 5 3-3 3 3 M15 9h.1",
    "video": "M4 5h16v14H4z M10 9l5 3-5 3z",
    "audio": "M9 17V6l10-2v11 M9 17a3 2 0 1 1-6 0 3 2 0 0 1 6 0 M19 15a3 2 0 1 1-6 0 3 2 0 0 1 6 0",
    "archive": "M5 3h14v18H5z M10 3v2m4 0v2m-4 0v2m4 0v2m-4 0v2m4 0v2m-4 2h4",
    "recent": "M12 7v5l3 2 M12 3a9 9 0 1 0 .01 0",
    "star": "m12 3 2.7 5.6 6.3.9-4.5 4.4 1 6.2-5.5-3-5.5 3 1-6.2L3 9.5l6.3-.9z",
    "transfers": "M7 20V4 M3 8l4-4 4 4 M17 4v16 m-4-4 4 4 4-4",
    "trash": "M4 6h16 M9 6V3h6v3 M6 6l1 15h10l1-15 M10 10v7m4-7v7",
    "settings": "M9 4h6l1 3 3 1v3l2 2-2 2v3l-3 1-1 2H9l-1-2-3-1v-3l-2-2 2-2V8l3-1z M12 10a3 3 0 1 0 .01 0",
    "search": "M10 4a6 6 0 1 0 .01 0 M15 15l5 5",
    "back": "m14 6-6 6 6 6 M8 12h12",
    "next": "m10 6 6 6-6 6 M16 12H4",
    "refresh": "M20 5v5h-5 M20 10a8 8 0 1 0 0 6",
    "list": "M9 6h12 M9 12h12 M9 18h12 M4 6h.1m0 6H4m0 6h.1",
    "grid": "M4 4h6v6H4z M14 4h6v6h-6z M4 14h6v6H4z M14 14h6v6h-6z",
    "info": "M12 3a9 9 0 1 0 .01 0 M12 11v6m0-10h.1",
    "upload": "M12 16V4 M7 9l5-5 5 5 M5 16v4h14v-4",
    "download": "M12 4v12 M7 11l5 5 5-5 M5 17v3h14v-3",
    "plus": "M12 5v14 M5 12h14",
    "chevron": "m9 6 6 6-6 6",
    "chevron-up": "m6 15 6-6 6 6",
    "chevron-down": "m6 9 6 6 6-6",
    "close": "m6 6 12 12M18 6 6 18",
    "move": "M4 9v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3 M4 9V6h5l2 2h9m-5-3 5 3-5 3",
    "edit": "m5 16 12-12 3 3L8 19l-4 1z M15 6l3 3",
    "status": "M12 4a8 8 0 1 0 .01 0 M8 12l3 3 5-6",
    "alert": "M12 4 2 20h20z M12 10v4m0 3h.1",
}


@lru_cache(maxsize=160)
def icon(name: str, color: str = NAVY["muted"]) -> QIcon:
    if name == "brand":
        return QIcon(str(BRAND))
    paths = PATHS[name]
    renderer = QSvgRenderer(
        QByteArray(
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            f'<path fill="none" stroke="{color}" stroke-width="1.65" stroke-linejoin="round" '
            f'stroke-linecap="round" d="{paths}"/></svg>'.encode()
        )
    )
    result = QIcon()
    for size in (16, 20, 24, 32, 48, 64, 96):
        pixels = QPixmap(size, size)
        pixels.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixels)
        renderer.render(painter)
        painter.end()
        result.addPixmap(pixels)
    return result
