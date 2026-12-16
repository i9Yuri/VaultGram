"""Fila durável, checkpoints por volume e execução fora da interface gráfica."""

import hashlib
import json
import mimetypes
import os
import sqlite3
import stat
import tempfile
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Condition, Lock, RLock

from vaultgram.poc.events import build_caption, parse_caption
from vaultgram.poc.volumes import CHUNK, Volume, build_manifest, sha256_file

from .catalog import Catalog, encode, name_key
from .contracts import MessageRef, QueueProgress, TransferControl, TransferStatus, VaultError
from .fsmeta import restore_mtime, source_times
from .remote import RemoteStore, ignore_progress, validate_manifest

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
    "SELECT t.*,n.size,n.manifest,n.parent_id,n.name,n.mime,n.created_at,"
    "n.source_created_at,n.source_modified_at "
    "FROM transfer t JOIN node n ON n.id=t.node_id"
)


def signature(st: os.stat_result) -> str:
    # `st_dev` não é estável entre reinícios (subvolumes btrfs, USB) e `st_ctime` muda com
    # chmod, links e xattrs. O conteúdo já enviado é protegido pelo SHA-256 de cada volume.
    return encode([st.st_ino, st.st_size, st.st_mtime_ns])


def same_source(st: os.stat_result, stored: str | None) -> bool:
    """Compara com a assinatura salva. Aceita o formato antigo [dev, ino, size, mtime, ctime]."""
    try:
        saved = json.loads(stored)
    except (TypeError, ValueError):
        return False
    if isinstance(saved, list) and len(saved) == 5:
        saved = saved[1:4]
    return saved == [st.st_ino, st.st_size, st.st_mtime_ns]


def safe_component(name: str) -> str:
    """Nome de catálogo utilizável como um único componente de caminho local."""
    try:
        name_key(name)
    except VaultError:
        raise VaultError("invalid_name", "O catálogo contém um nome de arquivo inseguro.") from None
    return name


def _fast_limit(volume_size: int) -> int:
    return min(volume_size, FAST_LANE_LIMIT)


def source_info(path: Path):
    if path.is_symlink():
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
                self._partial(row).unlink(missing_ok=True)
            except OSError:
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
                """SELECT t.*,n.size FROM transfer t JOIN node n ON n.id=t.node_id
                   WHERE t.state='running' OR
                         (t.state='failed' AND t.error='interrupt_unconfirmed')"""
            ).fetchall()
            for row in rows:
                node_id = row["node_id"]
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

    def _enqueue_upload(self, db, path: Path, parent_id: str | None, name: str | None) -> int:
        st = source_info(path)
        mime = mimetypes.guess_type(str(path))[0]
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
            (node_id, str(path.resolve()), signature(st), self.config.volume_size),
        ).lastrowid

    def enqueue_directory(self, path: Path, parent_id: str | None) -> tuple[str, list[int]]:
        if path.is_symlink() or not path.is_dir():
            raise VaultError("invalid_source", "A origem precisa ser um diretório regular.")
        with self.catalog.names(), self.catalog.mutation() as db:
            root = self.catalog.create(db, path.name, parent_id)
            folders = [root]
            transfers = []
            pending = [(path, root)]
            while pending:
                directory, parent = pending.pop()
                for child in sorted(directory.iterdir()):
                    if child.is_symlink():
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
        if dest.exists() or dest.is_symlink():
            raise VaultError("destination_exists", "Destino já existe.")
        try:
            with self.catalog.mutation() as db:
                node = self.catalog.require(db, node_id, visible=True)
                if node["kind"] != "file":
                    raise VaultError("invalid_source", "Selecione um arquivo para baixar.")
                tid = self._insert_download(db, node, dest.resolve(), None)
        except sqlite3.IntegrityError:
            raise VaultError("destination_busy", "Destino já está na fila.") from None
        self._wake_queue()
        return tid

    @staticmethod
    def _insert_download(db, node, dest: Path, root: Path | None) -> int:
        return db.execute(
            "INSERT INTO transfer(node_id,direction,state,path,volume_size,dest_root) "
            "VALUES(?,'down','queued',?,?,?)",
            (
                node["id"],
                str(dest),
                json.loads(node["manifest"])["volume_size"],
                None if root is None else str(root),
            ),
        ).lastrowid

    def enqueue_tree_download(self, node_ids: Sequence[str], dest_dir: Path) -> list[int]:
        """Enfileira arquivos e pastas sob `dest_dir`, reproduzindo a hierarquia.

        Tudo ou nada: qualquer conflito aborta antes de criar diretórios ou transferências.
        Pastas já existentes no destino são reaproveitadas; arquivos existentes nunca.
        """
        try:
            root = dest_dir.resolve(strict=True)
        except (OSError, RuntimeError):
            raise VaultError(
                "invalid_destination", "O destino precisa ser um diretório existente."
            ) from None
        if not root.is_dir():
            raise VaultError("invalid_destination", "O destino precisa ser um diretório.")
        try:
            with self.catalog.mutation() as db:
                folders, files = self._plan_tree(db, node_ids)
                planned = {*(path for path in folders), *(path for path, _ in files)}
                if len(planned) != len(folders) + len(files):
                    raise VaultError(
                        "destination_conflict", "Há itens com o mesmo caminho de destino."
                    )
                for path in folders:
                    self._check_destination(root, path, is_dir=True)
                for path, _ in files:
                    self._check_destination(root, path, is_dir=False)
                for path in folders:  # pais antes dos filhos (ordem do plano)
                    target_dir = root.joinpath(*path)
                    if not target_dir.is_relative_to(root):
                        raise VaultError(
                            "unsafe_destination", "O destino saiu do diretório escolhido."
                        )
                    target_dir.mkdir(exist_ok=True)
                ids = []
                for path, node in files:
                    dest = root.joinpath(*path)
                    if not dest.is_relative_to(root):
                        raise VaultError(
                            "unsafe_destination", "O destino saiu do diretório escolhido."
                        )
                    ids.append(self._insert_download(db, node, dest, root))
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
    def _check_destination(root: Path, parts: tuple[str, ...], *, is_dir: bool) -> None:
        """Nenhum componente existente pode ser link simbólico; arquivos nunca são sobrescritos."""
        current = root
        for index, part in enumerate(parts):
            current = current / part
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                return  # o resto não existe: será criado por nós
            last = index == len(parts) - 1
            if stat.S_ISLNK(info.st_mode):
                raise VaultError("unsafe_destination", "O destino contém um link simbólico.")
            if not stat.S_ISDIR(info.st_mode):
                raise VaultError("destination_exists", "Já existe um arquivo no destino.")
            if last and not is_dir:
                raise VaultError("destination_exists", "Já existe uma pasta com esse nome.")

    @staticmethod
    def _select(db, tid: int):
        row = db.execute(TRANSFER_ROWS + " WHERE t.id=?", (tid,)).fetchone()
        if row is None:
            raise VaultError("not_found", "Transferência não encontrada.")
        return row

    def _status(self, row) -> TransferStatus:
        done, average, current = row["bytes_done"], 0.0, 0.0
        state = row["state"]
        with self._progress_lock:
            active = self._live.get(row["id"])
            live_stage = self._stages.get(row["id"])
        seconds = row["active_seconds"]
        stage, stage_detail, determinate = state, "", False
        if state == "queued":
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
        eta = max(0, row["size"] - done) / current if current and determinate else None
        return TransferStatus(
            row["id"],
            row["node_id"],
            row["direction"],
            state,
            done,
            row["size"],
            current,
            average,
            eta,
            row["error"],
            row["retry_at"],
            row["name"],
            row["checkpoint"],
            (row["size"] + row["volume_size"] - 1) // row["volume_size"],
            stage,
            stage_detail,
            determinate,
            row["pause_reason"],
            row["priority"],
            row["id"] in self._auto_resumed,
        )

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

    def command(self, tid: int, action: str) -> None:
        cleanup = None
        with self.catalog.mutation() as db:
            row = self._select(db, tid)
            state = row["state"]
            if row["error"] == "interrupt_unconfirmed":
                raise VaultError("invalid_state", "Reabra a sessão para concluir a interrupção.")
            if action == "queued" and state in ("paused", "retry", "failed"):
                if row["command"] == "cancelled":
                    raise VaultError("invalid_state", "O cancelamento ainda está em reconciliação.")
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
            self._partial(row).unlink(missing_ok=True)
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
            if row["direction"] == "up":
                self._reconcile_publications(row)
                self._stop(tid)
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
            doc = self.remote.find(caption, ignore_progress)
            if doc is None:
                continue
            meta = parse_caption(caption)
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
                    ref = self.remote.check(doc, caption, doc.size)
                    db.execute(
                        "UPDATE meta SET value=? WHERE key=?",
                        (encode(vars(ref)), "send:" + caption),
                    )
                db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))

    def _upload(self, row) -> None:
        tid, node_id, limit = row["id"], row["node_id"], row["volume_size"]
        total_size = row["size"]
        count = (total_size + limit - 1) // limit
        digest = hashlib.sha256()
        volumes = []
        refs = []
        path = Path(row["path"])
        if tid not in self._auto_resumed:
            self._set_stage(tid, "preparing", "Preparando arquivo", False)
        with (
            tempfile.TemporaryDirectory(prefix="vaultgram-volume-") as work,
            os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src,
        ):
            first = os.fstat(src.fileno())
            if not stat.S_ISREG(first.st_mode) or not same_source(first, row["source_signature"]):
                raise VaultError("source_changed", "Origem alterada após o enfileiramento.")
            for index in range(count):
                self._stop(tid)
                size = min(limit, total_size - index * limit)
                with self.catalog.transaction() as db:
                    previous = db.execute(
                        "SELECT * FROM volume WHERE node_id=? AND idx=?", (node_id, index)
                    ).fetchone()
                partial = Path(work) / f"{index:06d}.vol"
                vol_hash = hashlib.sha256()
                confirmed = previous is not None and previous["ref"] is not None
                if not confirmed:
                    self._yield_if_preempted(tid)
                    self._set_stage(
                        tid,
                        "preparing_volume",
                        f"Preparando volume {index + 1} de {count} (SHA-256)",
                        False,
                    )
                with open(os.devnull if confirmed else partial, "wb") as out:
                    remaining = size
                    while remaining:
                        chunk = src.read(min(remaining, CHUNK))
                        if not chunk:
                            raise VaultError("source_changed", "Origem foi truncada.")
                        vol_hash.update(chunk)
                        digest.update(chunk)
                        if not confirmed:
                            out.write(chunk)
                        remaining -= len(chunk)
                        self._stop(tid)
                if not same_source(os.fstat(src.fileno()), row["source_signature"]):
                    raise VaultError("source_changed", "Origem alterada durante a leitura.")
                sha = vol_hash.hexdigest()
                if previous is not None and (size, sha) != (previous["size"], previous["sha256"]):
                    raise VaultError(
                        "source_changed", "Volume de origem diverge da tentativa anterior."
                    )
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
            if src.read(1) or not same_source(os.fstat(src.fileno()), row["source_signature"]):
                raise VaultError("source_changed", "Origem alterada durante o upload.")
        self._stop(tid)
        self._set_stage(tid, "publishing_manifest", "Publicando manifesto", False)
        manifest = json.loads(
            build_manifest(
                node_id, row["name"], total_size, digest.hexdigest(), limit, volumes, refs
            )
        )
        manifest.update(
            parent=row["parent_id"],
            mime=row["mime"],
            created=row["created_at"],
            src_created_ns=row["source_created_at"],
            src_modified_ns=row["source_modified_at"],
        )
        validate_manifest(manifest, self.config.chat_id)
        self.remote.publish(
            "manifest",
            node_id,
            manifest,
            TransferControl(
                ignore_progress, lambda: self._stop(tid), priority=self._td_priority(row)
            ),
        )
        self._set_stage(tid, "updating_catalog", "Atualizando catálogo", False)
        with self.catalog.transaction() as db:
            self._finish(db, tid)
            db.execute(
                "UPDATE node SET state='ready',sha256=?,manifest=?,modified_at=? WHERE id=?",
                (digest.hexdigest(), encode(manifest), time.time_ns(), node_id),
            )
            self.catalog.record(db, "upload", [node_id])

    @staticmethod
    def _check_contained(row) -> None:
        """Downloads de pasta: o caminho intermediário e o pai real permanecem na raiz escolhida."""
        if row["dest_root"] is None:
            return
        root = Path(row["dest_root"])
        dest = Path(row["path"])
        try:
            rel = dest.relative_to(root)
        except ValueError:
            raise VaultError(
                "unsafe_destination", "O destino saiu do diretório escolhido."
            ) from None
        if not rel.parts:
            raise VaultError("unsafe_destination", "O destino saiu do diretório escolhido.")
        current = root
        for part in rel.parts[:-1]:
            current = current / part
            try:
                info = os.lstat(current)
            except OSError:
                raise VaultError(
                    "unsafe_destination", "Diretório de destino ausente ou inválido."
                ) from None
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise VaultError(
                    "unsafe_destination", "O destino contém link simbólico ou não é diretório."
                )
        parent = Path(os.path.realpath(dest.parent))
        if not parent.is_relative_to(os.path.realpath(root)):
            raise VaultError("unsafe_destination", "O destino saiu do diretório escolhido.")

    def _partial(self, row) -> Path:
        dest = Path(row["path"])
        namespace = self.config.namespace
        if self.config.environment == "production":
            namespace = (
                f"production-v{self.config.protocol_version}-{self.config.chat_id}-{namespace}"
            )
        return dest.with_name(f".vaultgram-{namespace}-{row['node_id']}-{row['id']}.part")

    def _download(self, row) -> None:
        tid = row["id"]
        self._check_contained(row)
        if tid not in self._auto_resumed:
            self._set_stage(tid, "reading_manifest", "Consultando manifesto", False)
        manifest = json.loads(row["manifest"])
        validate_manifest(manifest, self.config.chat_id)
        dest = Path(row["path"])
        part = self._partial(row)
        volumes = manifest["volumes"]
        total = hashlib.sha256()
        if dest.is_symlink():
            raise VaultError("destination_exists", "Destino já existe.")
        if dest.exists():
            if not part.is_file() or part.is_symlink() or not os.path.samefile(dest, part):
                raise VaultError("destination_exists", "Destino já existe.")
            if dest.stat().st_size != row["size"] or sha256_file(dest) != manifest["sha256"]:
                raise VaultError(
                    "integrity", "Destino publicado antes da interrupção está corrompido."
                )
            self._publish_download(row, part, dest)
            return
        with (
            tempfile.TemporaryDirectory(prefix="vaultgram-download-") as work,
            os.fdopen(os.open(part, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+b") as out,
        ):
            base, start = 0, 0
            for volume in volumes[: row["checkpoint"]]:
                self._set_stage(
                    tid, "verifying_checkpoint", "Verificando volumes já baixados", False
                )
                if not self._copy_verify(out, None, volume, total, tid):
                    total = hashlib.sha256()
                    out.seek(0)
                    out.truncate()
                    base, start = 0, 0
                    with self.catalog.transaction() as db:
                        db.execute(
                            "UPDATE transfer SET checkpoint=0,bytes_done=0 WHERE id=?", (tid,)
                        )
                    break
                base += volume["size"]
                start += 1
            out.truncate(base)
            for volume in volumes[start:]:
                self._yield_if_preempted(tid)
                idx, size = volume["i"], volume["size"]
                caption = build_caption(row["node_id"], idx, len(volumes), volume["sha256"])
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
                    f"Reconstituindo e verificando volume {idx + 1} de {len(volumes)}",
                    False,
                )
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
            if base != row["size"] or total.hexdigest() != manifest["sha256"]:
                raise VaultError("integrity", "Hash ou tamanho do arquivo remontado divergente.")
            out.flush()
            os.fsync(out.fileno())
        self._set_stage(tid, "finalizing", "Finalizando arquivo", False)
        self._publish_download(row, part, dest)

    def _publish_download(self, row, part: Path, dest: Path) -> None:
        self._check_contained(row)
        # O conteúdo já foi validado. Antes do link, `part` e `dest` são o mesmo inode.
        restore_mtime(part, row["source_modified_at"])
        with self.catalog.transaction() as db:
            self._finish(db, row["id"])
            try:
                os.link(part, dest, follow_symlinks=False)
            except FileExistsError:
                if dest.is_symlink() or not os.path.samefile(dest, part):
                    raise VaultError("destination_exists", "Destino já existe.") from None
            fd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            db.execute("UPDATE node SET opened_at=? WHERE id=?", (time.time_ns(), row["node_id"]))
            self.catalog.record(db, "open", [row["node_id"]])
        try:
            part.unlink(missing_ok=True)
        except OSError:
            # A remoção do segundo link pode ser repetida na reabertura do catálogo.
            pass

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
        return digest.hexdigest() == volume["sha256"]

    def _finish(self, db, tid: int) -> None:
        command = self._select(db, tid)["command"]
        if command:
            raise VaultError(command, "Transferência interrompida pelo usuário.")
        db.execute(
            "UPDATE transfer SET state='done',pause_reason=NULL,priority=0,defer_count=0,"
            "retry_at=0,command=NULL WHERE id=?",
            (tid,),
        )
