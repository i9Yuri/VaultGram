"""Fachada para o adaptador de interface. Transferências não dependem de Qt."""

import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from threading import RLock
from typing import Literal

from .catalog import Catalog, encode
from .contracts import (
    MAX_VOLUME,
    Change,
    Config,
    MessageRef,
    QueueProgress,
    TransferStatus,
    Transport,
    VaultError,
)
from .remote import RemoteStore
from .transfers import Transfers


class VaultService:
    def __init__(self, database: Path, transport: Transport, config: Config):
        if (
            type(config.chat_id) is not int
            or not config.chat_id
            or transport.chat_id != config.chat_id
            or config.environment not in {"simulation", "test"}
            or transport.environment != config.environment
            or not re.fullmatch(r"[a-z0-9_-]{1,40}", config.namespace)
            or type(config.volume_size) is not int
            or not 1 <= config.volume_size <= MAX_VOLUME
            or type(config.concurrency) is not int
            or not 1 <= config.concurrency <= 4
            or type(config.attempts) is not int
            or not 1 <= config.attempts <= 20
            or config.queue_mode not in {"smart", "fifo"}
        ):
            raise VaultError("config", "Configuração de armazenamento inválida.")
        self.config = config
        self._catalog = Catalog(database)
        self._service_lock = RLock()
        self._checked = False
        try:
            identity = encode([config.environment, config.chat_id, config.namespace])
            with self._catalog.transaction() as db:
                db.execute("INSERT OR IGNORE INTO meta VALUES('identity',?)", (identity,))
                if (
                    db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()[0]
                    != identity
                ):
                    raise VaultError("config", "O catálogo pertence a outro armazenamento.")
            self._remote = RemoteStore(self._catalog, transport, config)
            self._transfers = Transfers(self._catalog, self._remote)
        except BaseException:
            self._catalog.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        with self._service_lock:
            self._catalog.close()

    def mkdir(self, name: str, parent_id: str | None = None) -> str:
        return self._catalog.mkdir(name, parent_id)

    def get(self, node_id: str):
        return self._catalog.get(node_id)

    def file_facts(self, node_id: str) -> tuple[int | None, bool]:
        """Quantidade registrada no manifesto e evidência de download íntegro neste banco."""
        with self._catalog.transaction() as db:
            row = self._catalog.require(db, node_id)
            if not row["manifest"]:
                return None, False
            verified = db.execute(
                "SELECT 1 FROM transfer WHERE node_id=? AND direction='down' AND state='done' LIMIT 1",
                (node_id,),
            ).fetchone()
            return len(json.loads(row["manifest"])["volumes"]), verified is not None

    def list(self, parent_id: str | None = None):
        return self._catalog.list(parent_id)

    def change(self, changes: list[Change]) -> None:
        self._catalog.change(changes)

    def search(self, text: str, limit: int = 100):
        return self._catalog.search(text, limit)

    def favorites(self):
        return self._catalog.favorites()

    def recents(self, limit: int = 50):
        return self._catalog.recents(limit)

    def trash(self):
        return self._catalog.trash()

    def purge(self, node_id: str, *, confirm: bool = False) -> None:
        self._catalog.purge(node_id, confirm=confirm)

    def enqueue_upload(
        self, path: Path, parent_id: str | None = None, *, name: str | None = None
    ) -> int:
        try:
            return self._transfers.enqueue_upload(path, parent_id, name)
        except OSError:
            raise VaultError("local_io", "Não foi possível abrir a origem.") from None

    def enqueue_directory(self, path: Path, parent_id: str | None = None) -> tuple[str, list[int]]:
        try:
            return self._transfers.enqueue_directory(path, parent_id)
        except OSError:
            raise VaultError("local_io", "Não foi possível enumerar o diretório.") from None

    def enqueue_download(self, node_id: str, dest: Path) -> int:
        return self._transfers.enqueue_download(node_id, dest)

    def enqueue_tree_download(self, node_ids: list[str], dest_dir: Path) -> list[int]:
        """Baixa arquivos e pastas (recursivamente) para `dest_dir`, preservando a hierarquia."""
        return self._transfers.enqueue_tree_download(node_ids, dest_dir)

    def transfer(self, tid: int) -> TransferStatus:
        return self._transfers.status(tid)

    def progress(self) -> QueueProgress:
        return self._transfers.progress()

    def events(self) -> list[TransferStatus]:
        return self._transfers.events()

    def pause(self, tid: int) -> None:
        self._transfers.command(tid, "paused")

    def resume(self, tid: int) -> None:
        self._transfers.command(tid, "queued")

    def cancel(self, tid: int) -> None:
        self._transfers.command(tid, "cancelled")

    def prioritize(self, tid: int) -> None:
        self._transfers.prioritize(tid)

    def set_queue_mode(self, mode: Literal["smart", "fifo"]) -> None:
        self._transfers.set_queue_mode(mode)

    def queue_mode(self) -> str:
        return self._transfers.queue_mode()

    def run_ready(self, stop_requested: Callable[[], bool] | None = None) -> list[TransferStatus]:
        with self._service_lock:
            with self._catalog.transaction() as db:
                if self._remote.blocked_until(db) > time.time():
                    return []
            self._ensure_reconciled()
            result = self._transfers.run_ready(stop_requested)
            with self._catalog.transaction() as db:
                blocked = self._remote.blocked_until(db) > time.time()
            if not blocked:
                self._remote.sync()
            return result

    def _ensure_reconciled(self) -> None:
        if not self._checked:
            self.recover()

    def requires_initial_recovery(self) -> bool:
        """Detecta dados remotos em um banco novo sem aplicar revisões."""
        with self._service_lock:
            with self._catalog.transaction() as db:
                if db.execute("SELECT 1 FROM journal LIMIT 1").fetchone():
                    return False
            exists = self._remote.has_catalog()
            if not exists:
                self._checked = True
            return exists

    def sync(self) -> int:
        with self._service_lock:
            self._ensure_reconciled()
            return self._remote.sync()

    def snapshot(self) -> MessageRef:
        with self._service_lock:
            self._ensure_reconciled()
            return self._remote.snapshot()

    def recover(self) -> int:
        with self._service_lock:
            restored = self._remote.recover()
            self._checked = True
            return restored
