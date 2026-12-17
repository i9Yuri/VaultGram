"""Inicialização desktop do VaultGram no Linux e no Windows."""

import argparse
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from vaultgram.core.contracts import VaultError
from vaultgram.local import WINDOWS, app_directories, private_dir

DESKTOP_ID = "io.github.i9Yuri.VaultGram"


def _desktop_paths(standard_paths):
    config, data, _ = app_directories()
    if WINDOWS:
        for directory in (config, data):
            private_dir(directory)
        return config, data, config, data
    settings = standard_paths.StandardLocation
    return (
        Path(standard_paths.writableLocation(settings.AppConfigLocation)),
        Path(standard_paths.writableLocation(settings.AppLocalDataLocation)),
        config,
        data,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-ui", action="store_true", help="Valida a abertura offscreen sem Telegram."
    )
    args = parser.parse_args()
    if args.check_ui:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"

    from PySide6.QtCore import QSettings, QStandardPaths, QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox

    from vaultgram.ui.controller import DesktopController
    from vaultgram.ui.first_run import FirstRun
    from vaultgram.ui.pages import concurrency_preference, queue_mode_preference
    from vaultgram.ui.storage import DesktopStorage, startup_profile
    from vaultgram.ui.window import VaultWindow

    app = QApplication([sys.argv[0]])
    app.setApplicationName("vaultgram")
    app.setApplicationDisplayName("VaultGram")
    if not WINDOWS:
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
            wizard = FirstRun(
                DesktopStorage(Path(work) / "config", Path(work) / "data", Path(work) / "test.db")
            )
            for width, height in ((1920, 1080), (1366, 768)):
                window.resize(width, height)
                window.show()
                wizard.show()
                app.processEvents()
                if (
                    window.size().toTuple() != (width, height)
                    or wizard.width() > width
                    or wizard.height() > height
                    or window.grab().isNull()
                    or wizard.grab().isNull()
                ):
                    wizard.close()
                    window.close()
                    return 1
                wizard.hide()
            wizard.close()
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
            print(
                "VaultGram UI OK | Qt offscreen | 1366 × 768 e 1920 × 1080 | assistente e sessão simulada"
            )
            return 0
        return exit_code or 1

    try:
        config_dir, data_dir, config_root, data_root = _desktop_paths(QStandardPaths)
    except (OSError, ValueError):
        QMessageBox.critical(
            None, "VaultGram", "Não foi possível abrir os diretórios privados do aplicativo."
        )
        return 1
    settings = QSettings(str(config_dir / "desktop.ini"), QSettings.Format.IniFormat)
    database = data_dir / "desktop" / "vault-test.db"
    storage = DesktopStorage(config_root, data_root, database)
    preferred = settings.value("storage_profile", "", type=str)
    pending = settings.value("first_run_pending", False, type=bool)
    profile = startup_profile(storage, preferred, pending=pending)
    window = None

    def open_main(environment):
        nonlocal window
        controller = DesktopController(None, storage=storage, profile=environment)
        window = VaultWindow(controller, settings)
        window.show()
        QTimer.singleShot(
            0,
            lambda: controller.connect_session(
                concurrency_preference(settings), queue_mode_preference(settings)
            ),
        )

    if profile is None:
        wizard = FirstRun(storage)
        settings.setValue("first_run_pending", True)
        settings.sync()

        def finish_setup():
            settings.setValue("storage_profile", "production")
            settings.remove("first_run_pending")
            settings.sync()
            open_main("production")

        wizard.completed.connect(finish_setup)
        wizard.show()
    else:
        open_main(profile)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
