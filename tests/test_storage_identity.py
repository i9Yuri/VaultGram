import json
import sqlite3
from dataclasses import replace

import pytest

from test_core_storage import MemoryTransport
from test_purge_execution import PurgeTransportFake
from vaultgram.core.contracts import Config, VaultError
from vaultgram.core.service import VaultService
from vaultgram.core.storage import StorageIdentity, load_storage_profile
from vaultgram.transport import tdlib

TEST_CHAT = -1000000000042
PROD_CHAT = -1000000000043


@pytest.fixture
def roots(tmp_path):
    config, data = tmp_path / "config", tmp_path / "data"
    (config / "production").mkdir(parents=True)
    (config / "test_chat.json").write_text(json.dumps({"chat_id": TEST_CHAT, "title": "renomeado"}))
    (config / "production" / "storage.json").write_text(
        json.dumps(
            {
                "environment": "production",
                "chat_id": PROD_CHAT,
                "namespace": "arquivos",
                "protocol_version": 1,
            }
        )
    )
    return config, data


def test_profiles_keep_legacy_and_isolate_production(roots):
    cfg, data = roots
    test = load_storage_profile(cfg, data, "test")
    prod = load_storage_profile(cfg, data, "production")
    assert test.identity == StorageIdentity("test", TEST_CHAT, "desktop-v1")
    assert prod.identity == StorageIdentity("production", PROD_CHAT, "arquivos")
    assert test.config_dir == cfg
    assert test.data_dir == data
    assert prod.config_dir == cfg / "production"
    assert prod.data_dir == data / "production"
    assert test.catalog_path != prod.catalog_path


@pytest.mark.parametrize(
    "override",
    [
        {"chat_id": TEST_CHAT},
        {"chat_id": True},
        {"namespace": "../x"},
        {"protocol_version": 2},
        {"environment": "test"},
    ],
)
def test_invalid_production_profile_never_falls_back(roots, override):
    cfg, data = roots
    path = cfg / "production" / "storage.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | override))
    with pytest.raises(VaultError, match="armazenamento"):
        load_storage_profile(cfg, data, "production")


def test_legacy_identity_is_upgraded_and_cannot_be_rebound(tmp_path):
    path = tmp_path / "vault.db"
    remote = MemoryTransport()
    cfg = Config(remote.chat_id, "legacy")
    with VaultService(path, remote, cfg) as svc:
        node = svc.mkdir("Dados")
        with svc._catalog.transaction() as db:
            db.execute(
                "UPDATE meta SET value=? WHERE key='identity'",
                (json.dumps(["simulation", cfg.chat_id, cfg.namespace], separators=(",", ":")),),
            )
    with VaultService(path, remote, cfg) as svc:
        assert svc.get(node).name == "Dados"
        with svc._catalog.transaction() as db:
            assert json.loads(
                db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()[0]
            ) == {
                "environment": "simulation",
                "chat_id": cfg.chat_id,
                "namespace": "legacy",
                "protocol_version": 1,
            }
    with pytest.raises(VaultError, match="outro armazenamento"):
        VaultService(path, remote, replace(cfg, namespace="other"))


def test_prod_transport_must_be_bound_and_cannot_adopt_a_test_catalog(tmp_path):
    path = tmp_path / "vault.db"
    test = MemoryTransport()
    test.chat_id, test.environment = TEST_CHAT, "test"
    with VaultService(path, test, Config(TEST_CHAT, "arquivos", "test")) as svc:
        svc.mkdir("Dados")
    prod = PurgeTransportFake()
    prod.chat_id, prod.environment = PROD_CHAT, "production"
    config = Config(PROD_CHAT, "arquivos", "production")
    with pytest.raises(VaultError):
        VaultService(tmp_path / "unbound.db", prod, config)
    assert not (tmp_path / "unbound.db").exists()
    prod.storage_identity = config.identity
    with pytest.raises(VaultError, match="outro armazenamento"):
        VaultService(path, prod, config)
    with VaultService(tmp_path / "prod.db", prod, config) as svc:
        assert not svc.purge_available
        svc.mkdir("Produção")
    with sqlite3.connect(tmp_path / "prod.db") as db:
        identity = json.loads(
            db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()[0]
        )
        assert identity["environment"] == "production"


def test_configured_transport_uses_numeric_identity_and_separate_profile(roots, monkeypatch):
    from test_core_tdlib import CAPTION, message
    from vaultgram.core.contracts import MessageRef

    cfg, data = roots
    profile = load_storage_profile(cfg, data, "production")
    cached = profile.data_dir / "tdlib_files" / "sample"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"abc")
    calls = []

    class StubTd:
        def __init__(self, *, policy):
            self.policy = policy

        def call(self, request, **_):
            self.policy.check(request)
            calls.append(request["@type"])
            if request["@type"] == "getChat":
                return {
                    "id": PROD_CHAT,
                    "title": "Nome alterado",
                    "message_auto_delete_time": 0,
                    "type": {
                        "@type": "chatTypeSupergroup",
                        "is_channel": True,
                        "supergroup_id": 43,
                    },
                }
            if request["@type"] == "getMessage":
                doc = {**message(), "chat_id": PROD_CHAT}
                self.policy.harvest(doc)
                return doc
            if request["@type"] == "downloadFile":
                return {"local": {"is_downloading_completed": True, "path": str(cached)}}
            return {
                "@type": "supergroup",
                "id": 43,
                "is_channel": True,
                "has_linked_chat": False,
                "status": {"@type": "chatMemberStatusCreator", "is_member": True},
            }

        def close(self):
            pass

    def credentials(config_dir, *, allow_env):
        assert config_dir == cfg / "production"
        assert not allow_env
        return 42, "synthetic"

    def authenticate(_td, _id, _hash, *, config_dir, data_dir, **_kwargs):
        assert (config_dir, data_dir) == (cfg / "production", data / "production")

    monkeypatch.setattr(tdlib, "Td", StubTd)
    monkeypatch.setattr(tdlib, "load_credentials", credentials)
    monkeypatch.setattr(tdlib, "authenticate", authenticate)
    with tdlib.open_storage_session(profile) as transport:
        assert transport.storage_identity == profile.identity
        assert not transport.purge_enabled
        with pytest.raises(tdlib.Forbidden):
            transport._td.policy.check({"@type": "getChat", "chat_id": TEST_CHAT})
        result = data / "result"
        transport.download(MessageRef(PROD_CHAT, 100, "unique"), CAPTION, result, lambda *_: None)
        assert result.read_bytes() == b"abc"
    assert calls == ["getChat", "getSupergroup", "getMessage", "downloadFile"]


def test_catalog_mismatch_is_detected_before_tdlib(roots, monkeypatch, tmp_path):
    profile = load_storage_profile(*roots, "production")
    remote = MemoryTransport()
    path = tmp_path / "test.db"
    with VaultService(path, remote, Config(remote.chat_id, "other")) as svc:
        svc.mkdir("Dados")

    def no_remote(*args, **kwargs):
        pytest.fail("Perfil incompatível acionou TDLib")

    monkeypatch.setattr(tdlib, "Td", no_remote)
    monkeypatch.setattr(tdlib, "load_credentials", no_remote)
    with (
        pytest.raises(VaultError, match="outro armazenamento"),
        tdlib.open_storage_session(profile, catalog_path=path),
    ):
        pass


def test_test_profile_cannot_point_to_configured_production_channel(roots):
    cfg, data = roots
    (cfg / "test_chat.json").write_text(json.dumps({"chat_id": PROD_CHAT}))
    with pytest.raises(VaultError, match="distintos"):
        load_storage_profile(cfg, data, "test")


def test_production_rejects_symlink_into_legacy_data(roots):
    cfg, data = roots
    data.mkdir()
    (data / "production").symlink_to(data, target_is_directory=True)
    with pytest.raises(VaultError, match="perfil próprios"):
        load_storage_profile(cfg, data, "production")


def test_credentials_and_session_paths_are_rejected_inside_repository(roots, tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    with pytest.raises(VaultError, match="fora de repositórios"):
        load_storage_profile(*roots, "production")
