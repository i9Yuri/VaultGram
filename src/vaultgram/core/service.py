"""Fachada para o adaptador de interface. Transferências não dependem de Qt."""

import json
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Literal

from .catalog import Catalog
from .contracts import (
    MAX_VOLUME,
    Change,
    Config,
    MessageRef,
    OutboxEntry,
    QueueProgress,
    SyncStateSummary,
    TelegramDocument,
    TelegramPage,
    TelegramSource,
    TransferStatus,
    Transport,
    VaultError,
)
from .orphans import OrphanPlan, plan_orphans
from .purge import PurgePlan, plan_purge
from .purge_execution import PurgeExecution, PurgeStatus
from .remote import RemoteStore
from .retention import TrashRetention, plan_retention, trash_retention
from .telegram_import import import_transport, source_chat
from .transfers import Transfers


class VaultService:
    def __init__(
        self,
        database: Path,
        transport: Transport,
        config: Config,
        *,
        clock_ns: Callable[[], int] = time.time_ns,
    ):
        identity = config.identity
        bound = getattr(transport, "storage_identity", None)
        if (
            transport.chat_id != identity.chat_id
            or transport.environment != identity.environment
            or (bound is not None and bound != identity)
            or (identity.environment == "production" and bound != identity)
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
        self._catalog = Catalog(database, identity=identity)
        self._service_lock = Lock()
        self._checked = False
        try:
            self._remote = RemoteStore(self._catalog, transport, config, clock_ns=clock_ns)
            self._purge = PurgeExecution(self._catalog, self._remote, clock_ns)
            self._clock_ns = clock_ns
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
                "SELECT 1 FROM transfer WHERE node_id=? AND direction='down' AND state='done' "
                "AND verified_sha256 IS NOT 0 LIMIT 1",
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

    def trash_retention(self) -> tuple[TrashRetention, ...]:
        with self._catalog.transaction() as db:
            return trash_retention(db, self._clock_ns())

    def prepare_retention(self) -> PurgeStatus | None:
        """Reserva um lote vencido ou recupera a reserva automática já existente."""
        if self._remote.is_sync_v2_active() or not self.purge_available:
            return None
        with self._purge_operation():
            if (pending := self._purge.pending()) is not None:
                return pending if pending.automatic else None
            now_ns = self._clock_ns()
            with self._catalog.transaction() as db:
                preview = plan_retention(db, self.config, now_ns)
            if preview is None:
                return None
            return self._purge.reserve(preview, confirm=True, retention_checked_at_ns=now_ns)

    def plan_orphans(self) -> OrphanPlan:
        with self._catalog.transaction() as db:
            return plan_orphans(db, self.config)

    @property
    def orphan_cleanup_available(self) -> bool:
        try:
            self._purge.orphan_transport()
        except VaultError:
            return False
        return True

    def start_orphan_cleanup(self, preview: OrphanPlan, *, confirm: bool = False) -> PurgeStatus:
        with self._purge_operation():
            return self._purge.reserve_orphans(preview, confirm=confirm)

    def plan_purge(self, node_ids: Sequence[str] | None = None) -> PurgePlan:
        with self._catalog.transaction() as db:
            return plan_purge(db, self.config, node_ids)

    @contextmanager
    def _purge_operation(self):
        if not self._service_lock.acquire(blocking=False):
            raise VaultError("busy", "A fila ou outra operação remota está em execução.")
        try:
            yield
        finally:
            self._service_lock.release()

    def start_purge(self, preview: PurgePlan, *, confirm: bool = False) -> PurgeStatus:
        """Reserva um plano confirmado para execução posterior."""
        with self._purge_operation():
            return self._purge.reserve(preview, confirm=confirm)

    def run_purge(self, job_id: int) -> PurgeStatus:
        """Executa ou retoma o lote reservado no transporte autorizado."""
        with self._purge_operation():
            return self._purge.run(job_id)

    @property
    def purge_available(self) -> bool:
        """Indica se a sessão atual pode reservar e executar uma exclusão."""
        try:
            self._purge._transport()
        except VaultError:
            return False
        return True

    def purge_status(self, job_id: int) -> PurgeStatus:
        return self._purge.status(job_id)

    def purge_operations(self) -> tuple[PurgeStatus, ...]:
        return self._purge.operations()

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

    def resolve_import_source(self, address: str) -> TelegramSource:
        with self._normal_remote_operation():
            return self._remote.call(import_transport(self._remote).resolve_import_source, address)

    def import_documents(self, chat_id: int, query: str = "", cursor: int = 0) -> TelegramPage:
        with self._normal_remote_operation():
            return self._remote.call(
                import_transport(self._remote).import_documents, source_chat(chat_id), query, cursor
            )

    def enqueue_telegram_import(
        self,
        chat_id: int,
        documents: Sequence[TelegramDocument],
        parent_id: str | None = None,
        *,
        confirm: bool = False,
    ) -> list[int]:
        if confirm is not True:
            raise VaultError("confirmation_required", "A importação exige confirmação explícita.")
        import_transport(self._remote)
        return self._transfers.enqueue_telegram_import(chat_id, documents, parent_id)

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

    @contextmanager
    def _normal_remote_operation(self, *, recovering: bool = False):
        require = (
            self._catalog.require_purge_idle
            if recovering
            else self._catalog.require_purge_tombstone
        )
        with self._catalog.transaction() as db:
            require(db)
        with self._service_lock:
            with self._catalog.transaction() as db:
                require(db)
            yield

    def run_ready(self, stop_requested: Callable[[], bool] | None = None) -> list[TransferStatus]:
        with self._normal_remote_operation():
            with self._catalog.transaction() as db:
                if self._remote.blocked_until(db) > time.time():
                    return []
            self._ensure_reconciled()
            result = self._transfers.run_ready(stop_requested)
            with self._catalog.transaction() as db:
                blocked = self._remote.blocked_until(db) > time.time()
            if not blocked:
                if self._remote.is_sync_v2_active():
                    if self._remote.publish_outbox() > 0:
                        self._remote.pull_v2()
                        self._transfers.reconcile_remote_removed()
                else:
                    self._remote.sync()
            return result

    def _recover(self, *, max_sequence: int | None = None) -> int:
        restored = self._remote.reconcile(max_sequence=max_sequence)
        if self._remote.is_sync_v2_active():
            self._transfers.reconcile_remote_removed()
        self._checked = True
        return restored

    def _ensure_reconciled(self) -> None:
        # Ponto A2: reconciliação repetível em cada chamada (não limitada a uma vez por sessão).
        with self._catalog.transaction() as db:
            # Durante uma exclusão, concilie recibos sem importar referências de outro escritor.
            limit = (
                db.execute("SELECT COALESCE(MAX(seq),0) FROM journal").fetchone()[0]
                if self._catalog.purge_pending(db)
                else None
            )
        self._recover(max_sequence=limit)

    def requires_initial_recovery(self) -> bool:
        """Detecta dados remotos em um banco novo sem aplicar revisões."""
        with self._normal_remote_operation():
            with self._catalog.transaction() as db:
                if db.execute("SELECT 1 FROM journal LIMIT 1").fetchone():
                    return False
            exists = self._remote.has_catalog()
            if not exists:
                self._checked = True
            return exists

    def sync(self) -> int:
        with self._normal_remote_operation():
            self._ensure_reconciled()
            if self._remote.is_sync_v2_active():
                count = self._remote.publish_outbox()
                if count > 0:
                    self._remote.pull_v2()
                    self._transfers.reconcile_remote_removed()
                return count
            return self._remote.sync()

    def migrate_to_sync_v2(self, *, label: str = "Desktop") -> SyncStateSummary:
        with self._normal_remote_operation(recovering=True):
            return self._remote.migrate_to_sync_v2(label=label)

    def pull_sync_v2(self) -> int:
        with self._normal_remote_operation(recovering=True):
            count = self._remote.pull_v2()
            self._transfers.reconcile_remote_removed()
            self._checked = True
            return count

    def publish_outbox(self) -> int:
        with self._normal_remote_operation():
            return self._remote.publish_outbox()

    def publish_checkpoint_v2(self) -> MessageRef:
        with self._normal_remote_operation():
            return self._remote.publish_checkpoint_v2()

    def enqueue_sync_event(
        self, ops: Sequence[dict[str, object]], *, at_ns: int | None = None
    ) -> OutboxEntry:
        with self._normal_remote_operation():
            return self._remote.enqueue_sync_event(ops, at_ns=at_ns)

    def sync_state(self) -> SyncStateSummary:
        return self._catalog.sync_state()

    def snapshot(self) -> MessageRef:
        with self._normal_remote_operation():
            self._ensure_reconciled()
            return self._remote.snapshot()

    def recover(self) -> int:
        with self._normal_remote_operation(recovering=True):
            return self._recover()
