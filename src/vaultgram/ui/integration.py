"""Integração com os aplicativos associados pelo sistema operacional."""

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

from vaultgram.local import is_link


def open_local(path: Path) -> bool:
    try:
        if any(is_link(item) for item in (path, *path.parents)) or not (
            path.is_file() or path.is_dir()
        ):
            return False
    except OSError:
        return False
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.absolute())))


def open_url(url: str) -> bool:
    return QDesktopServices.openUrl(QUrl(url))
