"""Inicialização desktop do VaultGram no KDE Plasma."""

import argparse
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from vaultgram.core.contracts import Config, VaultError
from vaultgram.core.service import VaultService

DESKTOP_ID = "io.github.i9Yuri.VaultGram"


@contextmanager
def desktop_session(database: Path, concurrency: int, report):
    from vaultgram.poc.tdlib_poc import DATA_DIR
    from vaultgram.transport.tdlib import open_test_session

    try:
        with TemporaryDirectory(prefix=".desktop-preflight-", dir=DATA_DIR):
            pass
    except FileNotFoundError:
        raise VaultError("auth_required", "O perfil local do Telegram ainda não existe.") from None
    except OSError:
        raise VaultError(
            "profile_read_only", "O perfil local do Telegram está sem acesso de escrita."
        ) from None
    with open_test_session(report=report) as transport:
        config = Config(transport.chat_id, "desktop-v1", "test", concurrency=concurrency)
        with VaultService(database, transport, config) as service:
            yield service


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-ui", action="store_true", help="Valida a abertura offscreen sem Telegram."
    )
    args = parser.parse_args()
    if args.check_ui:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"

    from PySide6.QtCore import QSettings, QStandardPaths, QTimer
    from PySide6.QtWidgets import QApplication

    from vaultgram.ui.controller import DesktopController
    from vaultgram.ui.pages import concurrency_preference, queue_mode_preference
    from vaultgram.ui.window import VaultWindow

    app = QApplication([sys.argv[0]])
    app.setApplicationName("vaultgram")
    app.setApplicationDisplayName("VaultGram")
    app.setDesktopFileName(DESKTOP_ID)
    app.setStyle("Fusion")

    if args.check_ui:

        @contextmanager
        def disabled_session(_concurrency, _report):
            raise VaultError("auth_required", "Perfil de verificação offscreen.")
            yield

        with TemporaryDirectory(prefix="vaultgram-ui-check-") as work:
            settings = QSettings(str(Path(work) / "ui.ini"), QSettings.Format.IniFormat)
            controller = DesktopController(disabled_session)
            window = VaultWindow(controller, settings)
            window.resize(1366, 768)
            window.show()
            outcome = {"ok": False}

            def finish(state: str, _message: str):
                if state == "auth_required":
                    outcome["ok"] = window.isVisible() and window.width() == 1366
                    window.close()

            controller.session_changed.connect(finish)
            QTimer.singleShot(0, lambda: controller.connect_session(1))
            QTimer.singleShot(5000, window.close)
            exit_code = app.exec()
        if not exit_code and outcome["ok"]:
            print("VaultGram UI OK | Qt offscreen | 1366 × 768 | sessão simulada")
            return 0
        return exit_code or 1

    config_dir = Path(
        QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppConfigLocation)
    )
    data_dir = Path(
        QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    )
    settings = QSettings(str(config_dir / "desktop.ini"), QSettings.Format.IniFormat)
    database = data_dir / "desktop" / "vault-test.db"
    controller = DesktopController(
        lambda concurrency, report: desktop_session(database, concurrency, report)
    )
    window = VaultWindow(controller, settings)
    window.show()
    QTimer.singleShot(
        0,
        lambda: controller.connect_session(
            concurrency_preference(settings), queue_mode_preference(settings)
        ),
    )
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
