"""Tipos públicos do núcleo, independentes do transporte e da interface."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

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
class Config:
    chat_id: int
    namespace: str
    environment: Literal["simulation", "test"] = "simulation"
    volume_size: int = MAX_VOLUME
    concurrency: int = 1
    attempts: int = 5
    queue_mode: Literal["smart", "fifo"] = "smart"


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
