import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from test_core_storage import MemoryTransport
from vaultgram.core.contracts import Change, Config, StorageIdentity, VaultError
from vaultgram.core.provisioning import ChannelAccess, ProductionSetup
from vaultgram.core.service import VaultService
from vaultgram.core.storage import load_storage_profile

BASE = -1_000_000_000_000


class Gateway:
    account_id = 987

    def __init__(self):
        self.channels = {}
        self.creations = 0
        self.fail_create = None

    def add(self, chat_id, description="", **flags):
        self.channels[chat_id] = ChannelAccess(chat_id, description, **flags), MemoryTransport()
        return chat_id

    def create_channel(self, title, description):
        self.creations += 1
        chat_id = self.add(BASE - self.creations, description)
        if self.fail_create:
            raise self.fail_create
        return chat_id

    @contextmanager
    def open_channel(self, identity, *, writable=False, message_id=None):
        access, transport = self.channels[identity.chat_id]
        transport.chat_id = identity.chat_id
        transport.environment = "production"
        transport.storage_identity = identity
        yield access, transport


@pytest.fixture
def environment(tmp_path):
    cfg, data = tmp_path / "config", tmp_path / "data"
    gateway = Gateway()
    return cfg, data, gateway


def test_create_publishes_empty_storage_identity_and_installs_profile(environment):
    cfg, data, gateway = environment
    with ProductionSetup(cfg, data, gateway) as setup:
        ready = setup.create("files", "Meu arquivo", confirm=True)
        assert ready.state == "ready"
        assert setup.resume() == ready
        assert gateway.creations == 1

    profile = load_storage_profile(cfg, data, "production")
    assert profile.identity == ready.identity
    assert profile.catalog_path.is_file()
    _, transport = gateway.channels[profile.identity.chat_id]
    documents = list(transport.documents())
    assert len(documents) == 1
    assert '"t":"storage"' in documents[0].caption
    with (
        gateway.open_channel(profile.identity) as (_, remote),
        VaultService(
            profile.catalog_path, remote, Config(profile.identity.chat_id, "files", "production")
        ) as svc,
    ):
        assert not svc.list()
        assert not svc.purge_available


@pytest.mark.parametrize(
    "failure", [VaultError("network", "Resposta perdida."), KeyboardInterrupt()]
)
def test_interruption_or_timeout_reconciles_by_nonce_without_new_channel(environment, failure):
    cfg, data, gateway = environment
    gateway.fail_create = failure
    with ProductionSetup(cfg, data, gateway) as setup:
        if isinstance(failure, KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                setup.create("files", "Primeiro título", confirm=True)
        else:
            assert (
                setup.create("files", "Primeiro título", confirm=True).state == "channel_uncertain"
            )

    gateway.add(BASE - 99, "Um canal com título parecido")
    with ProductionSetup(cfg, data, gateway) as setup:
        assert setup.resume().state == "channel_uncertain"
        assert setup.resume(channel_id=BASE - 99).state == "channel_uncertain"
        ready = setup.resume(channel_id=BASE - 1)
        assert ready.state == "ready"
        assert gateway.creations == 1


def test_existing_storage_requires_explicit_selection_and_recovers_references(
    environment, tmp_path
):
    cfg, data, gateway = environment
    source = tmp_path / "source.bin"
    source.write_bytes(b"0123456789abcdef")
    identities = []
    nodes = []
    for i in (10, 11):
        chat = gateway.add(BASE - i)
        identity = StorageIdentity("production", chat, "existing")
        identities.append(identity)
        with gateway.open_channel(identity, writable=True) as (_, transport):
            config = Config(chat, identity.namespace, "production", volume_size=7)
            with VaultService(tmp_path / f"original-{i}.db", transport, config) as svc:
                folder = svc.mkdir("Pasta")
                tid = svc.enqueue_upload(source, folder)
                svc.run_ready()
                node = svc.transfer(tid).node_id
                svc.change([Change(node, "favorite", True)])
                svc.sync()
                svc.snapshot()
                svc._remote.publish("storage", "identity", {"v": 1, "identity": vars(identity)})
                nodes.append((folder, node, svc.get(node).sha256))
    with ProductionSetup(cfg, data, gateway) as setup:
        discovered = setup.discover([identities[1].chat_id, identities[0].chat_id])
        assert {candidate.identity for candidate in discovered.candidates} == set(identities)
        assert setup.status() is None
        ready = setup.recover(identities[1])
        assert ready.state == "ready"

    profile = load_storage_profile(cfg, data, "production")
    assert profile.identity == identities[1]
    folder, node, digest = nodes[1]
    with (
        gateway.open_channel(profile.identity) as (_, transport),
        VaultService(
            profile.catalog_path,
            transport,
            Config(profile.identity.chat_id, "existing", "production"),
        ) as svc,
    ):
        assert svc.list(folder)[0].id == node
        assert svc.get(node).favorite and svc.get(node).sha256 == digest
        dest = tmp_path / "restored.bin"
        tid = svc.enqueue_download(node, dest)
        svc.run_ready()
        assert svc.transfer(tid).state == "done"
        assert dest.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("flags", [{"private": False}, {"owner": False}, {"can_post": False}])
def test_discovers_no_candidate_in_unauthorized_channel(environment, flags):
    cfg, data, gateway = environment
    chat = gateway.add(BASE - 10)
    access, transport = gateway.channels[chat]
    gateway.channels[chat] = replace(access, **flags), transport
    with ProductionSetup(cfg, data, gateway) as setup:
        result = setup.discover([chat])
        assert not result.candidates
        assert result.issues[0].code == "forbidden"


def test_existing_catalog_is_never_replaced_and_test_channel_excluded(environment):
    cfg, data, gateway = environment
    chat_id = gateway.add(BASE - 77)
    cfg.mkdir()
    (cfg / "test_chat.json").write_text(json.dumps({"chat_id": chat_id}))
    with ProductionSetup(cfg, data, gateway) as setup:
        assert setup.discover([chat_id]).issues[0].code == "config"
        target = data / "production" / "vault.db"
        target.write_bytes(b"keep this file")
        with pytest.raises(VaultError, match="catálogo"):
            setup.create("files", "Name", confirm=True)
        assert target.read_bytes() == b"keep this file"
        assert not gateway.creations


def test_lost_marker_response_reuses_publication_and_does_not_create_again(
    environment, monkeypatch
):
    cfg, data, gateway = environment
    original = gateway.create_channel

    def create(title, marker):
        chat = original(title, marker)
        gateway.channels[chat][1].accept_then_fail = True
        return chat

    monkeypatch.setattr(gateway, "create_channel", create)
    with ProductionSetup(cfg, data, gateway) as setup:
        state = setup.create("files", "Dados", confirm=True)
        assert (state.state, state.error_code) == ("channel_bound", "network")
    with ProductionSetup(cfg, data, gateway) as setup:
        assert setup.resume().state == "ready"
    assert gateway.creations == 1
    assert len(gateway.channels[BASE - 1][1].data) == 1


def test_restart_after_catalog_install_retains_existing_inode(environment, monkeypatch):
    from vaultgram.core import provisioning

    cfg, data, gateway = environment
    original = provisioning._sync_path
    target = data / "production" / "vault.db"

    def interrupt(path):
        if path == target.parent and target.is_file():
            raise OSError("interrupted")
        original(path)

    with monkeypatch.context() as patch:
        patch.setattr(provisioning, "_sync_path", interrupt)
        with ProductionSetup(cfg, data, gateway) as setup:
            interrupted = setup.create("files", "Dados", confirm=True)
            assert (interrupted.state, interrupted.error_code) == ("local_ready", "setup_io")
    inode = target.stat().st_ino
    with ProductionSetup(cfg, data, gateway) as setup:
        assert setup.resume().state == "ready"
    assert target.stat().st_ino == inode


def test_unsupported_protocol_is_reported_for_explicit_channel(environment, tmp_path):
    cfg, data, gateway = environment
    chat = gateway.add(BASE - 10)
    identity = StorageIdentity("production", chat, "existing")
    source = tmp_path / "metadata"
    source.write_text("{}")
    with gateway.open_channel(identity, writable=True) as (_, transport):
        transport.send(
            source, 'VG2 {"v":2,"ns":"existing","t":"storage","u":"identity"}', lambda *_: None
        )
    with ProductionSetup(cfg, data, gateway) as setup:
        result = setup.discover([chat])
        assert not result.candidates
        assert result.issues[0].code == "unsupported_protocol"


def test_unmarked_legacy_history_requires_matching_production_profile(environment, tmp_path):
    cfg, data, gateway = environment
    chat = gateway.add(BASE - 33)
    identity = StorageIdentity("production", chat, "legacy")
    with (
        gateway.open_channel(identity, writable=True) as (_, remote),
        VaultService(tmp_path / "legacy.db", remote, Config(chat, "legacy", "production")) as svc,
    ):
        node = svc.mkdir("Pasta anterior")
        svc.sync()
    with ProductionSetup(cfg, data, gateway) as setup:
        assert setup.discover([chat]).issues[0].code == "storage_unverified"
        (cfg / "production" / "storage.json").write_text(json.dumps(vars(identity)))
        discovered = setup.discover([chat])
        assert [item.identity for item in discovered.candidates] == [identity]
        assert setup.recover(identity).state == "ready"
    with (
        gateway.open_channel(identity) as (_, remote),
        VaultService(
            data / "production" / "vault.db", remote, Config(chat, "legacy", "production")
        ) as svc,
    ):
        assert svc.get(node).name == "Pasta anterior"
