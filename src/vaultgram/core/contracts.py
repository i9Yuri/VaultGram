"""Tipos públicos do núcleo, independentes do transporte e da interface."""

import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from vaultgram.poc.events import parse_caption

STORAGE_PROTOCOL_VERSION = 1
MAX_VOLUME = 2_000_000_000
Progress = Callable[[int, int], None]


class VaultError(Exception):
    def __init__(self, code: str, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class TransferControl:
    report: Progress
    check: Callable[[], None]
    before_publish: Callable[[], None] = lambda: None
    publication_failed: Callable[[], None] = lambda: None
    priority: int = 16

    def __call__(self, done: int, total: int) -> None:
        self.report(done, total)


@dataclass(frozen=True)
class MessageRef:
    chat_id: int
    message_id: int
    unique_id: str


@dataclass(frozen=True)
class RemoteDocument:
    ref: MessageRef
    caption: str
    size: int


@dataclass(frozen=True)
class TelegramSource:
    chat_id: int
    title: str


@dataclass(frozen=True)
class TelegramDocument:
    ref: MessageRef
    name: str
    size: int | None
    date: int | None
    mime: str | None
    caption: str = ""

    @property
    def kind(self) -> str:
        return telegram_document_kind(self.caption)


def telegram_document_kind(caption: str) -> str:
    if not re.match(r"^VG[0-9]+ ", caption):
        return "document"
    try:
        cap = parse_caption(caption)
    except RecursionError:
        cap = None
    return "manifest" if cap and cap.get("t") == "manifest" else "protocol"


@dataclass(frozen=True)
class TelegramPage:
    documents: tuple[TelegramDocument, ...]
    next_cursor: int | None = None


StorageEnvironment = Literal["simulation", "test", "production"]


@dataclass(frozen=True)
class StorageIdentity:
    environment: StorageEnvironment
    chat_id: int
    namespace: str
    protocol_version: int = STORAGE_PROTOCOL_VERSION

    def __post_init__(self):
        if (
            not isinstance(self.environment, str)
            or self.environment not in {"simulation", "test", "production"}
            or type(self.chat_id) is not int
            or not self.chat_id
            or abs(self.chat_id) >= 2**53
            or (self.environment != "simulation" and self.chat_id >= 0)
            or not isinstance(self.namespace, str)
            or not re.fullmatch(r"[a-z0-9_-]{1,40}", self.namespace)
        ):
            raise VaultError("config", "Identidade de armazenamento inválida.")
        if (
            type(self.protocol_version) is not int
            or self.protocol_version != STORAGE_PROTOCOL_VERSION
        ):
            raise VaultError("config", "Versão do protocolo de armazenamento não suportada.")


@dataclass(frozen=True)
class Config:
    chat_id: int
    namespace: str
    environment: StorageEnvironment = "simulation"
    volume_size: int = MAX_VOLUME
    concurrency: int = 1
    attempts: int = 5
    queue_mode: Literal["smart", "fifo"] = "smart"
    protocol_version: int = STORAGE_PROTOCOL_VERSION

    @property
    def identity(self) -> StorageIdentity:
        return StorageIdentity(
            self.environment, self.chat_id, self.namespace, self.protocol_version
        )


@dataclass(frozen=True)
class Node:
    id: str
    parent_id: str | None
    kind: str
    name: str
    size: int | None
    sha256: str | None
    mime: str | None
    state: str
    favorite: bool
    trashed_at: int | None
    created_at: int
    modified_at: int
    opened_at: int | None
    # Instantes do arquivo de origem (ns UTC). None = desconhecido ou indisponível.
    source_created_at: int | None = None
    source_modified_at: int | None = None
    telegram_message_at: int | None = None
    integrity: Literal["unknown", "recorded", "known"] | None = None


@dataclass(frozen=True)
class Change:
    node_id: str
    action: Literal["rename", "move", "trash", "restore", "favorite", "open"]
    value: str | bool | None = None


@dataclass(frozen=True)
class TransferStatus:
    id: int
    node_id: str
    direction: str
    state: str
    bytes_done: int
    total: int
    current_speed: float
    average_speed: float
    eta: float | None
    error: str | None
    next_retry_at: float
    name: str = ""
    volumes_done: int = 0
    total_volumes: int = 0
    stage: str = ""
    stage_detail: str = ""
    stage_determinate: bool = True
    pause_reason: str | None = None
    priority: int = 0
    auto_resumed: bool = False
    download_path: str | None = None


@dataclass(frozen=True)
class QueueProgress:
    transfers: tuple[TransferStatus, ...]
    bytes_done: int
    total: int
    current_speed: float
    average_speed: float
    eta: float | None
    blocked_until: float
    pending_changes: int = 0


class Transport(Protocol):
    chat_id: int
    environment: str

    def send(self, path: Path, caption: str, progress: Progress) -> RemoteDocument: ...
    def download(self, ref: MessageRef, caption: str, dest: Path, progress: Progress) -> None: ...
    def documents(self) -> Iterator[RemoteDocument]: ...
    def find(self, caption: str) -> RemoteDocument | None: ...


@runtime_checkable
class TelegramImportTransport(Transport, Protocol):
    def resolve_import_source(self, address: str) -> TelegramSource: ...

    def import_documents(self, chat_id: int, query: str, cursor: int) -> TelegramPage: ...

    def read_import_manifest(self, expected: TelegramDocument, dest: Path) -> None: ...

    def copy_document(
        self,
        ref: MessageRef,
        source_caption: str,
        size: int,
        caption: str,
        control: TransferControl,
    ) -> RemoteDocument: ...


@runtime_checkable
class PurgeTransport(Transport, Protocol):
    """Capacidade opcional de consulta e remoção de um documento exato."""

    def get_document(self, chat_id: int, message_id: int) -> RemoteDocument | None:
        """Consulta exata. Sem cache, None confirma ausência. Falhas devem lançar erro."""
        ...

    def delete_document(self, expected: RemoteDocument) -> None:
        """Remove somente se canal, ID e identidade ainda coincidirem com expected."""
        ...


@runtime_checkable
class AuthorizedPurgeTransport(PurgeTransport, Protocol):
    @property
    def purge_enabled(self) -> bool: ...

    def reconcile_document(
        self, chat_id: int, message_id: int, *, acknowledged: bool = False
    ) -> RemoteDocument | None:
        """Ausência só é confirmada com recibo, inclusive antes da primeira tentativa local."""
        ...

    def _authorize_purge_volume(
        self, expected: RemoteDocument, on_acknowledged: Callable[[], None]
    ) -> AbstractContextManager[None]: ...
