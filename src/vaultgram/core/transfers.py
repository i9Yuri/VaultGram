"""Fila durável, checkpoints por volume e execução fora da interface gráfica."""

import hashlib
import json
import mimetypes
import os
import sqlite3
import stat
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Condition, Lock, RLock

from vaultgram.local import WINDOWS, is_link, temporary_work
from vaultgram.poc.events import build_caption, parse_caption
from vaultgram.poc.volumes import CHUNK, Volume, build_manifest

from . import download_dest as destination
from . import telegram_import
from .catalog import Catalog, encode, name_key
from .contracts import MessageRef, QueueProgress, TransferControl, TransferStatus, VaultError
from .fsmeta import open_source, restore_times, source_directory, source_metadata, source_times
from .remote import RemoteStore, copy_caption, ignore_progress, validate_manifest, volume_caption

ACTIVE = ("queued", "running", "paused", "retry")
STOPPING = {"paused": "pausing", "cancelled": "cancelling"}
MAX_DEFERRALS = 3
PREEMPT_FACTOR = 2
FAST_LANE_LIMIT = 64 * 1024 * 1024
PRIORITY_BACKGROUND = 8
PRIORITY_NORMAL = 16
PRIORITY_FAST = 24
PRIORITY_MANUAL = 28
TRANSFER_ROWS = (
    "SELECT t.*,n.id AS node_present,n.size,n.manifest,n.parent_id,n.name,n.mime,n.created_at,"
    "n.source_created_at,n.source_modified_at,n.sha256 AS node_sha256,n.integrity AS node_integrity "
    "FROM transfer t LEFT JOIN node n ON n.id=t.node_id"
)


def signature(st: os.stat_result, *, file_id=None, created_ns=None) -> str:
    if file_id is not None:
        return encode([*file_id, created_ns, st.st_size, st.st_mtime_ns])
    # `st_dev` não é estável entre reinícios (subvolumes btrfs, USB) e `st_ctime` muda com
    # chmod, links e xattrs. A impressão digital do conteúdo é persistida separadamente.
    return encode([st.st_ino, st.st_size, st.st_mtime_ns])


def same_source(st: os.stat_result, stored: str | None, *, file_id=None, created_ns=None) -> bool:
    """Compara com a assinatura salva. Aceita o formato antigo [dev, ino, size, mtime, ctime]."""
    try:
        saved = json.loads(stored)
    except (TypeError, ValueError):
        return False
    if file_id is not None:
        return saved == [*file_id, created_ns, st.st_size, st.st_mtime_ns]
    if isinstance(saved, list) and len(saved) == 5:
        saved = saved[1:4]
    return saved == [st.st_ino, st.st_size, st.st_mtime_ns]


def safe_component(name: str) -> str:
    """Nome de catálogo utilizável como um único componente de caminho local."""
    try:
        name_key(name)
    except VaultError:
        raise VaultError("invalid_name", "O catálogo contém um nome de arquivo inseguro.") from None
    destination.validate_component(name)
    return name


def _fast_limit(volume_size: int) -> int:
    return min(volume_size, FAST_LANE_LIMIT)


def source_info(path: Path):
    if is_link(path):
        raise VaultError("invalid_source", "Links simbólicos não são aceitos no upload.")
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise VaultError("invalid_source", "A origem precisa ser um arquivo regular.")
    return st


class Transfers:
    def __init__(self, catalog: Catalog, remote: RemoteStore):
        self.catalog = catalog
        self.remote = remote
        self.config = remote.config
        self._run_lock = Lock()
        self._progress_lock = RLock()
        self._queue_cond = Condition()
        self._live: dict[int, tuple[int, float, int, float, float]] = {}
        self._stages: dict[int, tuple[str, str, bool]] = {}
        self._auto_resumed: set[int] = set()
        self._fast_running: set[int] = set()
        self._queue_mode = self.config.queue_mode
        self._events: deque[TransferStatus] = deque(maxlen=1024)
        self._recover_workers()
        with catalog.transaction() as db:
            db.execute(
                "UPDATE node SET trashed_at=? WHERE state='uploading' AND trashed_at IS NULL "
                "AND id IN (SELECT node_id FROM transfer WHERE direction='up' AND state='cancelled')",
                (time.time_ns(),),
            )
            interrupted = [
                self._select(db, row[0])
                for row in db.execute(
                    "SELECT id FROM transfer WHERE direction='down' AND state IN ('cancelled','done')"
                )
            ]
        for row in interrupted:
            try:
                self._remove_download_stage(row)
            except (OSError, VaultError):
                # Falha de limpeza não altera o estado confirmado do download.
                pass

    def _recover_workers(self) -> None:
        # Executado sem workers, na abertura do catálogo ou sob o lock da fila.
        with self.catalog.transaction() as db:
            legacy = (
                db.execute(
                    "INSERT OR IGNORE INTO meta VALUES('publication_tracking_v1','1')"
                ).rowcount
                == 1
            )
            rows = db.execute(
                """SELECT t.*,n.id AS node_present,n.size FROM transfer t
                   LEFT JOIN node n ON n.id=t.node_id
                   WHERE t.state='running' OR
                         (t.state='failed' AND t.error='interrupt_unconfirmed')"""
            ).fetchall()
            for row in rows:
                node_id = row["node_id"]
                if row["node_present"] is None:
                    db.execute(
                        "UPDATE transfer SET state='paused',pause_reason='remote_removed',"
                        "command=NULL,error='remote_removed',retry_at=0 WHERE id=?",
                        (row["id"],),
                    )
                    continue
                if legacy and self.config.environment == "test" and row["direction"] == "up":
                    # Bancos antigos gravavam o volume antes de distinguir preparação de publicação.
                    limit = row["volume_size"]
                    count = (row["size"] + limit - 1) // limit
                    for volume in db.execute(
                        "SELECT idx,sha256 FROM volume WHERE node_id=? AND ref IS NULL", (node_id,)
                    ):
                        caption = build_caption(node_id, volume["idx"], count, volume["sha256"])
                        db.execute(
                            "INSERT OR IGNORE INTO meta VALUES(?,?)", ("flight:" + caption, node_id)
                        )
                    db.execute(
                        """INSERT OR IGNORE INTO meta
                           SELECT 'flight:' || substr(key,6), ? FROM meta
                           WHERE key LIKE 'send:VG1 %' AND value=''
                             AND json_extract(substr(key,10),'$.t')='manifest'
                             AND json_extract(substr(key,10),'$.u')=?""",
                        (node_id, node_id),
                    )
                pending = row["direction"] == "up" and self._has_publication(db, node_id)
                next_state = "retry" if pending else row["command"] or "queued"
                db.execute(
                    "UPDATE transfer SET state=?,pause_reason=?,command=?,error=NULL,retry_at=0 "
                    "WHERE id=?",
                    (
                        next_state,
                        "user" if next_state == "paused" else None,
                        row["command"] if pending else None,
                        row["id"],
                    ),
                )
                if not pending and row["direction"] == "up" and row["command"] == "cancelled":
                    db.execute(
                        "UPDATE node SET trashed_at=? WHERE id=? AND state='uploading'",
                        (time.time_ns(), node_id),
                    )

    @staticmethod
    def _has_publication(db, node_id: str) -> bool:
        return (
            db.execute(
                "SELECT 1 FROM meta WHERE value=? AND key LIKE 'flight:%' LIMIT 1", (node_id,)
            ).fetchone()
            is not None
        )

    def _wake_queue(self) -> None:
        with self._queue_cond:
            self._queue_cond.notify_all()

    def enqueue_upload(self, path: Path, parent_id: str | None, name: str | None) -> int:
        with self.catalog.names(), self.catalog.mutation() as db:
            tid = self._enqueue_upload(db, path, parent_id, name)
        self._wake_queue()
        return tid

    def enqueue_telegram_import(self, chat_id: int, documents, parent_id: str | None) -> list[int]:
        jobs = telegram_import.enqueue(self.catalog, chat_id, documents, parent_id)
        for tid in jobs:
            self._emit(tid)
        self._wake_queue()
        return jobs

    def _enqueue_upload(self, db, path: Path, parent_id: str | None, name: str | None) -> int:
        st = source_info(path)
        mime = mimetypes.guess_type(str(path))[0]
        if WINDOWS:
            with open_source(path) as src:
                st = os.fstat(src.fileno())
                file_id, created, _ = source_metadata(src.fileno())
                fingerprint = signature(st, file_id=file_id, created_ns=created)
                times = source_times(path, st, created_ns=created)
        else:
            fingerprint = signature(st)
            times = source_times(path, st)
        node_id = self.catalog.create(
            db,
            path.name if name is None else name,
            parent_id,
            size=st.st_size,
            mime=mime,
            source_created_at=times.created_ns,
            source_modified_at=times.modified_ns,
        )
        return db.execute(
            "INSERT INTO transfer(node_id,direction,state,path,source_signature,volume_size) "
            "VALUES(?,'up','queued',?,?,?)",
            (
                node_id,
                str(path.absolute() if WINDOWS else path.resolve()),
                fingerprint,
                self.config.volume_size,
            ),
        ).lastrowid

    def enqueue_directory(self, path: Path, parent_id: str | None) -> tuple[str, list[int]]:
        if is_link(path) or not path.is_dir():
            raise VaultError("invalid_source", "A origem precisa ser um diretório regular.")
        with self.catalog.names(), self.catalog.mutation() as db:
            root = self.catalog.create(db, path.name, parent_id)
            folders = [root]
            transfers = []
            pending = [(path, root)]
            while pending:
                directory, parent = pending.pop()
                with source_directory(directory):
                    for child in sorted(directory.iterdir()):
                        if is_link(child):
                            raise VaultError("invalid_source", "Links simbólicos não são aceitos.")
                        if child.is_dir():
                            folder = self.catalog.create(db, child.name, parent)
                            folders.append(folder)
                            pending.append((child, folder))
                        else:
                            transfers.append(self._enqueue_upload(db, child, parent, None))
            self.catalog.record(db, "mkdir_tree", folders)
        if transfers:
            self._wake_queue()
        return root, transfers

    def enqueue_download(self, node_id: str, dest: Path) -> int:
        dest = destination.absolute(dest)
        try:
            with (
                destination.directory(dest.parent) as parent,
                self.catalog.mutation() as db,
            ):
                destination.absent(parent, dest.name)
                node = self.catalog.require(db, node_id, visible=True)
                if node["kind"] != "file":
                    raise VaultError("invalid_source", "Selecione um arquivo para baixar.")
                destination.verify_path(dest.parent, parent)
                tid = self._insert_download(db, node, dest, None, parent)
        except sqlite3.IntegrityError:
            raise VaultError("destination_busy", "Destino já está na fila.") from None
        self._wake_queue()
        return tid

    @staticmethod
    def _insert_download(db, node, dest: Path, root: Path | None, parent: int) -> int:
        parent_id = encode(destination.identity(parent))
        if WINDOWS:
            destination.reject_queued_windows(db, parent_id, dest.name)
        return db.execute(
            "INSERT INTO transfer(node_id,direction,state,path,volume_size,dest_root,dest_identity) "
            "VALUES(?,'down','queued',?,?,?,?)",
            (
                node["id"],
                str(dest),
                json.loads(node["manifest"])["volume_size"],
                None if root is None else str(root),
                parent_id,
            ),
        ).lastrowid

    def enqueue_tree_download(self, node_ids: Sequence[str], dest_dir: Path) -> list[int]:
        root = destination.absolute(dest_dir)
        try:
            with (
                destination.directory(root, missing=True) as anchor,
                self.catalog.mutation() as db,
            ):
                if anchor is None:
                    raise VaultError(
                        "invalid_destination", "Escolha uma pasta de destino existente."
                    )
                folders, files = self._plan_tree(db, node_ids)
                planned = {*(path for path in folders), *(path for path, _ in files)}
                if len(planned) != len(folders) + len(files):
                    raise VaultError(
                        "destination_conflict", "Há itens com o mesmo caminho de destino."
                    )
                parents = {(): destination.identity(anchor)}
                for path in folders:
                    with destination.directory(path, root=anchor, missing=True) as fd:
                        parents[path] = None if fd is None else destination.identity(fd)
                for path, _ in files:
                    with destination.directory(path[:-1], root=anchor, missing=True) as fd:
                        if fd is not None:
                            destination.absent(fd, path[-1])
                for path in folders:
                    with destination.directory(path[:-1], root=anchor) as parent:
                        destination.verify_path(root.joinpath(*path[:-1]), parent)
                        if destination.identity(parent) != parents[path[:-1]]:
                            raise destination.changed()
                        if parents[path] is None:
                            try:
                                destination.mkdir(parent, path[-1])
                            except FileExistsError:
                                raise destination.changed() from None
                        with destination.directory(path[-1:], root=parent) as fd:
                            seen = destination.identity(fd)
                            if parents[path] is not None and seen != parents[path]:
                                raise destination.changed()
                            parents[path] = seen
                ids = []
                for path, node in files:
                    with destination.directory(path[:-1], root=anchor) as parent:
                        dest = root.joinpath(*path)
                        destination.verify_path(dest.parent, parent)
                        if destination.identity(parent) != parents[path[:-1]]:
                            raise destination.changed()
                        destination.absent(parent, dest.name)
                        ids.append(self._insert_download(db, node, dest, root, parent))
                destination.verify_path(root, anchor)
        except sqlite3.IntegrityError:
            raise VaultError("destination_busy", "Destino já está na fila.") from None
        if ids:
            self._wake_queue()
        return ids

    def _plan_tree(self, db, node_ids: Sequence[str]):
        """Devolve (pastas, arquivos) com caminhos relativos validados. Ignora a lixeira."""
        rows = {}
        for node_id in dict.fromkeys(node_ids):
            row = self.catalog.require(db, node_id)
            if (
                row["trashed_at"] is None
                and row["state"] == "ready"
                and db.execute("SELECT 1 FROM visible WHERE id=?", (node_id,)).fetchone()
                is not None
            ):
                rows[node_id] = row
        covered = set()
        for node_id, row in rows.items():
            if row["kind"] == "folder":
                covered.update(set(self.catalog.subtree(db, node_id)) - {node_id})
        folders: list[tuple[str, ...]] = []
        files: list[tuple[tuple[str, ...], object]] = []

        def walk(row, prefix):
            part = safe_component(row["name"])
            path = (*prefix, part)
            if row["kind"] == "file":
                files.append((path, row))
                return
            folders.append(path)
            for child in db.execute(
                "SELECT * FROM node WHERE parent_id=? AND trashed_at IS NULL AND state='ready' "
                "ORDER BY kind DESC,name_key,id",
                (row["id"],),
            ):
                walk(child, path)

        for node_id, row in rows.items():
            if node_id not in covered:
                walk(row, ())
        return folders, files

    @staticmethod
    def _select(db, tid: int):
        row = db.execute(TRANSFER_ROWS + " WHERE t.id=?", (tid,)).fetchone()
        if row is None:
            raise VaultError("not_found", "Transferência não encontrada.")
        return row

    def _status(self, row) -> TransferStatus:
        done, average, current = row["bytes_done"], 0.0, 0.0
        state = row["state"]
        removed = row["node_present"] is None or row["error"] == "remote_removed"
        size = row["size"] if row["size"] is not None else row["bytes_done"]
        name = row["name"] if row["name"] is not None else Path(row["path"]).name
        with self._progress_lock:
            active = self._live.get(row["id"])
            live_stage = self._stages.get(row["id"])
        seconds = row["active_seconds"]
        stage, stage_detail, determinate = state, "", False
        if row["pause_reason"] == "remote_removed" or removed:
            stage, stage_detail, determinate = (
                "remote_removed",
                "Item removido remotamente",
                False,
            )
        elif state == "queued":
            stage_detail = "Aguardando na fila"
        elif state == "done":
            stage_detail, determinate = "Concluído", True
        elif state == "retry" and row["error"] == "send_unconfirmed":
            stage, stage_detail = "confirming", "Aguardando confirmação do Telegram"
        if active and state == "running":
            done, sampled, _, rate, started = active
            done = max(done, row["bytes_done"])
            seconds += time.monotonic() - started
            current = rate if time.monotonic() - sampled <= 4 else 0.0
            if row["command"] in STOPPING:
                state = STOPPING[row["command"]]
                stage = state
                stage_detail = "Pausando…" if state == "pausing" else "Cancelando…"
                determinate = False
                current = 0.0
            elif live_stage is not None:
                stage, stage_detail, determinate = live_stage
                if not determinate:
                    current = 0.0
            else:
                stage_detail, determinate = "Em processamento", False
        if seconds:
            average = done / seconds
        eta = max(0, size - done) / current if current and determinate else None
        return TransferStatus(
            row["id"],
            row["node_id"],
            "import" if row["telegram_import"] is not None else row["direction"],
            state,
            done,
            size,
            current,
            average,
            eta,
            row["error"],
            row["retry_at"],
            name,
            row["checkpoint"],
            self._volume_count(row),
            stage,
            stage_detail,
            determinate,
            row["pause_reason"],
            row["priority"],
            row["id"] in self._auto_resumed,
            download_path=row["path"] if state == "done" and row["direction"] == "down" else None,
        )

    @staticmethod
    def _volume_count(row) -> int:
        if state := telegram_import.state_for(row):
            if "count" in state:
                return state["count"]
            if "volumes" in state:
                return len(state["volumes"])
            return int(state["kind"] == "document")
        if row["node_integrity"] in {"unknown", "recorded"}:
            return 1
        if row["size"] is None:
            return row["checkpoint"]
        return (row["size"] + row["volume_size"] - 1) // row["volume_size"]

    def status(self, tid: int) -> TransferStatus:
        with self.catalog.transaction() as db:
            return self._status(self._select(db, tid))

    def progress(self) -> QueueProgress:
        with self.catalog.transaction() as db:
            statuses = tuple(
                self._status(row) for row in db.execute(TRANSFER_ROWS + " ORDER BY t.id")
            )
            blocked = self.remote.blocked_until(db)
            pending_changes = db.execute(
                "SELECT COUNT(*) FROM journal WHERE remote_message_id IS NULL"
            ).fetchone()[0]
        relevant = [status for status in statuses if status.state in (*ACTIVE, *STOPPING.values())]
        done = sum(s.bytes_done for s in relevant)
        total = sum(s.total for s in relevant)
        speed = sum(s.current_speed for s in relevant)
        return QueueProgress(
            statuses,
            done,
            total,
            speed,
            sum(s.average_speed for s in relevant),
            max(0, total - done) / speed if speed else None,
            blocked,
            pending_changes,
        )

    def events(self) -> list[TransferStatus]:
        with self._progress_lock:
            events = list(self._events)
            self._events.clear()
            return events

    def _emit(self, tid: int) -> None:
        status = self.status(tid)
        with self._progress_lock:
            self._events.append(status)

    def _set_stage(self, tid: int, stage: str, detail: str, determinate: bool = False) -> None:
        with self._progress_lock:
            previous = self._stages.get(tid)
            current = (stage, detail, determinate)
            if previous == current:
                return
            self._stages[tid] = current
        self._emit(tid)

    def _sample(self, tid: int, value: int) -> None:
        now = time.monotonic()
        with self._progress_lock:
            _, timestamp, sampled, last_rate, started = self._live[tid]
            delta = now - timestamp
            if delta >= 0.25:
                self._live[tid] = value, now, value, max(0, value - sampled) / delta, started
            else:
                self._live[tid] = value, timestamp, sampled, last_rate, started
        if delta >= 0.25:
            self._emit(tid)

    def set_queue_mode(self, mode: str) -> None:
        if mode not in {"smart", "fifo"}:
            raise VaultError("config", "Modo de escalonamento inválido.")
        self._queue_mode = mode
        self._wake_queue()

    def queue_mode(self) -> str:
        return self._queue_mode

    def prioritize(self, tid: int) -> None:
        with self.catalog.mutation() as db:
            row = self._select(db, tid)
            state = row["state"]
            if row["error"] == "interrupt_unconfirmed" or row["command"] == "cancelled":
                raise VaultError("invalid_state", "Transferência não pode ser priorizada agora.")
            if state not in ("queued", "retry") and not (
                state == "paused" and row["pause_reason"] == "auto"
            ):
                raise VaultError("invalid_state", "Selecione uma transferência aguardando na fila.")
            priority = db.execute("SELECT COALESCE(MAX(priority),0)+1 FROM transfer").fetchone()[0]
            db.execute(
                "UPDATE transfer SET priority=?,state=CASE WHEN state='paused' THEN 'queued' "
                "ELSE state END,pause_reason=NULL,retry_at=0 WHERE id=?",
                (priority, tid),
            )
        self._emit(tid)
        self._wake_queue()

    def reconcile_remote_removed(self) -> list[int]:
        """Pausa transferências ativas cujo nó foi removido remotamente sem apagar volume/transfer."""
        affected: list[int] = []
        with self.catalog.transaction() as db:
            rows = db.execute(
                "SELECT t.id FROM transfer t "
                "WHERE t.state IN ('queued','running','paused','retry') "
                "AND NOT EXISTS (SELECT 1 FROM node n WHERE n.id=t.node_id) "
                "AND NOT (t.state='paused' AND t.pause_reason='remote_removed' "
                "AND t.error='remote_removed')"
            ).fetchall()
            for row in rows:
                db.execute(
                    "UPDATE transfer SET state='paused',pause_reason='remote_removed',"
                    "error='remote_removed',retry_at=0,command=NULL WHERE id=?",
                    (row["id"],),
                )
                affected.append(row["id"])
        for tid in affected:
            self._emit(tid)
        if affected:
            self._wake_queue()
        return affected

    def command(self, tid: int, action: str) -> None:
        cleanup = None
        with self.catalog.mutation() as db:
            row = self._select(db, tid)
            state = row["state"]
            if row["error"] == "interrupt_unconfirmed":
                raise VaultError("invalid_state", "Reabra a sessão para concluir a interrupção.")
            if action == "queued" and row["node_present"] is None:
                raise VaultError(
                    "remote_removed", "Objeto removido remotamente não pode ser retomado."
                )
            if action == "queued" and state in ("paused", "retry", "failed"):
                if row["command"] == "cancelled":
                    raise VaultError("invalid_state", "O cancelamento ainda está em reconciliação.")
                if WINDOWS and state == "failed" and row["direction"] == "down":
                    destination.reject_queued_windows(
                        db, row["dest_identity"], Path(row["path"]).name
                    )
                db.execute(
                    "UPDATE transfer SET state='queued',pause_reason=NULL,command=NULL,"
                    "retry_at=0,attempts=0,error=NULL WHERE id=?",
                    (tid,),
                )
            elif action in ("paused", "cancelled") and state == "running":
                # Cancelamento prevalece sobre qualquer comando posterior.
                db.execute(
                    "UPDATE transfer SET command=? WHERE id=? AND command IS NOT 'cancelled'",
                    (action, tid),
                )
            elif action == "paused" and state == "paused" and row["pause_reason"] == "auto":
                db.execute(
                    "UPDATE transfer SET pause_reason='user',command=NULL,retry_at=0 WHERE id=?",
                    (tid,),
                )
            elif (action == "cancelled" and state in (*ACTIVE, "failed")) or (
                action == "paused" and state in ("queued", "retry")
            ):
                pending = row["direction"] == "up" and self._has_publication(db, row["node_id"])
                command = "cancelled" if row["command"] == "cancelled" else action
                next_state = "retry" if pending else command
                db.execute(
                    "UPDATE transfer SET state=?,pause_reason=?,command=?,retry_at=0 WHERE id=?",
                    (
                        next_state,
                        "user" if next_state == "paused" else None,
                        command if pending else None,
                        tid,
                    ),
                )
                if command == "cancelled" and not pending:
                    if row["direction"] == "up":
                        if row["node_present"] is not None:
                            self._trash_cancelled_upload(db, row["node_id"])
                    else:
                        cleanup = row
            else:
                raise VaultError("invalid_state", "Comando fora do estado permitido.")
        if cleanup is not None:
            self._clean_cancelled(cleanup)
        self._emit(tid)
        self._wake_queue()

    def _clean_cancelled(self, row) -> None:
        if row["direction"] == "down":
            with self.catalog.transaction() as db:
                row = self._select(db, row["id"])
            try:
                self._remove_download_stage(row)
            except (OSError, VaultError):
                pass
        else:
            with self.catalog.transaction() as db:
                self._trash_cancelled_upload(db, row["node_id"])

    @staticmethod
    def _trash_cancelled_upload(db, node_id: str) -> None:
        # O histórico permanece acessível e o nome sai da árvore ativa.
        db.execute(
            "UPDATE node SET trashed_at=? WHERE id=? AND state='uploading'",
            (time.time_ns(), node_id),
        )

    def _stop(self, tid: int) -> None:
        with self.catalog.transaction() as db:
            command = db.execute("SELECT command FROM transfer WHERE id=?", (tid,)).fetchone()[0]
        if command:
            raise VaultError(command, "Transferência interrompida pelo usuário.")

    @staticmethod
    def _eligible_rows(db, now: float):
        return db.execute(
            "SELECT t.*,n.size FROM transfer t JOIN node n ON n.id=t.node_id "
            "WHERE ((t.state IN ('queued','retry') AND t.retry_at<=?) "
            "OR (t.state='paused' AND t.pause_reason='auto')) "
            "ORDER BY t.id",
            (now,),
        ).fetchall()

    @staticmethod
    def _rank_key(row, mode: str):
        if mode == "fifo":
            return (0 if row["priority"] > 0 else 1, -row["priority"], row["id"])
        remaining = max(0, row["size"] - row["bytes_done"])
        promoted = 1 if row["defer_count"] >= MAX_DEFERRALS else 0
        return (
            0 if row["priority"] > 0 else 1,
            -row["priority"],
            1 - promoted,
            row["id"] if promoted else remaining,
            row["id"],
        )

    def _next_job(self, db, now: float):
        eligible = self._eligible_rows(db, now)
        if not eligible:
            return None
        mode = self._queue_mode
        chosen = min(eligible, key=lambda row: self._rank_key(row, mode))
        if mode == "smart" and chosen["priority"] == 0:
            deferred = [
                (row["id"],)
                for row in eligible
                if row["id"] < chosen["id"] and row["priority"] == 0
            ]
            if deferred:
                db.executemany("UPDATE transfer SET defer_count=defer_count+1 WHERE id=?", deferred)
        return chosen

    def _next_fast_job(self, db, now: float):
        """Seleciona item pequeno ou priorizado para faixa expressa quando workers regulares levam itens grandes."""
        if self._queue_mode != "smart":
            return None
        running = db.execute(
            "SELECT t.*,n.size FROM transfer t JOIN node n ON n.id=t.node_id WHERE t.state='running'"
        ).fetchall()
        if not running:
            return None
        if any(
            max(0, r["size"] - r["bytes_done"]) <= _fast_limit(r["volume_size"]) for r in running
        ):
            return None
        min_running_rem = min(max(0, r["size"] - r["bytes_done"]) for r in running)
        max_running_pri = max(r["priority"] for r in running)
        eligible = self._eligible_rows(db, now)
        fast = [
            row
            for row in eligible
            if max(0, row["size"] - row["bytes_done"]) <= _fast_limit(row["volume_size"])
            and (
                row["priority"] > max_running_pri
                or max(0, row["size"] - row["bytes_done"]) * PREEMPT_FACTOR <= min_running_rem
            )
        ]
        if not fast:
            return None
        chosen = min(fast, key=lambda row: self._rank_key(row, "smart"))
        if chosen["priority"] == 0:
            deferred = [
                (row["id"],)
                for row in eligible
                if row["id"] < chosen["id"] and row["priority"] == 0
            ]
            if deferred:
                db.executemany("UPDATE transfer SET defer_count=defer_count+1 WHERE id=?", deferred)
        return chosen

    def _should_preempt(self, db, running, now: float) -> bool:
        if running["command"]:
            return False
        if running["direction"] == "up" and self._has_publication(db, running["node_id"]):
            return False
        eligible = self._eligible_rows(db, now)
        if not eligible:
            return False
        mode = self._queue_mode
        best = min(eligible, key=lambda row: self._rank_key(row, mode))
        if best["priority"] > running["priority"]:
            return True
        if mode != "smart" or best["priority"] < running["priority"]:
            return False
        if running["defer_count"] >= MAX_DEFERRALS:
            return False
        running_remaining = max(0, running["size"] - running["bytes_done"])
        best_remaining = max(0, best["size"] - best["bytes_done"])
        # Só interrompe se houver mais de um volume restante (ou antes de iniciar o primeiro)
        # e o candidato for suficientemente menor para compensar a troca de contexto.
        has_multi_left = running_remaining > running["volume_size"] or running["checkpoint"] == 0
        return has_multi_left and best_remaining * PREEMPT_FACTOR <= running_remaining

    def _yield_if_preempted(self, tid: int) -> None:
        """Ponto seguro entre volumes: verifica comando manual e preempção cooperativa."""
        with self.catalog.transaction() as db:
            running = self._select(db, tid)
            if running["node_present"] is None:
                raise VaultError("remote_removed", "Objeto removido remotamente.")
            if running["command"]:
                raise VaultError(running["command"], "Transferência interrompida pelo usuário.")
            if self._should_preempt(db, running, time.time()):
                raise VaultError(
                    "preempted", "Transferência pausada automaticamente por prioridade."
                )

    def _td_priority(self, row) -> int:
        if row["priority"] > 0:
            return PRIORITY_MANUAL
        with self._progress_lock:
            fast = row["id"] in self._fast_running
        remaining = max(0, row["size"] - row["bytes_done"])
        if fast or remaining <= _fast_limit(row["volume_size"]):
            return PRIORITY_FAST
        return PRIORITY_BACKGROUND if self._queue_mode == "smart" else PRIORITY_NORMAL

    def _control(
        self, tid: int, base: int, size: int, priority: int = PRIORITY_NORMAL
    ) -> TransferControl:
        return TransferControl(
            lambda done, _: self._sample(tid, base + min(size, max(0, done))),
            lambda: self._stop(tid),
            priority=priority,
        )

    def run_ready(self, stop_requested: Callable[[], bool] | None = None) -> list[TransferStatus]:
        if not self._run_lock.acquire(blocking=False):
            raise VaultError("busy", "Fila em execução.")
        try:
            self._recover_workers()
            self.reconcile_remote_removed()
            state = {"active_regular": self.config.concurrency, "fast_busy": False, "abort": False}
            with ThreadPoolExecutor(max_workers=self.config.concurrency + 1) as pool:
                executions = [
                    pool.submit(self._worker, stop_requested, state)
                    for _ in range(self.config.concurrency)
                ]
                executions.append(pool.submit(self._fast_worker, stop_requested, state))
                try:
                    ids = sorted(tid for future in executions for tid in future.result())
                except BaseException:
                    with self._queue_cond:
                        state["abort"] = True
                        self._queue_cond.notify_all()
                    raise
            return [self.status(tid) for tid in ids]
        finally:
            self._run_lock.release()

    def _worker(self, stop_requested: Callable[[], bool] | None, state: dict) -> list[int]:
        visited = []
        try:
            while True:
                with self._queue_cond:
                    if state["abort"]:
                        return visited
                if stop_requested is not None and stop_requested():
                    return visited
                blocked = False
                job = None
                row = None
                resumed_auto = False
                with self.catalog.transaction() as db:
                    now = time.time()
                    if self.remote.blocked_until(db) > now:
                        blocked = True
                    else:
                        job = self._next_job(db, now)
                        if job is not None:
                            tid = job["id"]
                            resumed_auto = (
                                job["state"] == "paused" and job["pause_reason"] == "auto"
                            )
                            db.execute(
                                "UPDATE transfer SET state='running',pause_reason=NULL,"
                                "attempts=attempts+1,error=NULL WHERE id=?",
                                (tid,),
                            )
                            row = self._select(db, tid)
                if row is None:
                    if not blocked:
                        with self._queue_cond:
                            if state["fast_busy"] and not state["abort"]:
                                self._queue_cond.wait(0.1)
                                continue
                    return visited
                visited.append(tid)
                self._execute(row, resumed_auto=resumed_auto)
                self._wake_queue()
        except BaseException:
            with self._queue_cond:
                state["abort"] = True
                self._queue_cond.notify_all()
            raise
        finally:
            with self._queue_cond:
                state["active_regular"] -= 1
                self._queue_cond.notify_all()

    def _fast_worker(self, stop_requested: Callable[[], bool] | None, state: dict) -> list[int]:
        visited = []
        try:
            while True:
                with self._queue_cond:
                    if state["abort"]:
                        return visited
                if stop_requested is not None and stop_requested():
                    return visited
                row = None
                resumed_auto = False
                with self.catalog.transaction() as db:
                    now = time.time()
                    if self.remote.blocked_until(db) <= now:
                        job = self._next_fast_job(db, now)
                        if job is not None:
                            tid = job["id"]
                            resumed_auto = (
                                job["state"] == "paused" and job["pause_reason"] == "auto"
                            )
                            db.execute(
                                "UPDATE transfer SET state='running',pause_reason=NULL,"
                                "attempts=attempts+1,error=NULL WHERE id=?",
                                (tid,),
                            )
                            row = self._select(db, tid)
                if row is None:
                    with self._queue_cond:
                        if state["active_regular"] <= 0 or state["abort"]:
                            return visited
                        self._queue_cond.wait(0.1)
                    continue
                with self._queue_cond:
                    state["fast_busy"] = True
                    self._queue_cond.notify_all()
                try:
                    visited.append(tid)
                    self._execute(row, resumed_auto=resumed_auto, fast_lane=True)
                finally:
                    with self._queue_cond:
                        state["fast_busy"] = False
                        self._queue_cond.notify_all()
        except BaseException:
            with self._queue_cond:
                state["abort"] = True
                self._queue_cond.notify_all()
            raise

    def _execute(self, row, *, resumed_auto: bool = False, fast_lane: bool = False) -> None:
        tid = row["id"]
        started = time.monotonic()
        with self._progress_lock:
            self._live[tid] = row["bytes_done"], started, row["bytes_done"], 0.0, started
            if fast_lane:
                self._fast_running.add(tid)
            if resumed_auto:
                self._auto_resumed.add(tid)
                self._stages[tid] = ("resuming_auto", "Retomada automaticamente", False)
            else:
                self._stages[tid] = ("preparing", "Preparando transferência", False)
        self._emit(tid)
        try:
            self._run_job(row, started)
        finally:
            with self._progress_lock:
                self._live.pop(tid, None)
                self._stages.pop(tid, None)
                self._auto_resumed.discard(tid)
                self._fast_running.discard(tid)
        self._emit(tid)

    def _run_job(self, row, started: float) -> None:
        tid = row["id"]
        error = None
        try:
            if row["node_present"] is None:
                raise VaultError("remote_removed", "Objeto removido remotamente.")
            if row["direction"] == "up":
                self._reconcile_publications(row)
                self._stop(tid)
                if row["telegram_import"] is not None:
                    self._import(row)
                else:
                    self._upload(row)
            else:
                self._download(row)
        except VaultError as exc:
            error = exc
        except OSError:
            error = VaultError("local_io", "Falha de entrada ou saída no arquivo local.")
        except (RuntimeError, ValueError, KeyError, TypeError):
            error = VaultError("worker_error", "O worker terminou antes de concluir a operação.")
        elapsed = time.monotonic() - started
        cleanup = False
        with self.catalog.transaction() as db:
            command = self._select(db, tid)["command"]
            if error is not None:
                state, delay, pause_reason = "failed", 0.0, None
                unconfirmed = error.code == "interrupt_unconfirmed"
                pending = row["direction"] == "up" and self._has_publication(db, row["node_id"])
                preempted = error.code == "preempted" and not command and not pending
                if preempted:
                    state, pause_reason = "paused", "auto"
                    db.execute("UPDATE transfer SET attempts=MAX(0,attempts-1) WHERE id=?", (tid,))
                elif error.code == "remote_removed":
                    state, pause_reason = "paused", "remote_removed"
                elif pending:
                    state, delay = "retry", min(300, 2 ** min(row["attempts"], 8))
                    unconfirmed = True
                    error = VaultError("send_unconfirmed", "Confirmação remota pendente.")
                elif command and not unconfirmed:
                    state = command
                    if command == "paused":
                        pause_reason = "user"
                elif error.code == "flood_wait":
                    state, delay = "retry", error.retry_after or 60
                    db.execute("UPDATE transfer SET attempts=attempts-1 WHERE id=?", (tid,))
                elif error.code == "network" and row["attempts"] < self.config.attempts:
                    state, delay = "retry", min(300, 2 ** min(row["attempts"], 9))
                db.execute(
                    "UPDATE transfer SET state=?,pause_reason=?,error=?,retry_at=?,command=? "
                    "WHERE id=?",
                    (
                        state,
                        pause_reason,
                        None if (preempted or (command and not unconfirmed)) else error.code,
                        time.time() + delay if delay else 0,
                        command if unconfirmed else None,
                        tid,
                    ),
                )
                cleanup = state == "cancelled"
            db.execute(
                "UPDATE transfer SET active_seconds=active_seconds+? WHERE id=?", (elapsed, tid)
            )
        if cleanup:
            self._clean_cancelled(row)

    def _reconcile_publications(self, row) -> None:
        node_id, tid = row["node_id"], row["id"]
        with self.catalog.transaction() as db:
            captions = [
                item[0][7:]
                for item in db.execute(
                    "SELECT key FROM meta WHERE value=? AND key LIKE 'flight:%'", (node_id,)
                )
            ]
        for caption in captions:
            self._set_stage(tid, "reconciling", "Aguardando confirmação do Telegram", False)
            meta = parse_caption(caption)
            if meta.get("t") == "copy" and row["telegram_import"] is not None:
                state = telegram_import.state_for(row)
                self.remote.copy(
                    telegram_import.import_transport(self.remote),
                    state["volumes"][meta["i"]],
                    caption,
                    ignore_progress,
                    reconcile=True,
                )
                continue
            doc = self.remote.find(caption, ignore_progress)
            if doc is None:
                continue
            if "i" not in meta:
                if row["upload_manifest"] is None:
                    ref = self.remote.check(doc, caption, doc.size)
                else:
                    raw = row["upload_manifest"].encode()
                    expected = self.remote.caption(
                        "manifest", node_id, hashlib.sha256(raw).hexdigest()
                    )
                    ref = self.remote.check(doc, expected, len(raw))
            with self.catalog.transaction() as db:
                if "i" in meta:
                    index = meta["i"]
                    volume = db.execute(
                        "SELECT size FROM volume WHERE node_id=? AND idx=?", (node_id, index)
                    ).fetchone()
                    ref = self.remote.check(doc, caption, volume["size"])
                    db.execute(
                        "UPDATE volume SET ref=? WHERE node_id=? AND idx=?",
                        (encode(vars(ref)), node_id, index),
                    )
                    db.execute(
                        "UPDATE transfer SET checkpoint=max(checkpoint,?),bytes_done=max(bytes_done,?) WHERE id=?",
                        (index + 1, index * row["volume_size"] + volume["size"], tid),
                    )
                else:
                    db.execute(
                        "UPDATE meta SET value=? WHERE key=?",
                        (encode(vars(ref)), "send:" + caption),
                    )
                db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))

    def _import(self, row) -> None:
        tid, node_id = row["id"], row["node_id"]
        if row["upload_manifest"] is not None:
            self._publish_upload(row, json.loads(row["upload_manifest"]))
            return
        state = telegram_import.state_for(row)
        transport = telegram_import.import_transport(self.remote)
        if "volumes" not in state:
            self._set_stage(tid, "reading_manifest", "Preparando documentos do Telegram")
            state = telegram_import.prepare(self.remote, row, state)
        with self.catalog.transaction() as db:
            row = self._select(db, tid)
        copied_volumes = []
        done = 0
        for index, volume in enumerate(state["volumes"]):
            self._yield_if_preempted(tid)
            caption = copy_caption(self.config.namespace, node_id, index, state["key"])
            self._set_stage(
                tid,
                "copying",
                f"Copiando documento {index + 1} de {len(state['volumes'])} no Telegram",
            )
            ref = self.remote.copy(
                transport,
                volume,
                caption,
                self._control(tid, done, volume["size"], self._td_priority(row)),
            )
            copied_volumes.append(
                {
                    "i": index,
                    "size": volume["size"],
                    "sha256": volume["sha256"],
                    "chat": ref.chat_id,
                    "msg": ref.message_id,
                    "uid": ref.unique_id,
                }
            )
            done += volume["size"]
            with self.catalog.transaction() as db:
                db.execute(
                    "UPDATE transfer SET checkpoint=?,bytes_done=?,defer_count=0 WHERE id=?",
                    (index + 1, done, tid),
                )
        manifest = state["manifest"] | {"volumes": copied_volumes}
        with self.catalog.transaction() as db:
            db.execute("UPDATE transfer SET upload_manifest=? WHERE id=?", (encode(manifest), tid))
        self._publish_upload(row, manifest)

    def _read_upload_volume(self, src, size: int, tid: int, *, digest=None, out=None) -> str:
        volume = hashlib.sha256()
        while size:
            self._stop(tid)
            chunk = src.read(min(size, CHUNK))
            if not chunk:
                raise VaultError("source_changed", "Origem foi truncada.")
            volume.update(chunk)
            if digest is not None:
                digest.update(chunk)
            if out is not None:
                out.write(chunk)
            size -= len(chunk)
        return volume.hexdigest()

    @staticmethod
    def _check_upload_stat(src, row, ctime: int) -> None:
        st = os.fstat(src.fileno())
        file_id, created, changed = source_metadata(src.fileno())
        if (changed if WINDOWS else st.st_ctime_ns) != ctime or not same_source(
            st, row["source_signature"], file_id=file_id, created_ns=created
        ):
            raise VaultError("source_changed", "Origem alterada durante a leitura.")

    def _upload_fingerprint(self, src, row, ctime: int, first_volume: Path):
        tid, size, limit = row["id"], row["size"], row["volume_size"]
        count = (size + limit - 1) // limit
        stored = row["upload_fingerprint"]
        if stored is not None:
            saved_ctime, digest, expected = json.loads(stored)
            if len(expected) != count:
                raise VaultError("integrity", "Impressão digital do upload inválida.")
            if ctime is not None and saved_ctime == ctime:
                return digest, expected, False
        else:
            with self.catalog.transaction() as db:
                previous = db.execute(
                    "SELECT idx,sha256 FROM volume WHERE node_id=? ORDER BY idx",
                    (row["node_id"],),
                ).fetchall()
            if previous and (
                len(previous) != count
                or any(volume["idx"] != index for index, volume in enumerate(previous))
            ):
                raise VaultError(
                    "source_unverified", "Este envio antigo não tem prova do conteúdo integral."
                )
            expected = [volume["sha256"] for volume in previous]

        total = hashlib.sha256() if stored is None else None
        hashes = []
        for index in range(count):
            self._yield_if_preempted(tid)
            length = min(limit, size - index * limit)
            if index == 0 and stored is None:
                with first_volume.open("wb") as out:
                    sha = self._read_upload_volume(src, length, tid, digest=total, out=out)
            else:
                sha = self._read_upload_volume(src, length, tid, digest=total)
            if expected and sha != expected[index]:
                raise VaultError("source_changed", f"Volume de origem {index + 1} foi modificado.")
            if total is not None:
                hashes.append(sha)
            self._check_upload_stat(src, row, ctime)
        if src.read(1):
            raise VaultError("source_changed", "Origem cresceu durante a leitura.")
        self._check_upload_stat(src, row, ctime)
        src.seek(0)
        if total is not None:
            digest = total.hexdigest()
        else:
            hashes = expected
        with self.catalog.transaction() as db:
            db.execute(
                "UPDATE transfer SET upload_fingerprint=? WHERE id=?",
                (encode([ctime, digest, hashes]), tid),
            )
        return digest, hashes, stored is None and count > 0

    def _upload(self, row) -> None:
        if row["upload_manifest"] is not None:
            self._publish_upload(row, json.loads(row["upload_manifest"]))
            return

        tid, node_id, limit = row["id"], row["node_id"], row["volume_size"]
        total_size = row["size"]
        count = (total_size + limit - 1) // limit
        volumes = []
        refs = []
        path = Path(row["path"])
        if tid not in self._auto_resumed:
            self._set_stage(tid, "preparing", "Preparando arquivo", False)
        with (
            temporary_work(prefix="vaultgram-volume-") as work,
            open_source(path) as src,
        ):
            first = os.fstat(src.fileno())
            file_id, created, changed = source_metadata(src.fileno())
            if not stat.S_ISREG(first.st_mode) or not same_source(
                first, row["source_signature"], file_id=file_id, created_ns=created
            ):
                raise VaultError("source_changed", "Origem alterada após o enfileiramento.")
            ctime = changed if WINDOWS else first.st_ctime_ns
            digest, expected, staged_first = self._upload_fingerprint(
                src, row, ctime, Path(work) / "000000.vol"
            )
            for index in range(count):
                self._stop(tid)
                self._check_upload_stat(src, row, ctime)
                size = min(limit, total_size - index * limit)
                with self.catalog.transaction() as db:
                    previous = db.execute(
                        "SELECT * FROM volume WHERE node_id=? AND idx=?", (node_id, index)
                    ).fetchone()
                partial = Path(work) / f"{index:06d}.vol"
                sha = expected[index]
                confirmed = previous is not None and previous["ref"] is not None
                if previous is not None and (size, sha) != (previous["size"], previous["sha256"]):
                    raise VaultError(
                        "source_changed", "Volume de origem diverge da tentativa anterior."
                    )
                if not confirmed:
                    self._yield_if_preempted(tid)
                    self._set_stage(
                        tid,
                        "preparing_volume",
                        f"Preparando volume {index + 1} de {count} (SHA-256)",
                        False,
                    )
                if confirmed or (index == 0 and staged_first):
                    src.seek(size, os.SEEK_CUR)
                else:
                    with partial.open("wb") as out:
                        if self._read_upload_volume(src, size, tid, out=out) != sha:
                            raise VaultError(
                                "source_changed", f"Volume de origem {index + 1} foi modificado."
                            )
                self._check_upload_stat(src, row, ctime)
                caption = build_caption(node_id, index, count, sha)
                base = index * limit
                if confirmed:
                    ref = MessageRef(**json.loads(previous["ref"]))
                else:
                    if previous is None:
                        with self.catalog.transaction() as db:
                            db.execute(
                                "INSERT INTO volume VALUES(?,?,?,?,NULL)",
                                (node_id, index, size, sha),
                            )
                    control = self._control(tid, base, size, self._td_priority(row))
                    if previous:
                        self._set_stage(
                            tid,
                            "confirming_volume",
                            f"Verificando volume {index + 1} de {count} no Telegram",
                            False,
                        )
                    doc = self.remote.find(caption, control) if previous else None
                    if doc is None:
                        control.check()
                        self._set_stage(
                            tid,
                            "uploading_volume",
                            f"Enviando volume {index + 1} de {count}",
                            True,
                        )
                        doc = self.remote.send(partial, caption, control)
                    self._set_stage(
                        tid,
                        "confirming_volume",
                        f"Aguardando confirmação do volume {index + 1} de {count}",
                        False,
                    )
                    ref = self.remote.check(doc, caption, size)
                    partial.unlink()
                if not confirmed:
                    with self.catalog.transaction() as db:
                        db.execute(
                            "UPDATE volume SET ref=? WHERE node_id=? AND idx=?",
                            (encode(vars(ref)), node_id, index),
                        )
                        db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))
                        db.execute(
                            "UPDATE transfer SET checkpoint=max(checkpoint,?),"
                            "bytes_done=max(bytes_done,?),defer_count=0 WHERE id=?",
                            (index + 1, base + size, tid),
                        )
                volumes.append(Volume(index, size, sha))
                refs.append({"chat": ref.chat_id, "msg": ref.message_id, "uid": ref.unique_id})
            self._check_upload_stat(src, row, ctime)
        self._stop(tid)
        manifest = json.loads(
            build_manifest(node_id, row["name"], total_size, digest, limit, volumes, refs)
        )
        manifest.update(
            parent=row["parent_id"],
            mime=row["mime"],
            created=row["created_at"],
            src_created_ns=row["source_created_at"],
            src_modified_ns=row["source_modified_at"],
        )
        with self.catalog.transaction() as db:
            db.execute("UPDATE transfer SET upload_manifest=? WHERE id=?", (encode(manifest), tid))
        self._publish_upload(row, manifest)

    def _publish_upload(self, row, manifest: dict) -> None:
        tid, node_id = row["id"], row["node_id"]
        validate_manifest(manifest, self.config.chat_id)
        if (manifest["id"], manifest["size"]) != (node_id, row["size"]):
            raise VaultError("integrity", "Manifesto local pertence a outro upload.")
        self._stop(tid)
        self._set_stage(tid, "publishing_manifest", "Publicando manifesto", False)
        self.remote.publish(
            "manifest",
            node_id,
            manifest,
            TransferControl(
                ignore_progress, lambda: self._stop(tid), priority=self._td_priority(row)
            ),
        )
        self._set_stage(tid, "updating_catalog", "Atualizando catálogo", False)
        v2_enqueued = False
        with self.catalog.transaction() as db:
            if db.execute("SELECT 1 FROM node WHERE id=?", (node_id,)).fetchone() is None:
                raise VaultError("remote_removed", "Objeto removido remotamente.")
            node_row = db.execute(
                "SELECT parent_id,name,mime FROM node WHERE id=?", (node_id,)
            ).fetchone()
            sync_row = db.execute("SELECT fence_message_id FROM sync_state WHERE id=1").fetchone()
            v2_active = sync_row is not None and sync_row["fence_message_id"] is not None
            self._finish(db, tid)
            db.execute(
                "UPDATE transfer SET upload_manifest=NULL,upload_fingerprint=NULL,telegram_import=? WHERE id=?",
                (
                    encode({"key": manifest["import_key"], "count": len(manifest["volumes"])})
                    if row["telegram_import"]
                    else None,
                    tid,
                ),
            )
            integrity = (
                ("unknown" if manifest["sha256"] is None else "known")
                if row["telegram_import"]
                else ("known" if v2_active else None)
            )
            db.execute(
                "UPDATE node SET state='ready',sha256=?,manifest=?,modified_at=?,integrity=? WHERE id=?",
                (
                    manifest["sha256"],
                    encode(manifest),
                    time.time_ns(),
                    integrity,
                    node_id,
                ),
            )
            if v2_active:
                self.remote._enqueue_event_tx(
                    db,
                    [
                        {
                            "op": "put_file",
                            "node": node_id,
                            "parent": node_row["parent_id"],
                            "name": node_row["name"],
                            "mime": node_row["mime"],
                            "manifest": manifest,
                            "integrity": "unknown" if manifest["sha256"] is None else "known",
                            "telegram_message_at": manifest.get("telegram_date"),
                        }
                    ],
                )
                v2_enqueued = True
            else:
                self.catalog.record(db, "import" if row["telegram_import"] else "upload", [node_id])
            if row["telegram_import"]:
                db.executemany(
                    "DELETE FROM meta WHERE key=?",
                    (
                        ("send:" + volume_caption(manifest, index),)
                        for index in range(len(manifest["volumes"]))
                    ),
                )
        if v2_enqueued:
            self.remote._reproject_local()

    def _partial(self, row) -> Path:
        dest = Path(row["path"])
        namespace = self.config.namespace
        if self.config.environment == "production":
            namespace = (
                f"production-v{self.config.protocol_version}-{self.config.chat_id}-{namespace}"
            )
        return dest.with_name(f".vaultgram-{namespace}-{row['node_id']}-{row['id']}.part")

    @contextmanager
    def _download_parent(self, row):
        dest = destination.absolute(Path(row["path"]))
        if WINDOWS and row["dest_identity"] is None:
            raise destination.changed()
        if row["dest_root"] is not None and not dest.is_relative_to(row["dest_root"]):
            raise destination.changed()
        with destination.directory(dest.parent) as parent:
            actual = encode(destination.identity(parent))
            if row["dest_identity"] is not None and row["dest_identity"] != actual:
                raise destination.changed()
            yield parent

    @staticmethod
    def _stage_name(row) -> tuple[str, str]:
        return tuple(json.loads(row["download_stage"]))

    def _remove_download_stage(self, row) -> None:
        if row["download_stage"] is None:
            return
        name, expected = self._stage_name(row)
        with (
            self._download_parent(row) as parent,
            destination.directory((name,), root=parent, missing=True, cleanup=True) as stage,
        ):
            if stage is None or not destination.private_directory(stage):
                return
            if encode(destination.identity(stage)) != expected:
                return
            destination.verify_child(parent, name, stage)
            destination.remove_stage(parent, name, stage)

    def _download(self, row) -> None:
        tid = row["id"]
        dest = Path(row["path"])
        with self._download_parent(row) as parent:
            if row["download_stage"] is None:
                destination.absent(parent, dest.name)
                name = f"{self._partial(row).name}.{os.urandom(8).hex()}.d"
                destination.mkdir(parent, name, private=True)
                with destination.directory((name,), root=parent) as stage:
                    expected = encode(destination.identity(stage))
                    destination.sync(parent)
                with self.catalog.transaction() as db:
                    db.execute(
                        "UPDATE transfer SET dest_identity=?,download_stage=? WHERE id=?",
                        (encode(destination.identity(parent)), encode([name, expected]), tid),
                    )
                    row = self._select(db, tid)
            name, expected = self._stage_name(row)
            with destination.directory((name,), root=parent) as stage:
                if (
                    not destination.private_directory(stage)
                    or encode(destination.identity(stage)) != expected
                ):
                    raise destination.changed()
                self._download_into(row, dest, parent, stage)
        try:
            self._remove_download_stage(row)
        except (OSError, VaultError):
            # A limpeza pode ser repetida na reabertura.
            pass

    def _download_into(self, row, dest: Path, parent: int, stage: int) -> None:
        tid = row["id"]
        name, _ = self._stage_name(row)
        destination.verify_child(parent, name, stage)
        if tid not in self._auto_resumed:
            self._set_stage(tid, "reading_manifest", "Consultando manifesto", False)
        manifest = json.loads(row["manifest"])
        validate_manifest(manifest, self.config.chat_id)
        volumes = manifest["volumes"]
        expected_hash = manifest["sha256"] or row["node_sha256"]
        checkpoint = row["checkpoint"] if volumes and volumes[0]["sha256"] is not None else 0
        total = hashlib.sha256()
        existing = destination.entry(parent, dest.name)
        staged = destination.entry(stage, "data")
        if existing is not None and (
            staged is None
            or not stat.S_ISREG(existing.st_mode)
            or not destination.same_entries(existing, staged)
        ):
            raise VaultError("destination_exists", "Destino já existe.")
        with (
            temporary_work(prefix="vaultgram-download-") as work,
            (
                destination.open_published(stage, "data")
                if existing is not None
                else destination.open_file(stage, "data", write=True)
            ) as out,
        ):
            info = os.fstat(out.fileno())
            links = destination.link_count(out.fileno(), info)
            if (
                not stat.S_ISREG(info.st_mode)
                or links != (2 if existing else 1)
                or (staged is not None and not destination.same_file(out.fileno(), staged))
            ):
                raise destination.changed()
            if staged is None:
                destination.sync(stage)
            if existing is not None:
                if (
                    info.st_size != row["size"]
                    or hashlib.file_digest(out, "sha256").hexdigest() != expected_hash
                ):
                    raise VaultError(
                        "integrity", "Destino publicado antes da interrupção está corrompido."
                    )
                self._publish_download(row, dest, parent, stage, out, already_linked=True)
                return
            if staged is None and checkpoint:
                # Bancos anteriores mantinham o parcial no próprio diretório. Leia sem alterá-lo.
                legacy = destination.entry(parent, self._partial(row).name)
                if legacy is not None and stat.S_ISREG(legacy.st_mode):
                    with destination.open_file(parent, self._partial(row).name) as old:
                        if stat.S_ISREG(os.fstat(old.fileno()).st_mode):
                            for volume in volumes[:checkpoint]:
                                if not self._copy_verify(old, out, volume, total, tid):
                                    break
                    out.seek(0)
                    total = hashlib.sha256()
            base, start = 0, 0
            for volume in volumes[:checkpoint]:
                self._set_stage(
                    tid, "verifying_checkpoint", "Verificando volumes já baixados", False
                )
                verified = total.copy()
                if not self._copy_verify(out, None, volume, verified, tid):
                    out.seek(base)
                    out.truncate(base)
                    out.flush()
                    os.fsync(out.fileno())
                    with self.catalog.transaction() as db:
                        db.execute(
                            "UPDATE transfer SET checkpoint=?,bytes_done=? WHERE id=?",
                            (start, base, tid),
                        )
                    break
                total = verified
                base += volume["size"]
                start += 1
            out.truncate(base)
            for volume in volumes[start:]:
                self._yield_if_preempted(tid)
                idx, size = volume["i"], volume["size"]
                caption = volume_caption(manifest, idx)
                ref = MessageRef(volume["chat"], volume["msg"], volume["uid"])
                spool = Path(work) / "volume.bin"
                self._set_stage(
                    tid,
                    "downloading_volume",
                    f"Baixando volume {idx + 1} de {len(volumes)}",
                    True,
                )
                self.remote.call(
                    self.remote.transport.download,
                    ref,
                    caption,
                    spool,
                    self._control(tid, base, size, self._td_priority(row)),
                )
                self._set_stage(
                    tid,
                    "assembling",
                    (
                        f"Reconstituindo e verificando volume {idx + 1} de {len(volumes)}"
                        if expected_hash
                        else "Calculando o primeiro SHA-256 do documento"
                    ),
                    False,
                )
                destination.verify_path(dest.parent, parent)
                destination.verify_child(parent, name, stage)
                with spool.open("rb") as inp:
                    if not self._copy_verify(inp, out, volume, total, tid) or inp.read(1):
                        raise VaultError("integrity", f"Volume {idx} corrompido.")
                spool.unlink()
                base += size
                out.flush()
                os.fsync(out.fileno())
                with self.catalog.transaction() as db:
                    db.execute(
                        "UPDATE transfer SET checkpoint=?,bytes_done=?,defer_count=0 WHERE id=?",
                        (idx + 1, base, tid),
                    )
            self._set_stage(tid, "verifying_sha256", "Verificando integridade SHA-256", False)
            digest = total.hexdigest()
            if base != row["size"] or (expected_hash is not None and digest != expected_hash):
                raise VaultError("integrity", "Hash ou tamanho do arquivo remontado divergente.")
            out.flush()
            os.fsync(out.fileno())
            if expected_hash is None:
                self._register_import_hash(row, digest)
            self._set_stage(tid, "finalizing", "Finalizando arquivo", False)
            self._publish_download(row, dest, parent, stage, out)

    def _register_import_hash(self, row, digest: str) -> None:
        with self.catalog.transaction() as db:
            if db.execute("SELECT 1 FROM node WHERE id=?", (row["node_id"],)).fetchone() is None:
                raise VaultError("remote_removed", "Objeto removido remotamente.")
            current = self.catalog.require(db, row["node_id"])
            if current["sha256"] is not None and current["sha256"] != digest:
                raise VaultError("integrity", "O SHA-256 diverge do primeiro registro.")
            if current["sha256"] is None:
                db.execute(
                    "UPDATE node SET sha256=?,integrity='recorded' WHERE id=?",
                    (digest, row["node_id"]),
                )
                self.catalog.record(db, "record_hash", [row["node_id"]])
            # A referência não existia quando esta leitura começou.
            db.execute("UPDATE transfer SET verified_sha256=0 WHERE id=?", (row["id"],))

    def _publish_download(
        self, row, dest: Path, parent: int, stage: int, out, *, already_linked=False
    ) -> None:
        fd = out.fileno()
        name, _ = self._stage_name(row)
        destination.verify_path(dest.parent, parent)
        destination.verify_child(parent, name, stage)
        if not already_linked and restore_times(
            fd, row["source_created_at"], row["source_modified_at"]
        ):
            os.fsync(fd)
        with self.catalog.transaction() as db:
            if db.execute("SELECT 1 FROM node WHERE id=?", (row["node_id"],)).fetchone() is None:
                raise VaultError("remote_removed", "Objeto removido remotamente.")
            self._finish(db, row["id"])
            destination.verify_path(dest.parent, parent)
            destination.verify_child(parent, name, stage)
            if already_linked:
                current = destination.entry(parent, dest.name)
                if not destination.same_file(fd, current):
                    raise destination.changed()
            else:
                try:
                    destination.publish(fd, parent, dest.name)
                except FileExistsError:
                    raise VaultError("destination_exists", "Destino já existe.") from None
            if WINDOWS:
                os.fsync(fd)
            destination.sync(parent)
            destination.verify_path(dest.parent, parent)
            current = destination.entry(parent, dest.name)
            if not destination.same_file(fd, current):
                raise destination.changed()
            db.execute("UPDATE node SET opened_at=? WHERE id=?", (time.time_ns(), row["node_id"]))
            self.catalog.record(db, "open", [row["node_id"]])

    def _copy_verify(self, inp, out, volume: dict, total, tid: int) -> bool:
        digest = hashlib.sha256()
        remaining = volume["size"]
        while remaining:
            self._stop(tid)
            data = inp.read(min(CHUNK, remaining))
            if not data:
                return False
            total.update(data)
            digest.update(data)
            if out is not None:
                out.write(data)
            remaining -= len(data)
        return volume["sha256"] is None or digest.hexdigest() == volume["sha256"]

    def _finish(self, db, tid: int) -> None:
        command = self._select(db, tid)["command"]
        if command:
            raise VaultError(command, "Transferência interrompida pelo usuário.")
        db.execute(
            "UPDATE transfer SET state='done',pause_reason=NULL,priority=0,defer_count=0,"
            "retry_at=0,command=NULL WHERE id=?",
            (tid,),
        )
