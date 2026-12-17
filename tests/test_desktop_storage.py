from contextlib import contextmanager
from threading import Event

from PySide6.QtCore import QSettings, QTimer

from test_core_storage import MemoryTransport
from test_desktop import app as desktop_app
from test_desktop import until
from test_provisioning import BASE, Gateway
from vaultgram.core.contracts import Config, StorageIdentity, VaultError
from vaultgram.core.provisioning import ProductionSetup, read_setup_status
from vaultgram.core.service import VaultService
from vaultgram.core.storage import load_storage_profile
from vaultgram.ui.controller import DesktopController, Route
from vaultgram.ui.window import VaultWindow

app = desktop_app


class DesktopBackend:
    def __init__(self, root):
        self.root = root
        self.gateway = Gateway()
        self.entered = Event()
        self.release = Event()
        self.remote = MemoryTransport()

    @contextmanager
    def session(self, profile, concurrency, report):
        if profile == "test":
            self.remote.environment = "test"
            config = Config(self.remote.chat_id, "test", "test")
            with VaultService(self.root / "test.db", self.remote, config) as svc:
                yield svc
        else:
            identity = load_storage_profile(
                self.root / "config", self.root / "data", "production"
            ).identity
            config = Config(identity.chat_id, identity.namespace, "production")
            with (
                self.gateway.open_channel(identity) as (_, remote),
                VaultService(self.root / "data/production/vault.db", remote, config) as svc,
            ):
                yield svc

    @contextmanager
    def setup(self, prompt, report):
        with ProductionSetup(self.root / "config", self.root / "data", self.gateway) as setup:
            yield setup

    def status(self):
        return read_setup_status(self.root / "data")


def test_live_controller_reuses_worker_and_resumes_uncertain_creation(app, tmp_path):
    backend = DesktopBackend(tmp_path)
    controller = DesktopController(None, storage=backend)
    stopped = []
    controller.closed.connect(lambda: stopped.append(True))
    attempt = backend.gateway.create_channel

    def create(title, marker):
        backend.entered.set()
        assert backend.release.wait(4)
        return attempt(title, marker)

    backend.gateway.create_channel = create
    backend.gateway.fail_create = VaultError("network", "Resposta perdida.")
    controller.connect_session(1)
    try:
        until(app, lambda: controller.ready)
        assert controller.active_identity.environment == "test"
        controller.create_storage("files", "Arquivos", confirm=True)
        until(app, backend.entered.is_set)
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        until(app, lambda: ticks)
        assert not controller.mutations_allowed
        assert not controller.switch_profile("production", 1)
        backend.release.set()
        until(app, lambda: controller.ready and controller.setup_status is not None)
        assert controller.setup_status.state == "channel_uncertain"
        controller.close()
        until(app, lambda: stopped)
        stopped.clear()
        controller = DesktopController(None, storage=backend)
        controller.closed.connect(lambda: stopped.append(True))
        controller.connect_session(1)
        until(app, lambda: controller.ready and controller.setup_status is not None)
        assert controller.setup_status.state == "channel_uncertain"
        backend.gateway.fail_create = None
        controller.resume_storage(channel_id=BASE - 1)
        until(app, lambda: controller.ready and controller.setup_status.state == "ready")
        assert backend.gateway.creations == 1
        assert controller.switch_profile("production", 1)
        until(
            app, lambda: controller.ready and controller.active_identity.environment == "production"
        )
        assert not controller.purge_available
        assert controller.switch_profile("test", 1)
        until(app, lambda: controller.ready and controller.active_identity.environment == "test")
    finally:
        backend.release.set()
        controller.close()
        until(app, lambda: stopped)


def test_settings_selects_and_recovers_only_the_chosen_catalog(app, tmp_path, monkeypatch):
    backend = DesktopBackend(tmp_path)
    first, second = [
        StorageIdentity("production", backend.gateway.add(BASE - number), "files")
        for number in (1, 2)
    ]
    for identity, name in ((first, "Primeira"), (second, "Segunda")):
        with (
            backend.gateway.open_channel(identity) as (_, remote),
            VaultService(
                tmp_path / f"{name}.db",
                remote,
                Config(identity.chat_id, identity.namespace, "production"),
            ) as service,
        ):
            service.mkdir(name)
            service.sync()
            service.snapshot()
            service._remote.publish("storage", "identity", {"v": 1, "identity": vars(identity)})

    controller = DesktopController(None, storage=backend)
    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    window = VaultWindow(controller, settings)
    monkeypatch.setattr(window, "_confirm", lambda *args: True)
    window.show()
    controller.connect_session(1)
    try:
        until(app, lambda: controller.ready)
        window._set_route(Route(page="settings"))
        panel = window.settings_page.storage_panel
        assert "Teste · Canal" in panel.identity.text()
        controller.discover_storage((first.chat_id, second.chat_id))
        # A descoberta reconstrói dois catálogos SQLite temporários antes de reabrir a sessão.
        until(app, lambda: controller.ready and panel.candidates.count() == 3, limit=8)
        assert not panel.recover_button.isEnabled()
        index = next(
            index
            for index in range(panel.candidates.count())
            if panel.candidates.itemData(index) == second
        )
        panel.candidates.setCurrentIndex(index)
        assert panel.recover_button.isEnabled()
        panel.recover_button.click()
        until(app, lambda: controller.ready and controller.setup_status is not None)
        assert controller.setup_status.identity == second
        assert settings.value("storage_profile", "test") == "test"
        controller.recover_storage(first)
        until(app, lambda: controller.ready and bool(controller.storage_message))
        assert controller.setup_status.identity == second
        panel.switch_button.click()
        until(app, lambda: controller.ready and controller.active_identity == second)
        assert "Produção · Canal" in panel.identity.text()
        assert settings.value("storage_profile") == "production"
        assert [node.name for node in controller._service.list()] == ["Segunda"]
    finally:
        window.close()
        until(app, lambda: not window.isVisible())


def test_switch_waits_for_pending_transfers_without_changing_profile(app, tmp_path):
    backend = DesktopBackend(tmp_path)
    controller = DesktopController(None, storage=backend)
    stopped = []
    controller.closed.connect(lambda: stopped.append(True))
    controller.connect_session(1)
    try:
        until(app, lambda: controller.ready)
        source = tmp_path / "arquivo"
        source.write_bytes(b"teste")
        transfer = controller._service.enqueue_upload(source)
        controller._service.pause(transfer)
        assert controller.switch_profile("production", 1)
        until(app, lambda: controller.ready and not controller.storage_busy)
        assert "transferências pendentes" in controller.storage_message
        assert controller.profile == "test"
        assert controller._service.transfer(transfer).state == "paused"
        controller._service.cancel(transfer)
        assert controller.switch_profile("production", 1)
        until(app, lambda: controller.ready and "Voltando" in controller.storage_message)
        assert controller.active_identity.environment == "test"
    finally:
        controller.close()
        until(app, lambda: stopped)
