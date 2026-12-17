"""Ponto de entrada dos pacotes desktop e diagnóstico local sem sessão."""

import json
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from vaultgram.__main__ import main
from vaultgram.core.contracts import Config, VaultError
from vaultgram.core.service import VaultService


def check_package():
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication, QLabel

    from vaultgram.poc.tdjson_ctypes import CtypesTdjson, _bundled_library
    from vaultgram.ui.icons import BRAND

    try:
        library = _bundled_library()
        backend = CtypesTdjson(library)
        option = json.loads(backend.td_execute(b'{"@type":"getOption","name":"version"}'))
        if option["value"] != "1.8.72":
            raise ValueError("esperada TDLib 1.8.72")
        transport = SimpleNamespace(
            chat_id=-100777, environment="simulation", documents=lambda: iter(())
        )
        with (
            TemporaryDirectory(prefix="vaultgram-package-check-") as work,
            VaultService(
                Path(work) / "check.db", transport, Config(transport.chat_id, "check")
            ) as vault,
        ):
            vault.recover()
            folder = vault.mkdir("vaultgram")
            if [item.id for item in vault.search("vaultgram")] != [folder]:
                raise ValueError("busca do catálogo FTS5 falhou")
        app = QApplication.instance() or QApplication([sys.argv[0]])
        icon = QIcon(str(BRAND))
        widget = QLabel()
        widget.setPixmap(icon.pixmap(64, 64))
        widget.show()
        app.processEvents()
        if widget.pixmap().isNull() or widget.grab().isNull():
            raise ValueError("renderização Qt falhou")
        widget.close()
        print(
            f"VaultGram pacote OK | TDLib 1.8.72 | SQLite {sqlite3.sqlite_version} FTS5 "
            f"| transporte simulado | Qt {app.platformName()}"
        )
    except (KeyError, OSError, TypeError, ValueError, VaultError, sqlite3.Error) as error:
        print(f"Falha no diagnóstico do VaultGram: {error.__cause__ or error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(check_package() if sys.argv[1:] == ["--check-package"] else main())
