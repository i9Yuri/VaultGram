from contextlib import contextmanager

import pytest

from test_core_storage import MemoryTransport
from test_desktop import app as desktop_app
from test_desktop import until
from test_purge_execution import PurgeTransportFake
from test_trash_retention import DEADLINE, trash
from vaultgram.core.contracts import Config
from vaultgram.core.service import VaultService
from vaultgram.ui.controller import DesktopController

app = desktop_app


@pytest.mark.parametrize("scenario", ["startup", "periodic", "disabled", "interrupted", "blocked"])
def test_controller_checks_retention_using_existing_workers(app, tmp_path, scenario):
    utc = [DEADLINE - 1 if scenario == "periodic" else DEADLINE]
    monotonic = [0]
    path = tmp_path / "retention.db"
    remote = MemoryTransport() if scenario == "disabled" else PurgeTransportFake()
    config = Config(remote.chat_id, "desktop_retention")
    checks = []

    class TrackedVault(VaultService):
        def prepare_retention(self):
            checks.append(utc[0])
            return super().prepare_retention()

    with VaultService(path, remote, config, clock_ns=lambda: utc[0]) as svc:
        node = svc.mkdir("Pasta")
        trash(svc, node)
        if scenario == "blocked":
            with svc._catalog.transaction() as db:
                db.execute("INSERT INTO meta VALUES('flight:unattributed','unknown')")
        svc.sync()
        if scenario == "interrupted":
            reserved_id = svc.prepare_retention().id

    @contextmanager
    def factory(_concurrency, _report):
        with TrackedVault(path, remote, config, clock_ns=lambda: utc[0]) as svc:
            yield svc

    controller = DesktopController(factory, retention_clock=lambda: monotonic[0])
    closed = []
    controller.closed.connect(lambda: closed.append(True))
    controller.connect_session(1)
    try:
        until(app, lambda: controller.ready and not controller._network_busy)
        if scenario == "disabled":
            assert checks == []
            assert controller.purge_operation is None
            assert controller.mutations_allowed
            return
        if scenario in {"periodic", "blocked"}:
            until(app, lambda: bool(checks) and not controller._network_busy)
            assert checks == [DEADLINE - 1 if scenario == "periodic" else DEADLINE]
            assert controller.purge_operation is None
            utc[0] = DEADLINE
            controller.poll()
            until(app, lambda: not controller._polling)
            assert len(checks) == 1
            monotonic[0] += 3600
            controller.poll()
        if scenario == "blocked":
            until(app, lambda: len(checks) == 2 and not controller._network_busy)
            assert not controller._service.purge_operations()
            assert controller.mutations_allowed
            return
        until(
            app,
            lambda: (
                controller.purge_operation is not None
                and controller.purge_operation.state == "done"
            ),
        )
        assert controller.purge_operation.automatic
        if scenario == "interrupted":
            assert controller.purge_operation.id == reserved_id
        assert len(checks) == (2 if scenario == "periodic" else 1)
    finally:
        controller.close()
        until(app, lambda: closed)
