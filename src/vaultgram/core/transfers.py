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
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock, RLock

from vaultgram.poc.events import build_caption, parse_caption
from vaultgram.poc.volumes import CHUNK, Volume, build_manifest, sha256_file

from .catalog import Catalog, encode
from .contracts import MessageRef, QueueProgress, TransferControl, TransferStatus, VaultError
from .remote import RemoteStore, ignore_progress, validate_manifest

ACTIVE = ("queued", "running", "paused", "retry")
STOPPING = {"paused": "pausing", "cancelled": "cancelling"}
TRANSFER_ROWS = (
    "SELECT t.*,n.size,n.manifest,n.parent_id,n.name,n.mime,n.created_at "
    "FROM transfer t JOIN node n ON n.id=t.node_id"
)


def signature(st: os.stat_result) -> str:
    return encode([st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns])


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
        self._live: dict[int, tuple[int, float, int, float, float]] = {}
        self._stages: dict[int, tuple[str, str, bool]] = {}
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
                db.execute(
                    "UPDATE transfer SET state=?,command=?,error=NULL,retry_at=0 WHERE id=?",
                    (
                        "retry" if pending else row["command"] or "queued",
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

    def enqueue_upload(self, path: Path, parent_id: str | None, name: str | None) -> int:
        with self.catalog.names(), self.catalog.transaction() as db:
            return self._enqueue_upload(db, path, parent_id, name)

    def _enqueue_upload(self, db, path: Path, parent_id: str | None, name: str | None) -> int:
        st = source_info(path)
        mime = mimetypes.guess_type(str(path))[0]
        node_id = self.catalog.create(
            db, path.name if name is None else name, parent_id, size=st.st_size, mime=mime
        )
        return db.execute(
            "INSERT INTO transfer(node_id,direction,state,path,source_signature,volume_size) "
            "VALUES(?,'up','queued',?,?,?)",
            (node_id, str(path.resolve()), signature(st), self.config.volume_size),
        ).lastrowid

    def enqueue_directory(self, path: Path, parent_id: str | None) -> tuple[str, list[int]]:
        if path.is_symlink() or not path.is_dir():
            raise VaultError("invalid_source", "A origem precisa ser um diretório regular.")
        with self.catalog.names(), self.catalog.transaction() as db:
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
            return root, transfers

    def enqueue_download(self, node_id: str, dest: Path) -> int:
        if dest.exists() or dest.is_symlink():
            raise VaultError("destination_exists", "Destino já existe.")
        try:
            with self.catalog.transaction() as db:
                node = self.catalog.require(db, node_id, visible=True)
                if node["kind"] != "file":
                    raise VaultError("invalid_source", "Selecione um arquivo para baixar.")
                return db.execute(
                    "INSERT INTO transfer(node_id,direction,state,path,volume_size) "
                    "VALUES(?,'down','queued',?,?)",
                    (node_id, str(dest.resolve()), json.loads(node["manifest"])["volume_size"]),
                ).lastrowid
        except sqlite3.IntegrityError:
            raise VaultError("destination_busy", "Destino já está na fila.") from None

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

    def command(self, tid: int, action: str) -> None:
        cleanup = None
        with self.catalog.transaction() as db:
            row = self._select(db, tid)
            state = row["state"]
            if row["error"] == "interrupt_unconfirmed":
                raise VaultError("invalid_state", "Reabra a sessão para concluir a interrupção.")
            if action == "queued" and state in ("paused", "retry", "failed"):
                if row["command"] == "cancelled":
                    raise VaultError("invalid_state", "O cancelamento ainda está em reconciliação.")
                db.execute(
                    "UPDATE transfer SET state='queued',command=NULL,retry_at=0,attempts=0,error=NULL "
                    "WHERE id=?",
                    (tid,),
                )
            elif action in ("paused", "cancelled") and state == "running":
                # Cancelamento prevalece sobre qualquer comando posterior.
                db.execute(
                    "UPDATE transfer SET command=? WHERE id=? AND command IS NOT 'cancelled'",
                    (action, tid),
                )
            elif (action == "cancelled" and state in (*ACTIVE, "failed")) or (
                action == "paused" and state in ("queued", "retry")
            ):
                pending = row["direction"] == "up" and self._has_publication(db, row["node_id"])
                command = "cancelled" if row["command"] == "cancelled" else action
                db.execute(
                    "UPDATE transfer SET state=?,command=?,retry_at=0 WHERE id=?",
                    ("retry" if pending else command, command if pending else None, tid),
                )
                if command == "cancelled" and not pending:
                    cleanup = row
            else:
                raise VaultError("invalid_state", "Comando fora do estado permitido.")
        if cleanup is not None:
            self._clean_cancelled(cleanup)
        self._emit(tid)

    def _clean_cancelled(self, row) -> None:
        if row["direction"] == "down":
            self._partial(row).unlink(missing_ok=True)
        else:
            # O histórico da transferência permanece acessível, mas o nome sai da árvore ativa.
            with self.catalog.transaction() as db:
                db.execute(
                    "UPDATE node SET trashed_at=? WHERE id=? AND state='uploading'",
                    (time.time_ns(), row["node_id"]),
                )

    def _stop(self, tid: int) -> None:
        with self.catalog.transaction() as db:
            command = db.execute("SELECT command FROM transfer WHERE id=?", (tid,)).fetchone()[0]
        if command:
            raise VaultError(command, "Transferência interrompida pelo usuário.")

    def _control(self, tid: int, base: int, size: int) -> TransferControl:
        return TransferControl(
            lambda done, _: self._sample(tid, base + min(size, max(0, done))),
            lambda: self._stop(tid),
        )

    def run_ready(self, stop_requested: Callable[[], bool] | None = None) -> list[TransferStatus]:
        if not self._run_lock.acquire(blocking=False):
            raise VaultError("busy", "Fila em execução.")
        try:
            self._recover_workers()
            with ThreadPoolExecutor(max_workers=self.config.concurrency) as pool:
                executions = [
                    pool.submit(self._worker, stop_requested)
                    for _ in range(self.config.concurrency)
                ]
                ids = sorted(tid for future in executions for tid in future.result())
            return [self.status(tid) for tid in ids]
        finally:
            self._run_lock.release()

    def _worker(self, stop_requested: Callable[[], bool] | None) -> list[int]:
        visited = []
        while stop_requested is None or not stop_requested():
            with self.catalog.transaction() as db:
                now = time.time()
                if self.remote.blocked_until(db) > now:
                    return visited
                job = db.execute(
                    "SELECT id FROM transfer WHERE state IN ('queued','retry') AND retry_at<=? "
                    "ORDER BY id LIMIT 1",
                    (now,),
                ).fetchone()
                if job is None:
                    return visited
                tid = job["id"]
                db.execute(
                    "UPDATE transfer SET state='running',attempts=attempts+1,error=NULL WHERE id=?",
                    (tid,),
                )
                row = self._select(db, tid)
            visited.append(tid)
            self._execute(row)
        return visited

    def _execute(self, row) -> None:
        tid = row["id"]
        started = time.monotonic()
        with self._progress_lock:
            self._live[tid] = row["bytes_done"], started, row["bytes_done"], 0.0, started
            self._stages[tid] = ("preparing", "Preparando transferência", False)
        self._emit(tid)
        try:
            self._run_job(row, started)
        finally:
            with self._progress_lock:
                self._live.pop(tid, None)
                self._stages.pop(tid, None)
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
                state, delay = "failed", 0.0
                unconfirmed = error.code == "interrupt_unconfirmed"
                pending = row["direction"] == "up" and self._has_publication(db, row["node_id"])
                if pending:
                    state, delay = "retry", min(300, 2 ** min(row["attempts"], 8))
                    unconfirmed = True
                    error = VaultError("send_unconfirmed", "Confirmação remota pendente.")
                elif command and not unconfirmed:
                    state = command
                elif error.code == "flood_wait":
                    state, delay = "retry", error.retry_after or 60
                    db.execute("UPDATE transfer SET attempts=attempts-1 WHERE id=?", (tid,))
                elif error.code == "network" and row["attempts"] < self.config.attempts:
                    state, delay = "retry", min(300, 2 ** min(row["attempts"], 9))
                db.execute(
                    "UPDATE transfer SET state=?,error=?,retry_at=?,command=? WHERE id=?",
                    (
                        state,
                        None if command and not unconfirmed else error.code,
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
        self._set_stage(tid, "preparing", "Preparando arquivo", False)
        with (
            tempfile.TemporaryDirectory(prefix="vaultgram-volume-") as work,
            os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src,
        ):
            first = os.fstat(src.fileno())
            if not stat.S_ISREG(first.st_mode) or signature(first) != row["source_signature"]:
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
                if signature(os.fstat(src.fileno())) != row["source_signature"]:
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
                    control = self._control(tid, base, size)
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
                with self.catalog.transaction() as db:
                    db.execute(
                        "UPDATE volume SET ref=? WHERE node_id=? AND idx=?",
                        (encode(vars(ref)), node_id, index),
                    )
                    db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))
                    db.execute(
                        "UPDATE transfer SET checkpoint=?,bytes_done=? WHERE id=?",
                        (index + 1, base + size, tid),
                    )
                volumes.append(Volume(index, size, sha))
                refs.append({"chat": ref.chat_id, "msg": ref.message_id, "uid": ref.unique_id})
            if src.read(1) or signature(os.fstat(src.fileno())) != row["source_signature"]:
                raise VaultError("source_changed", "Origem alterada durante o upload.")
        self._stop(tid)
        self._set_stage(tid, "publishing_manifest", "Publicando manifesto", False)
        manifest = json.loads(
            build_manifest(
                node_id, row["name"], total_size, digest.hexdigest(), limit, volumes, refs
            )
        )
        manifest.update(parent=row["parent_id"], mime=row["mime"], created=row["created_at"])
        validate_manifest(manifest, self.config.chat_id)
        self.remote.publish(
            "manifest", node_id, manifest, TransferControl(ignore_progress, lambda: self._stop(tid))
        )
        self._set_stage(tid, "updating_catalog", "Atualizando catálogo", False)
        with self.catalog.transaction() as db:
            self._finish(db, tid)
            db.execute(
                "UPDATE node SET state='ready',sha256=?,manifest=?,modified_at=? WHERE id=?",
                (digest.hexdigest(), encode(manifest), time.time_ns(), node_id),
            )
            self.catalog.record(db, "upload", [node_id])

    def _partial(self, row) -> Path:
        dest = Path(row["path"])
        return dest.with_name(
            f".vaultgram-{self.config.namespace}-{row['node_id']}-{row['id']}.part"
        )

    def _download(self, row) -> None:
        tid = row["id"]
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
                self._stop(tid)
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
                    self._control(tid, base, size),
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
                        "UPDATE transfer SET checkpoint=?,bytes_done=? WHERE id=?",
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
        db.execute("UPDATE transfer SET state='done',retry_at=0,command=NULL WHERE id=?", (tid,))
