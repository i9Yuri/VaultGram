from contextlib import contextmanager
from threading import Event

import pytest
from PySide6.QtCore import QItemSelectionModel, QSettings, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from test_core_storage import MemoryTransport, vault
from test_desktop import app as desktop_app
from test_desktop import until
from test_orphan_plan import stopped_upload
from test_purge_execution import PurgeTransportFake
from vaultgram.core.contracts import Change, VaultError
from vaultgram.ui.controller import DesktopController, Route
from vaultgram.ui.window import VaultWindow

app = desktop_app


@pytest.fixture
def desktop(app, tmp_path):
    @contextmanager
    def open_window(remote, *, seed=True, seed_orphan=False):
        @contextmanager
        def factory(_concurrency, _report):
            with vault(tmp_path / "catalog.db", remote) as svc:
                if seed:
                    folder = svc.mkdir("Pasta")
                    source = tmp_path / "file.txt"
                    source.write_bytes(b"12345678")
                    svc.enqueue_upload(source, folder)
                    svc.run_ready()
                    other = svc.mkdir("Outra")
                    svc.change([Change(folder, "trash"), Change(other, "trash")])
                    svc.sync()
                if seed_orphan:
                    stopped_upload(svc, remote, tmp_path)
                yield svc

        controller = DesktopController(factory)
        settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
        window = VaultWindow(controller, settings)
        window.show()
        controller.connect_session(1)
        try:
            # O perfil só fica pronto depois de gravar o catálogo de teste e seus volumes.
            until(app, lambda: controller.ready, limit=15)
            window._set_route(Route("trash"))
            until(
                app, lambda: window._listing is not None and window._listing.route.page == "trash"
            )
            yield window, controller
        finally:
            window.close()
            until(app, lambda: window._close_ready)

    return open_window


def test_selection_and_context_offer_definitive_deletion(app, desktop, monkeypatch):
    with desktop(PurgeTransportFake()) as (window, controller):
        calls = []
        monkeypatch.setattr(controller, "plan_purge", calls.append)

        def select_action():
            menu = QApplication.activePopupWidget()
            if menu:
                actions = [a for a in menu.actions() if a.text() == "Excluir definitivamente…"]
                if actions:
                    actions[0].trigger()
                menu.close()

        QTimer.singleShot(0, select_action)
        index = window.file_sort.index(0, 0)
        window._context(window.table, window.table.visualRect(index).center())
        assert len(calls[0]) == 1
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        window.table.selectionModel().select(window.file_sort.index(1, 0), flags)
        window.purge_button.click()
        window.empty_trash_button.click()
        assert len(calls[1]) == 2
        assert calls[2] is None


def test_disabled_desktop_explains_and_never_reserves(app, desktop):
    with desktop(MemoryTransport()) as (window, controller):
        assert not window.empty_trash_button.isEnabled()
        assert "desabilitada" in window.purge_note.text()
        controller.plan_purge(None)
        assert controller._service.purge_operations() == ()


def observe_dialog(window, response):
    captures = []
    timer = QTimer(window)

    def respond():
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, QMessageBox) and dialog.parentWidget() is window:
            captures.append(
                (dialog.text(), dialog.defaultButton().text() if dialog.defaultButton() else "")
            )
            timer.stop()
            if button := dialog.button(response):
                button.click()
            else:
                dialog.reject()

    timer.timeout.connect(respond)
    timer.start(10)
    return captures, timer


def test_confirmation_shows_recursive_counts_and_can_cancel(app, desktop):
    with desktop(PurgeTransportFake()) as (window, controller):
        seen, _timer = observe_dialog(window, QMessageBox.StandardButton.No)
        window.empty_trash_button.click()
        until(app, lambda: seen)
        summary, default = seen[0]
        assert all(text in summary for text in ("1 arquivo", "2 pastas", "8 B", "irreversível"))
        assert default == "Voltar"
        assert controller._service.purge_operations() == ()


def test_blockers_are_explained_without_reserving(app, desktop):
    with desktop(PurgeTransportFake()) as (window, controller):
        with controller._service._catalog.transaction() as db:
            db.execute("DELETE FROM volume")
        seen, _timer = observe_dialog(window, QMessageBox.StandardButton.Ok)
        window.empty_trash_button.click()
        until(app, lambda: seen)
        assert "propriedade" in seen[0][0]
        assert controller._service.purge_operations() == ()


@pytest.mark.parametrize("enabled", [False, True])
def test_orphan_maintenance_previews_and_requires_confirmation(app, desktop, enabled):
    remote = PurgeTransportFake() if enabled else MemoryTransport()
    with desktop(remote, seed_orphan=True) as (window, controller):
        window._set_route(Route("settings"))
        maintenance = window.settings_page.storage_panel.maintenance_button
        answer = QMessageBox.StandardButton.No if enabled else QMessageBox.StandardButton.Ok
        seen, _timer = observe_dialog(window, answer)
        maintenance.click()
        until(app, lambda: seen)
        assert "1 volume descartável" in seen[0][0]
        assert "7 B" in seen[0][0]
        assert controller._service.purge_operations() == ()
        if enabled:
            assert seen[0][1] == "Voltar"
            confirmed, _timer = observe_dialog(window, QMessageBox.StandardButton.Yes)
            maintenance.click()
            until(
                app, lambda: confirmed and "Limpeza simulada concluída" in window.purge_note.text()
            )
            assert controller.purge_operation.confirmed_volumes == 1
        else:
            assert "apenas em simulação" in seen[0][0]


def test_progress_uncertain_and_resume_after_reopening(app, desktop):
    remote = PurgeTransportFake()
    entered, release = Event(), Event()

    def lose_second_reply():
        if len(remote.calls) == 2:
            entered.set()
            assert release.wait(4)
            raise VaultError("network", "Resposta perdida.")

    remote.after_delete = lose_second_reply
    with desktop(remote) as (window, controller):
        try:
            _, _timer = observe_dialog(window, QMessageBox.StandardButton.Yes)
            window.empty_trash_button.click()
            until(app, entered.is_set)
            until(app, lambda: "1 de 2" in window.purge_note.text())
            assert "incerta" in window.purge_note.text()
            assert not controller.mutations_allowed
            assert not window.purge_resume.isEnabled()
        finally:
            release.set()
        until(app, window.purge_resume.isEnabled)
        assert "Resposta perdida" in window.purge_note.text()
        assert "concluída" not in window.purge_note.text().lower()
        assert controller.mutations_allowed
        assert not controller.can_recover
        assert not window.empty_trash_button.isEnabled()
        assert "transferências" in window.purge_note.text().lower()

        def published():
            with remote.lock:
                return any(b"Pasta independente" in data for _, data in remote.data.values())

        controller.mkdir("Pasta independente", None)
        until(app, published)
    remote.after_delete = lambda: None
    with desktop(remote, seed=False) as (window, controller):
        assert window.purge_resume.isEnabled()
        assert controller.mutations_allowed
        window.purge_resume.click()
        until(app, lambda: "Exclusão concluída" in window.purge_note.text())
        assert controller.mutations_allowed
        assert len(remote.calls) == 2


def test_retention_visible_in_list_grid_and_details(app, desktop):
    from PySide6.QtCore import Qt

    from vaultgram.ui.models import EXPIRATION, EXPIRATION_COLUMN

    with desktop(MemoryTransport()) as (window, controller):
        with controller._service._catalog.transaction() as db:
            db.execute("UPDATE node SET trashed_at=1 WHERE trashed_at IS NOT NULL")
        window._load()
        until(
            app,
            lambda: any(
                value[0] == "Prazo expirado" for value in window.file_model.retention.values()
            ),
        )
        assert not window.table.isColumnHidden(EXPIRATION_COLUMN)
        assert "automática também está desabilitada" in window.purge_note.text()
        index = window.file_sort.index(0, 0)
        expiry = index.siblingAtColumn(EXPIRATION_COLUMN)
        assert expiry.data() == "Prazo expirado"
        assert "UTC" in expiry.data(Qt.ItemDataRole.ToolTipRole)
        window.set_view("grid")
        assert window.grid.model().index(0, 0).data(EXPIRATION)[0] == expiry.data()
        window.table.selectRow(0)
        if not window.details_button.isChecked():
            window.details_button.click()
        _, field = window.details_panel.fields["expiration"]
        until(app, lambda: field.isVisible() and field.text() == expiry.data())
