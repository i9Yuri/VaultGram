"""Provisionamento de produção com intenção durável e seleção explícita de canal."""

import json
import os
import sqlite3
from collections.abc import Iterable
from contextlib import AbstractContextManager, closing, contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from typing import Protocol
from uuid import uuid4

from vaultgram.local import (
    WINDOWS,
    is_link,
    private_dir,
    publish_bytes,
    sync_directory,
    temporary_work,
)

from .catalog import Catalog, encode
from .contracts import Config, StorageIdentity, Transport, VaultError
from .remote import UUID, RemoteStore
from .storage import (
    TDLIB_CHANNEL_ID_BASE,
    StorageProfile,
    load_storage_profile,
    production_directories,
)

MARKER_KEY = "identity"
CATALOG_TYPES = {"ops", "snapshot", "storage"}


def _announcement(caption: str) -> tuple[str, dict] | None:
    prefix, _, body = caption.partition(" ")
    if not prefix.startswith("VG") or not prefix[2:].isdigit():
        return None
    try:
        cap = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(cap, dict):
        return None
    kind = cap.get("t")
    if not isinstance(kind, str) or kind not in CATALOG_TYPES:
        return None
    return prefix, cap


@dataclass(frozen=True)
class ChannelAccess:
    chat_id: int
    description: str
    private: bool = True
    owner: bool = True
    can_post: bool = True


class ProvisioningGateway(Protocol):
    account_id: int

    def create_channel(self, title: str, description: str) -> int: ...

    def open_channel(
        self, identity: StorageIdentity, *, writable: bool = False, message_id: int | None = None
    ) -> AbstractContextManager[tuple[ChannelAccess, Transport]]: ...


@dataclass(frozen=True)
class SetupStatus:
    mode: str
    state: str
    namespace: str
    account_id: int
    request_id: str
    identity: StorageIdentity | None = None
    revisions: int = 0
    error_code: str | None = None
    error_message: str | None = None

    @property
    def channel_marker(self) -> str:
        return f"VaultGram storage setup v1 {self.request_id}"


@dataclass(frozen=True)
class StorageCandidate:
    identity: StorageIdentity
    revisions: int


@dataclass(frozen=True)
class DiscoveryIssue:
    chat_id: int
    code: str
    message: str


@dataclass(frozen=True)
class StorageDiscovery:
    candidates: tuple[StorageCandidate, ...]
    issues: tuple[DiscoveryIssue, ...]


def _sync_path(path: Path) -> None:
    if path.is_dir():
        sync_directory(path)
        return
    fd = os.open(path, os.O_RDWR if WINDOWS else os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _decode_status(row) -> SetupStatus | None:
    if row is None:
        return None
    try:
        payload = json.loads(row[0])
        if payload["identity"] is not None:
            payload["identity"] = StorageIdentity(**payload["identity"])
        state = SetupStatus(**payload)
        if (
            state.mode not in {"create", "recover"}
            or state.state
            not in {
                "channel_uncertain",
                "channel_bound",
                "restoring",
                "local_ready",
                "ready",
            }
            or state.identity is None
            and state.state != "channel_uncertain"
        ):
            raise ValueError
        if (
            type(state.account_id) is not int
            or state.account_id <= 0
            or not UUID.fullmatch(state.request_id)
            or (
                state.identity is not None
                and (
                    state.identity.environment != "production"
                    or state.identity.namespace != state.namespace
                )
            )
            or (state.mode == "recover" and state.state in {"channel_uncertain", "channel_bound"})
        ):
            raise ValueError
        return state
    except (KeyError, TypeError, ValueError, RecursionError):
        raise VaultError("integrity", "Estado local da configuração inválido.") from None


def read_setup_status(data_root: Path) -> SetupStatus | None:
    """Lê as fases persistidas sem abrir sessão ou tomar o lock do provisionamento."""
    path = data_root / "production" / "setup.db"
    if is_link(path):
        raise VaultError("config", "O estado de configuração aponta para um caminho inválido.")
    if not path.is_file():
        return None
    with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)) as db:
        table = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='meta' AND type='table'"
        ).fetchone()
        return _decode_status(
            db.execute("SELECT value FROM meta WHERE key='production_setup'").fetchone()
            if table
            else None
        )


class ProductionSetup:
    def __init__(self, config_root: Path, data_root: Path, gateway: ProvisioningGateway):
        config, data = production_directories(config_root, data_root)
        if type(gateway.account_id) is not int or gateway.account_id <= 0:
            raise VaultError("auth_required", "Não foi possível confirmar a conta autenticada.")
        for directory in (config, data):
            private_dir(directory)
        self._config_root, self._data_root = config_root, data_root
        self._profile_path = config / "storage.json"
        self._target = data / "vault.db"
        self._stage = data / "setup-catalog.db"
        for name in ("setup.db", "setup-catalog.db"):
            if any(is_link(data / (name + suffix)) for suffix in ("", "-wal", "-shm", ".lock")):
                raise VaultError(
                    "config", "O estado de configuração aponta para um caminho inválido."
                )
        self._ledger = Catalog(data / "setup.db")
        self._gateway = gateway
        self._lock = RLock()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._ledger.close()

    def status(self) -> SetupStatus | None:
        with self._ledger.transaction() as db:
            row = db.execute("SELECT value FROM meta WHERE key='production_setup'").fetchone()
        return _decode_status(row)

    def _save(self, state: SetupStatus) -> SetupStatus:
        with self._ledger.transaction() as db:
            db.execute("REPLACE INTO meta VALUES('production_setup',?)", (encode(asdict(state)),))
        return state

    def _transition(self, state: SetupStatus, step: str, **values) -> SetupStatus:
        return self._save(replace(state, state=step, error_code=None, error_message=None, **values))

    def _issue(self, error: VaultError) -> SetupStatus:
        persisted = self.status()
        if persisted is None:
            raise error
        return self._save(replace(persisted, error_code=error.code, error_message=str(error)))

    def _profile(self, identity: StorageIdentity) -> StorageProfile:
        if identity.environment != "production":
            raise VaultError(
                "config", "A configuração inicial aceita somente armazenamento de produção."
            )
        profile = StorageProfile(identity, self._config_root, self._data_root)
        profile.validate()
        return profile

    def _check_destination(self, identity: StorageIdentity | None, *, installing: bool = False):
        if (self._target.exists() or is_link(self._target)) and (
            not installing
            or is_link(self._target)
            or not self._stage.is_file()
            or not self._target.samefile(self._stage)
        ):
            raise VaultError(
                "catalog_exists", "Já existe um catálogo de produção. Ele foi preservado."
            )
        if (self._profile_path.exists() or is_link(self._profile_path)) and (
            identity is None
            or load_storage_profile(self._config_root, self._data_root, "production").identity
            != identity
        ):
            raise VaultError("config", "Já existe um perfil de produção diferente.")

    def _new(self, identity: StorageIdentity | None) -> None:
        if self.status() is not None or self._stage.exists():
            raise VaultError(
                "setup_exists", "Já existe configuração registrada. Consulte ou retome seu estado."
            )
        self._check_destination(identity)

    @contextmanager
    def _channel(
        self, identity: StorageIdentity, *, writable: bool = False, message_id: int | None = None
    ):
        self._profile(identity)
        with self._gateway.open_channel(identity, writable=writable, message_id=message_id) as (
            access,
            transport,
        ):
            if access.chat_id != identity.chat_id or not (
                access.private is True and access.owner is True and access.can_post is True
            ):
                raise VaultError(
                    "forbidden",
                    "Use um canal privado do qual a conta seja proprietária e possa publicar.",
                )
            if (
                transport.chat_id != identity.chat_id
                or transport.environment != "production"
                or getattr(transport, "storage_identity", None) != identity
            ):
                raise VaultError("remote_identity", "O transporte retornou outro armazenamento.")
            yield access, transport

    @staticmethod
    def _config(identity: StorageIdentity) -> Config:
        return Config(
            identity.chat_id,
            identity.namespace,
            identity.environment,
            protocol_version=identity.protocol_version,
        )

    @staticmethod
    def _metadata(remote: RemoteStore, identity: StorageIdentity) -> tuple[bool, bool]:
        marker = history = False
        payload = {"v": identity.protocol_version, "identity": asdict(identity)}
        for doc in remote.call(lambda: list(remote.transport.documents())):
            announcement = _announcement(doc.caption)
            if not announcement or announcement[1].get("ns") != identity.namespace:
                continue
            prefix, cap = announcement
            if (
                prefix != f"VG{identity.protocol_version}"
                or type(cap.get("v")) is not int
                or cap["v"] != identity.protocol_version
            ):
                raise VaultError(
                    "unsupported_protocol", "O namespace usa uma versão incompatível do protocolo."
                )
            remote.check(doc, doc.caption, doc.size)
            if cap["t"] != "storage":
                if cap["t"] == "ops" and cap.get("u") == "0-":
                    raise VaultError(
                        "integrity", "O journal remoto tem uma revisão inicial inválida."
                    )
                history = True
                continue
            if cap.get("u") != MARKER_KEY or encode(remote.read(doc, cap)) != encode(payload):
                raise VaultError(
                    "remote_identity", "A identidade publicada do armazenamento diverge."
                )
            marker = True
        return marker, history

    def _restore(self, identity: StorageIdentity, path: Path) -> int:
        with self._channel(identity) as (_, transport), Catalog(path, identity=identity) as catalog:
            remote = RemoteStore(catalog, transport, self._config(identity))
            marker, history = self._metadata(remote, identity)
            if not marker:
                if not history:
                    raise VaultError(
                        "storage_missing", "Nenhum metadado VaultGram compatível neste namespace."
                    )
                # O journal v1 sozinho não informa se nasceu em teste ou em produção.
                if (
                    not self._profile_path.is_file()
                    or load_storage_profile(
                        self._config_root, self._data_root, "production"
                    ).identity
                    != identity
                ):
                    raise VaultError(
                        "storage_unverified",
                        "O histórico sem marcador exige um perfil de produção existente com a mesma identidade.",
                    )
            # O head é retornado também se a recuperação já havia sido gravada antes de uma interrupção.
            remote.recover()
            with catalog.transaction() as db:
                return db.execute("SELECT coalesce(max(seq),0) FROM journal").fetchone()[0]

    def verify(self, report) -> None:
        """Confere a instalação existente sem reconstruir ou regravar o catálogo."""
        state = self.status()
        if state is None or state.state != "ready" or state.account_id != self._gateway.account_id:
            raise VaultError(
                "config", "A instalação ainda precisa ser concluída pela conta original."
            )
        profile = load_storage_profile(self._config_root, self._data_root, "production")
        if profile.identity != state.identity:
            raise VaultError(
                "remote_identity", "O perfil local diverge do armazenamento selecionado."
            )

        try:
            for directory in (
                profile.config_dir,
                profile.data_dir,
                profile.data_dir / "tdlib_db",
                profile.data_dir / "tdlib_files",
            ):
                with TemporaryDirectory(prefix=".verificacao-", dir=directory):
                    pass
        except OSError:
            raise VaultError(
                "setup_io",
                "O VaultGram precisa de acesso às pastas locais. Confira o espaço livre e as "
                "permissões da sua pasta pessoal no gerenciador de arquivos.",
            ) from None
        report("directories")

        path = profile.catalog_path
        try:
            with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)) as db:
                Catalog.check_storage_identity(db, profile.identity)
                if (
                    db.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                    or db.execute("PRAGMA foreign_key_check").fetchone() is not None
                ):
                    raise sqlite3.DatabaseError
        except sqlite3.Error:
            raise VaultError(
                "integrity",
                "O catálogo local está inacessível ou inconsistente. "
                "Os arquivos locais foram preservados.",
            ) from None
        report("catalog")

        identity = profile.identity
        with self._channel(identity) as (_, transport):
            report("channel")
            marker, history = self._metadata(
                RemoteStore(self._ledger, transport, self._config(identity)), identity
            )
            # O provisionador permite recuperar histórico legado vinculado ao perfil local.
            if not marker and not (state.mode == "recover" and history):
                raise VaultError(
                    "storage_missing", "A identidade não pôde ser confirmada no canal."
                )
        report("identity")

    def discover(
        self, chat_ids: Iterable[int], *, message_id: int | None = None
    ) -> StorageDiscovery:
        selected = tuple(dict.fromkeys(chat_ids))
        if message_id is not None and len(selected) != 1:
            raise VaultError("config", "Um link de mensagem deve apontar para um único canal.")
        candidates, issues = [], []
        with self._lock, temporary_work(prefix="vaultgram-discovery-") as work:
            for chat_id in selected:
                try:
                    probe = StorageIdentity("production", chat_id, "setup-probe")
                    with self._channel(probe, message_id=message_id) as (_, transport):
                        namespaces = set()
                        for doc in transport.documents():
                            announcement = _announcement(doc.caption)
                            if not announcement:
                                continue
                            if doc.ref.chat_id != chat_id:
                                raise VaultError(
                                    "remote_identity", "Documento retornado por outro canal."
                                )
                            namespace = announcement[1].get("ns")
                            if isinstance(namespace, str):
                                namespaces.add(namespace)
                            else:
                                issues.append(
                                    DiscoveryIssue(
                                        chat_id, "integrity", "Namespace remoto inválido."
                                    )
                                )
                    if not namespaces:
                        raise VaultError(
                            "storage_missing", "O canal não contém metadados VaultGram compatíveis."
                        )
                    for namespace in sorted(namespaces):
                        try:
                            identity = replace(probe, namespace=namespace)
                            path = Path(work) / f"{chat_id}-{namespace}.db"
                            candidates.append(
                                StorageCandidate(identity, self._restore(identity, path))
                            )
                        except VaultError as error:
                            issues.append(DiscoveryIssue(chat_id, error.code, str(error)))
                except VaultError as error:
                    issues.append(DiscoveryIssue(chat_id, error.code, str(error)))
                except (KeyError, TypeError, ValueError, RecursionError):
                    issues.append(
                        DiscoveryIssue(chat_id, "integrity", "Metadados de descoberta inválidos.")
                    )
        candidates.sort(key=lambda item: (item.identity.chat_id, item.identity.namespace))
        return StorageDiscovery(tuple(candidates), tuple(issues))

    def create(self, namespace: str, title: str, *, confirm: bool = False) -> SetupStatus:
        if confirm is not True:
            raise VaultError("confirmation_required", "Confirme a criação do canal privado.")
        StorageIdentity("production", TDLIB_CHANNEL_ID_BASE - 1, namespace)
        if not isinstance(title, str) or not title.strip() or len(title) > 128:
            raise VaultError("config", "Informe um título válido para o canal.")
        with self._lock:
            self._new(None)
            state = self._save(
                SetupStatus(
                    "create", "channel_uncertain", namespace, self._gateway.account_id, uuid4().hex
                )
            )
            try:
                chat_id = self._gateway.create_channel(title.strip(), state.channel_marker)
                identity = StorageIdentity("production", chat_id, namespace)
                state = self._transition(state, "channel_bound", identity=identity)
                return self._advance(state)
            except VaultError as error:
                return self._issue(error)
            except OSError:
                return self._issue(
                    VaultError("setup_io", "Falha de comunicação ou gravação na configuração.")
                )

    def recover(self, identity: StorageIdentity) -> SetupStatus:
        self._profile(identity)
        with self._lock:
            self._new(identity)
            self._save(
                SetupStatus(
                    "recover",
                    "restoring",
                    identity.namespace,
                    self._gateway.account_id,
                    uuid4().hex,
                    identity=identity,
                )
            )
            return self.resume()

    def resume(
        self, *, channel_id: int | None = None, message_id: int | None = None
    ) -> SetupStatus:
        with self._lock:
            state = self.status()
            if state is None:
                raise VaultError("not_found", "Nenhuma configuração iniciada.")
            if self._gateway.account_id != state.account_id:
                raise VaultError(
                    "auth_required", "A configuração pertence a outra conta do Telegram."
                )
            if state.state == "ready":
                return state
            try:
                if state.state == "channel_uncertain":
                    if channel_id is None:
                        raise VaultError(
                            "create_unconfirmed",
                            "A criação ficou sem confirmação. Selecione o canal que contém a marca desta configuração.",
                        )
                    identity = StorageIdentity("production", channel_id, state.namespace)
                    with self._channel(identity, message_id=message_id) as (access, _):
                        if access.description != state.channel_marker:
                            raise VaultError(
                                "remote_identity", "O canal não contém a marca desta criação."
                            )
                    state = self._transition(state, "channel_bound", identity=identity)
                elif channel_id is not None and channel_id != state.identity.chat_id:
                    raise VaultError(
                        "remote_identity", "A configuração já está vinculada a outro canal."
                    )
                return self._advance(state)
            except VaultError as error:
                return self._issue(error)
            except OSError:
                return self._issue(
                    VaultError("setup_io", "Falha de comunicação ou gravação na configuração.")
                )

    def _advance(self, state: SetupStatus) -> SetupStatus:
        identity = state.identity
        self._profile(identity)
        self._check_destination(identity, installing=state.state == "local_ready")
        if state.state == "channel_bound":
            with (
                self._channel(identity, writable=True) as (access, transport),
                Catalog(self._stage, identity=identity) as catalog,
            ):
                if access.description != state.channel_marker:
                    raise VaultError("remote_identity", "O canal não contém a marca desta criação.")
                remote = RemoteStore(catalog, transport, self._config(identity))
                marker, history = self._metadata(remote, identity)
                if history:
                    raise VaultError(
                        "storage_exists", "O canal já tem catálogo. A criação não o substituirá."
                    )
                if not marker:
                    remote.publish(
                        "storage",
                        MARKER_KEY,
                        {"v": identity.protocol_version, "identity": asdict(identity)},
                    )
                    if not self._metadata(remote, identity)[0]:
                        raise VaultError(
                            "send_unconfirmed", "O marcador remoto ainda não foi confirmado."
                        )
            state = self._transition(state, "local_ready")
        elif state.state == "restoring":
            revisions = self._restore(identity, self._stage)
            state = self._transition(state, "local_ready", revisions=revisions)
        return self._install(state)

    def _install(self, state: SetupStatus) -> SetupStatus:
        self._check_destination(state.identity, installing=True)
        if not self._target.exists():
            if (
                not self._stage.is_file()
                or self._stage.with_name(self._stage.name + "-wal").exists()
            ):
                raise VaultError(
                    "integrity", "O catálogo preparado não está fechado com segurança."
                )
            _sync_path(self._stage)
            os.link(self._stage, self._target)
        _sync_path(self._target.parent)
        if not self._profile_path.exists():
            publish_bytes(self._profile_path, encode(asdict(state.identity)).encode())
        else:
            _sync_path(self._profile_path.parent)
        self._check_destination(state.identity, installing=True)
        ready = self._transition(state, "ready")
        with suppress(OSError):
            self._stage.unlink(missing_ok=True)
        return ready
