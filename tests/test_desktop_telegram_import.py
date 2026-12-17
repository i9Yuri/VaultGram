from contextlib import contextmanager
from threading import Event

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QMessageBox

from test_core_storage import vault
from test_desktop import app as desktop_app
from test_desktop import until
from test_telegram_import import SOURCE, ImportTransport
from vaultgram.ui.controller import DesktopController
from vaultgram.ui.telegram_import import TelegramImportDialog
from vaultgram.ui.window import VaultWindow

app = desktop_app


def test_import_menu_dialog_filters_and_enqueues_in_background(app, tmp_path, monkeypatch):
    transport = ImportTransport()
    transport.add("a.txt", b"a")
    transport.add("b.txt", b"b")
    entered, release = Event(), Event()
    list_documents = transport.import_documents

    def gated_list(*args):
        entered.set()
        assert release.wait(5)
        return list_documents(*args)

    transport.import_documents = gated_list

    @contextmanager
    def session(*_):
        with vault(tmp_path / "db", transport) as service:
            service.mkdir("Destino")
            yield service

    controller = DesktopController(session)
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    window = VaultWindow(controller, settings)
    window.show()
    stopped = []
    controller.closed.connect(lambda: stopped.append(True))
    try:
        controller.connect_session(1)
        until(app, window._can_create)
        action = next(
            action
            for action in window.new_menu.actions()
            if action.text() == "Importar do Telegram"
        )
        action.trigger()
        until(app, lambda: window.findChild(TelegramImportDialog) is not None)
        dialog = window.findChild(TelegramImportDialog)
        assert dialog is not None
        dialog.address.setText(str(SOURCE))
        dialog.open_source.click()
        until(app, entered.is_set)
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        until(app, lambda: ticks)
        assert not dialog.confirm.isEnabled()
        release.set()
        until(app, lambda: dialog.table.rowCount() == 2)
        dialog.query.setText("a.txt")
        dialog.search.click()
        until(app, lambda: dialog.table.rowCount() == 1)
        dialog.table.selectRow(0)
        dialog.destination.setCurrentIndex(dialog.destination.findText("    Destino"))

        def confirm(box):
            assert box.text().startswith("Importar 1 item de ")
            assert box.button(QMessageBox.StandardButton.Cancel).text() == "Cancelar"
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(QMessageBox, "exec", confirm)
        dialog.confirm.click()
        until(app, lambda: window.route.page == "transfers")
        until(app, lambda: len(transport.copies) == 1)
        assert transport.copies[0].ref.unique_id == "uid-1"
    finally:
        release.set()
        window.hide()
        controller.close()
        until(app, lambda: stopped)


def test_long_destination_keeps_import_dialog_compact(app):
    name = "Pasta de destino com um nome comprido " * 8
    dialog = TelegramImportDialog(None, ((None, name, 3),), None, None)
    dialog.show()
    try:
        app.processEvents()
        assert dialog.width() <= 720
        assert dialog.destination.currentText().strip() == name.strip()
        assert dialog.destination.toolTip() == dialog.destination.currentText()
    finally:
        dialog.close()
