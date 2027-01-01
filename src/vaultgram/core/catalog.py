"""Catálogo transacional e journal local. O SQLite nunca faz chamadas de rede."""

import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, fields
from pathlib import Path

from vaultgram.local import WINDOWS, catalog_file, lock_catalog

from .contracts import Change, Node, OutboxEntry, StorageIdentity, SyncStateSummary, VaultError
from .sync_engine import (
    FoldState,
    RawConfirmedEvent,
    fold_events,
    materialize_projection,
    project_with_outbox,
)
from .sync_v2 import ID_RE
from .sync_v2 import name_key as sync_v2_name_key

MIGRATIONS = (
    """
    CREATE TABLE node(
        id TEXT PRIMARY KEY, parent_id TEXT REFERENCES node(id) DEFERRABLE INITIALLY DEFERRED,
        kind TEXT NOT NULL CHECK(kind IN ('folder','file')), name TEXT NOT NULL,
        name_key TEXT NOT NULL, size INTEGER CHECK(size >= 0), sha256 TEXT, mime TEXT,
        state TEXT NOT NULL CHECK(state IN ('uploading','ready')), manifest TEXT,
        favorite INTEGER NOT NULL DEFAULT 0 CHECK(favorite IN (0,1)), trashed_at INTEGER,
        created_at INTEGER NOT NULL, modified_at INTEGER NOT NULL, opened_at INTEGER
    );
    CREATE UNIQUE INDEX sibling ON node(COALESCE(parent_id,''), name_key) WHERE trashed_at IS NULL;
    CREATE INDEX node_parent ON node(parent_id);
    CREATE VIRTUAL TABLE node_fts USING fts5(name, tokenize='unicode61');
    CREATE TRIGGER node_insert AFTER INSERT ON node BEGIN
        INSERT INTO node_fts(rowid,name) VALUES(new.rowid,new.name);
    END;
    CREATE TRIGGER node_delete AFTER DELETE ON node BEGIN
        DELETE FROM node_fts WHERE rowid=old.rowid;
    END;
    CREATE TRIGGER node_rename AFTER UPDATE OF name ON node BEGIN
        UPDATE node_fts SET name=new.name WHERE rowid=new.rowid;
    END;
    CREATE VIEW visible AS
      WITH RECURSIVE tree(id) AS (
        SELECT id FROM node WHERE parent_id IS NULL AND trashed_at IS NULL
        UNION ALL
        SELECT n.id FROM node n JOIN tree t ON n.parent_id=t.id WHERE n.trashed_at IS NULL
      ) SELECT id FROM tree;
    CREATE TABLE journal(
        seq INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, prev TEXT NOT NULL,
        op TEXT NOT NULL, payload TEXT NOT NULL, remote_message_id INTEGER
    );
    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """,
    """
    CREATE TABLE transfer(
        id INTEGER PRIMARY KEY AUTOINCREMENT, node_id TEXT NOT NULL REFERENCES node(id)
            ON DELETE CASCADE,
        direction TEXT NOT NULL CHECK(direction IN ('up','down')),
        state TEXT NOT NULL CHECK(state IN ('queued','running','paused','retry','failed','done',
                                           'cancelled')),
        path TEXT NOT NULL, source_signature TEXT, volume_size INTEGER NOT NULL,
        checkpoint INTEGER NOT NULL DEFAULT 0, bytes_done INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
        active_seconds REAL NOT NULL DEFAULT 0, error TEXT, command TEXT
    );
    CREATE INDEX transfer_queue ON transfer(state,retry_at,id);
    CREATE UNIQUE INDEX transfer_dest ON transfer(path) WHERE direction='down'
      AND state IN ('queued','running','paused','retry');
    CREATE TABLE volume(
        node_id TEXT NOT NULL REFERENCES node(id) ON DELETE CASCADE,
        idx INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, ref TEXT,
        PRIMARY KEY(node_id,idx)
    );
    """,
    """
    CREATE VIEW orphan_volume AS
      SELECT t.id AS transfer_id, v.node_id, v.idx, v.size, v.sha256, v.ref,
             (n.size + t.volume_size - 1) / t.volume_size AS total_volumes
      FROM volume v
      JOIN node n ON n.id=v.node_id
      JOIN transfer t ON t.node_id=v.node_id
      WHERE t.direction='up' AND t.state='cancelled';
    """,
    """
    ALTER TABLE node ADD COLUMN source_created_at INTEGER;
    ALTER TABLE node ADD COLUMN source_modified_at INTEGER;
    """,
    """
    ALTER TABLE transfer ADD COLUMN dest_root TEXT;
    """,
    """
    ALTER TABLE transfer ADD COLUMN pause_reason TEXT;
    ALTER TABLE transfer ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE transfer ADD COLUMN defer_count INTEGER NOT NULL DEFAULT 0;
    UPDATE transfer SET pause_reason='user' WHERE state='paused' AND pause_reason IS NULL;
    """,
    """
    CREATE TABLE purge_job(
        id INTEGER PRIMARY KEY,
        state TEXT NOT NULL CHECK(state IN ('reserved','tombstone','deleting','done','rejected')),
        plan TEXT NOT NULL,
        tombstone_seq INTEGER REFERENCES journal(seq),
        error_code TEXT, error_message TEXT
    );
    CREATE UNIQUE INDEX purge_single_active ON purge_job((1))
        WHERE state NOT IN ('done','rejected');
    CREATE TABLE purge_volume(
        job_id INTEGER NOT NULL REFERENCES purge_job(id),
        message_id INTEGER NOT NULL CHECK(message_id > 0),
        state TEXT NOT NULL CHECK(state IN ('pending','uncertain','done')),
        PRIMARY KEY(job_id,message_id)
    );
    """,
    """
    ALTER TABLE purge_volume ADD COLUMN server_ack INTEGER NOT NULL DEFAULT 0
        CHECK(server_ack IN (0,1));
    """,
    """
    ALTER TABLE purge_job ADD COLUMN retention_checked_at_ns INTEGER;
    """,
    """
    ALTER TABLE transfer ADD COLUMN upload_fingerprint TEXT;
    ALTER TABLE transfer ADD COLUMN upload_manifest TEXT;
    """,
    """
    ALTER TABLE transfer ADD COLUMN dest_identity TEXT;
    ALTER TABLE transfer ADD COLUMN download_stage TEXT;
    """,
    """
    ALTER TABLE transfer ADD COLUMN telegram_import TEXT;
    ALTER TABLE transfer ADD COLUMN verified_sha256 INTEGER CHECK(verified_sha256 IN (0,1));
    ALTER TABLE node ADD COLUMN telegram_message_at INTEGER;
    ALTER TABLE node ADD COLUMN integrity TEXT CHECK(integrity IN ('unknown','recorded','known'));
    """,
    """
    DROP VIEW IF EXISTS orphan_volume;
    CREATE TABLE transfer_v2(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node_id TEXT NOT NULL CHECK(length(node_id) > 0),
        direction TEXT NOT NULL CHECK(direction IN ('up','down')),
        state TEXT NOT NULL CHECK(state IN ('queued','running','paused','retry','failed','done',
                                           'cancelled')),
        path TEXT NOT NULL, source_signature TEXT, volume_size INTEGER NOT NULL,
        checkpoint INTEGER NOT NULL DEFAULT 0, bytes_done INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
        active_seconds REAL NOT NULL DEFAULT 0, error TEXT, command TEXT,
        dest_root TEXT, pause_reason TEXT,
        priority INTEGER NOT NULL DEFAULT 0, defer_count INTEGER NOT NULL DEFAULT 0,
        upload_fingerprint TEXT, upload_manifest TEXT,
        dest_identity TEXT, download_stage TEXT,
        telegram_import TEXT, verified_sha256 INTEGER CHECK(verified_sha256 IN (0,1))
    );
    INSERT INTO transfer_v2(
        id, node_id, direction, state, path, source_signature, volume_size, checkpoint,
        bytes_done, attempts, retry_at, active_seconds, error, command, dest_root,
        pause_reason, priority, defer_count, upload_fingerprint, upload_manifest,
        dest_identity, download_stage, telegram_import, verified_sha256
    )
    SELECT
        id, node_id, direction, state, path, source_signature, volume_size, checkpoint,
        bytes_done, attempts, retry_at, active_seconds, error, command, dest_root,
        pause_reason, priority, defer_count, upload_fingerprint, upload_manifest,
        dest_identity, download_stage, telegram_import, verified_sha256
    FROM transfer;
    DROP TABLE transfer;
    ALTER TABLE transfer_v2 RENAME TO transfer;
    CREATE INDEX transfer_queue ON transfer(state,retry_at,id);
    CREATE UNIQUE INDEX transfer_dest ON transfer(path) WHERE direction='down'
      AND state IN ('queued','running','paused','retry');
    CREATE INDEX transfer_node ON transfer(node_id);
    CREATE TRIGGER transfer_node_fk_insert BEFORE INSERT ON transfer
    WHEN NOT EXISTS (SELECT 1 FROM node WHERE id = NEW.node_id)
    BEGIN
        SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed');
    END;
    CREATE TRIGGER transfer_node_fk_update BEFORE UPDATE OF node_id ON transfer
    WHEN NOT EXISTS (SELECT 1 FROM node WHERE id = NEW.node_id)
    BEGIN
        SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed');
    END;

    CREATE TABLE volume_v2(
        node_id TEXT NOT NULL CHECK(length(node_id) > 0),
        idx INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, ref TEXT,
        PRIMARY KEY(node_id,idx)
    );
    INSERT INTO volume_v2(node_id, idx, size, sha256, ref)
    SELECT node_id, idx, size, sha256, ref FROM volume;
    DROP TABLE volume;
    ALTER TABLE volume_v2 RENAME TO volume;
    CREATE TRIGGER volume_node_fk_insert BEFORE INSERT ON volume
    WHEN NOT EXISTS (SELECT 1 FROM node WHERE id = NEW.node_id)
    BEGIN
        SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed');
    END;
    CREATE TRIGGER volume_node_fk_update BEFORE UPDATE OF node_id ON volume
    WHEN NOT EXISTS (SELECT 1 FROM node WHERE id = NEW.node_id)
    BEGIN
        SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed');
    END;

    CREATE VIEW orphan_volume AS
      SELECT t.id AS transfer_id, v.node_id, v.idx, v.size, v.sha256, v.ref,
             (n.size + t.volume_size - 1) / t.volume_size AS total_volumes
      FROM volume v
      JOIN node n ON n.id=v.node_id
      JOIN transfer t ON t.node_id=v.node_id
      WHERE t.direction='up' AND t.state='cancelled';

    ALTER TABLE node ADD COLUMN rev TEXT NOT NULL DEFAULT '';
    ALTER TABLE node ADD COLUMN content_rev TEXT NOT NULL DEFAULT '';

    CREATE TABLE sync_state(
        id INTEGER PRIMARY KEY CHECK(id = 1),
        mode TEXT NOT NULL DEFAULT 'single' CHECK(mode IN ('single','multi')),
        writer_device TEXT,
        fence_message_id INTEGER CHECK(fence_message_id IS NULL OR fence_message_id > 0),
        fence_seq INTEGER CHECK(fence_seq IS NULL OR fence_seq > 0),
        genesis_hash TEXT,
        watermark_message_id INTEGER NOT NULL DEFAULT 0 CHECK(watermark_message_id >= 0),
        last_folded_message_id INTEGER NOT NULL DEFAULT 0 CHECK(last_folded_message_id >= 0),
        stable_horizon_message_id INTEGER NOT NULL DEFAULT 0 CHECK(stable_horizon_message_id >= 0),
        stable_horizon_at_ns INTEGER,
        read_only_reason TEXT,
        dseq INTEGER NOT NULL DEFAULT 0 CHECK(dseq >= 0),
        last_local_op_id TEXT NOT NULL DEFAULT ''
    );
    INSERT OR IGNORE INTO sync_state(id) VALUES(1);

    CREATE TABLE sync_event(
        message_id INTEGER PRIMARY KEY CHECK(message_id > 0),
        op_id TEXT NOT NULL,
        device TEXT NOT NULL,
        dseq INTEGER NOT NULL CHECK(dseq >= 1),
        dprev TEXT NOT NULL,
        base INTEGER NOT NULL CHECK(base >= 1),
        at INTEGER NOT NULL,
        body TEXT NOT NULL,
        caption TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'confirmed'
            CHECK(status IN ('confirmed','applied','duplicate','quarantined','invalid'))
    );
    CREATE INDEX sync_event_op_id ON sync_event(op_id);
    CREATE INDEX sync_event_device_dseq ON sync_event(device, dseq);

    CREATE TABLE sync_outbox(
        dseq INTEGER PRIMARY KEY CHECK(dseq >= 1),
        op_id TEXT UNIQUE NOT NULL,
        body TEXT NOT NULL,
        caption TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending'
            CHECK(state IN ('pending','in_flight','uncertain','confirmed')),
        message_id INTEGER CHECK(message_id IS NULL OR message_id > 0),
        created_at_ns INTEGER NOT NULL
    );
    CREATE INDEX sync_outbox_state ON sync_outbox(state, dseq);

    CREATE TABLE sync_device(
        device TEXT PRIMARY KEY,
        label TEXT NOT NULL DEFAULT '',
        hello_msg INTEGER NOT NULL CHECK(hello_msg > 0),
        dseq INTEGER NOT NULL CHECK(dseq >= 1),
        last_op TEXT NOT NULL,
        ack_base INTEGER NOT NULL DEFAULT 0 CHECK(ack_base >= 0),
        status TEXT NOT NULL DEFAULT 'active'
            CHECK(status IN ('active','quarantined','forked','retired'))
    );

    CREATE TABLE sync_quarantine(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id INTEGER NOT NULL CHECK(message_id > 0),
        device TEXT,
        dseq INTEGER,
        op_id TEXT,
        reason TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        body TEXT NOT NULL,
        caption TEXT NOT NULL,
        recorded_at_ns INTEGER NOT NULL
    );
    CREATE UNIQUE INDEX sync_quarantine_msg ON sync_quarantine(message_id, reason);

    CREATE TABLE sync_tombstone(
        node_id TEXT PRIMARY KEY,
        message_id INTEGER NOT NULL CHECK(message_id > 0),
        parent_id TEXT,
        volumes TEXT NOT NULL
    );

    CREATE TABLE sync_conflict(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id INTEGER NOT NULL CHECK(message_id > 0),
        op_index INTEGER NOT NULL CHECK(op_index >= 0),
        code TEXT NOT NULL,
        node_id TEXT,
        detail TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE sync_checkpoint(
        upto INTEGER PRIMARY KEY CHECK(upto > 0),
        op_id TEXT NOT NULL,
        device TEXT NOT NULL,
        fence INTEGER NOT NULL CHECK(fence > 0),
        state_hash TEXT NOT NULL,
        state_json TEXT NOT NULL,
        remote_message_id INTEGER CHECK(remote_message_id IS NULL OR remote_message_id > 0)
    );
    """,
)
NODE_FIELDS = tuple(f.name for f in fields(Node))
RECORD_FIELDS = (*NODE_FIELDS, "manifest")
# Campos acrescentados depois da v1 do journal: ausentes em registros antigos e nunca apagados por eles.
ACCESS_ACTIONS = ("open", "favorite")
OPTIONAL_FIELDS = ("source_created_at", "source_modified_at", "telegram_message_at", "integrity")


def name_key(name: str) -> str:
    return sync_v2_name_key(name)


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def node_from(row: sqlite3.Row) -> Node:
    values = {key: row[key] for key in NODE_FIELDS}
    values["favorite"] = bool(row["favorite"])
    if values["integrity"] is None and values["sha256"]:
        values["integrity"] = "known"
    return Node(**values)


class Catalog:
    def __init__(self, path: Path, *, identity: StorageIdentity | None = None):
        self.path = path.absolute() if WINDOWS else path.resolve()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._file = catalog_file(self.path.with_name(self.path.name + ".lock"))
        try:
            try:
                lock_catalog(self._file)
            except BlockingIOError:
                raise VaultError("busy", "Catálogo em uso.") from None
            fd = catalog_file(self.path)
            os.close(fd)
            self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            if identity is not None:
                self.check_storage_identity(self._db, identity, allow_unbound=True)
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise VaultError("schema_version", "Versão do catálogo não suportada.")
            for index in range(version, len(MIGRATIONS)):
                self._db.executescript(
                    f"BEGIN IMMEDIATE;{MIGRATIONS[index]} PRAGMA user_version={index + 1};COMMIT;"
                )
            with self.transaction() as db:
                if identity is not None:
                    self.check_storage_identity(db, identity, allow_unbound=True)
                    db.execute(
                        "INSERT OR REPLACE INTO meta VALUES('identity',?)",
                        (encode(asdict(identity)),),
                    )
                self.ensure_device_id(db)
        except BaseException:
            if hasattr(self, "_db"):
                self._db.close()
            os.close(self._file)
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        with self._lock:
            self._db.close()
            os.close(self._file)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    @staticmethod
    def check_storage_identity(
        db: sqlite3.Connection, identity: StorageIdentity, *, allow_unbound: bool = False
    ) -> None:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        row = (
            db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()
            if "meta" in tables
            else None
        )
        if row is not None:
            try:
                stored = encode(json.loads(row[0]))
                if stored == encode(asdict(identity)) or (
                    allow_unbound
                    and identity.environment != "production"
                    and stored
                    == encode([identity.environment, identity.chat_id, identity.namespace])
                ):
                    return
            except (ValueError, TypeError, RecursionError):
                pass
            raise VaultError(
                "config", "O catálogo pertence a outro armazenamento ou tem identidade inválida."
            )
        if allow_unbound and (
            identity.environment == "simulation"
            or not any(
                table in tables and db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                for table in ("node", "transfer", "volume", "journal", "purge_job", "meta")
            )
        ):
            return
        raise VaultError("config", "O catálogo não tem identidade de armazenamento comprovada.")

    @staticmethod
    def ensure_device_id(db: sqlite3.Connection) -> str:
        row = db.execute("SELECT value FROM meta WHERE key='device_id'").fetchone()
        if row is not None:
            value = row[0]
            if isinstance(value, str) and ID_RE.fullmatch(value):
                return value
            raise VaultError("integrity", "Identificador device_id local inválido.")
        device_id = uuid.uuid4().hex
        db.execute("INSERT INTO meta(key, value) VALUES('device_id', ?)", (device_id,))
        return device_id

    @property
    def device_id(self) -> str:
        with self.transaction() as db:
            return self.ensure_device_id(db)

    def sync_state(self) -> SyncStateSummary:
        with self.transaction() as db:
            device_id = self.ensure_device_id(db)
            row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
            return SyncStateSummary(
                device_id=device_id,
                mode=row["mode"],
                writer_device=row["writer_device"],
                fence_message_id=row["fence_message_id"],
                fence_seq=row["fence_seq"],
                genesis_hash=row["genesis_hash"],
                watermark_message_id=row["watermark_message_id"],
                last_folded_message_id=row["last_folded_message_id"],
                stable_horizon_message_id=row["stable_horizon_message_id"],
                stable_horizon_at_ns=row["stable_horizon_at_ns"],
                read_only_reason=row["read_only_reason"],
                dseq=row["dseq"],
                last_local_op_id=row["last_local_op_id"],
            )

    @staticmethod
    def next_local_dseq(db: sqlite3.Connection) -> tuple[int, str]:
        row = db.execute("SELECT dseq, last_local_op_id FROM sync_state WHERE id=1").fetchone()
        return row["dseq"] + 1, row["last_local_op_id"]

    @staticmethod
    def enqueue_outbox(
        db: sqlite3.Connection,
        *,
        op_id: str,
        body: str,
        caption: str,
        expected_dseq: int | None = None,
        created_at_ns: int | None = None,
    ) -> OutboxEntry:
        if not isinstance(op_id, str) or not ID_RE.fullmatch(op_id):
            raise VaultError("integrity", "op_id inválido para outbox.")
        if not isinstance(body, str) or not body or not isinstance(caption, str) or not caption:
            raise VaultError("integrity", "Corpo ou legenda inválidos para outbox.")
        row = db.execute("SELECT dseq FROM sync_state WHERE id=1").fetchone()
        next_dseq = row["dseq"] + 1
        if expected_dseq is not None and expected_dseq != next_dseq:
            raise VaultError("integrity", "Sequência local dseq divergente.")
        created = time.time_ns() if created_at_ns is None else created_at_ns
        db.execute(
            "UPDATE sync_state SET dseq=?, last_local_op_id=? WHERE id=1",
            (next_dseq, op_id),
        )
        db.execute(
            "INSERT INTO sync_outbox(dseq, op_id, body, caption, state, message_id, created_at_ns) "
            "VALUES(?, ?, ?, ?, 'pending', NULL, ?)",
            (next_dseq, op_id, body, caption, created),
        )
        return OutboxEntry(
            dseq=next_dseq,
            op_id=op_id,
            body=body,
            caption=caption,
            state="pending",
            message_id=None,
            created_at_ns=created,
        )

    def outbox_entries(self, *, state: str | None = None) -> list[OutboxEntry]:
        with self.transaction() as db:
            if state is None:
                rows = db.execute("SELECT * FROM sync_outbox ORDER BY dseq")
            else:
                rows = db.execute(
                    "SELECT * FROM sync_outbox WHERE state=? ORDER BY dseq",
                    (state,),
                )
            return [
                OutboxEntry(
                    dseq=row["dseq"],
                    op_id=row["op_id"],
                    body=row["body"],
                    caption=row["caption"],
                    state=row["state"],
                    message_id=row["message_id"],
                    created_at_ns=row["created_at_ns"],
                )
                for row in rows
            ]

    def apply_sync_projection(
        self,
        canonical: FoldState,
        *,
        namespace: str,
        chat_id: int,
        fence_message_id: int = 1,
    ) -> FoldState:
        """Recalcula e materializa atomicamente a projeção especulativa com a outbox pendente."""
        with self.transaction() as db:
            rows = db.execute(
                "SELECT * FROM sync_outbox WHERE state != 'confirmed' ORDER BY dseq"
            ).fetchall()
            pending = [
                OutboxEntry(
                    dseq=row["dseq"],
                    op_id=row["op_id"],
                    body=row["body"],
                    caption=row["caption"],
                    state=row["state"],
                    message_id=row["message_id"],
                    created_at_ns=row["created_at_ns"],
                )
                for row in rows
            ]
            speculative = project_with_outbox(
                canonical,
                pending,
                namespace=namespace,
                chat_id=chat_id,
                fence_message_id=fence_message_id,
            )
            materialize_projection(db, canonical, speculative)
            return speculative

    def fold_and_materialize(
        self,
        events: Sequence[RawConfirmedEvent],
        *,
        namespace: str,
        chat_id: int,
        fence_message_id: int = 1,
        genesis: FoldState | None = None,
    ) -> tuple[FoldState, FoldState]:
        """Dobra o log confirmado e materializa a projeção especulativa no SQLite."""
        canonical = fold_events(
            events,
            namespace=namespace,
            chat_id=chat_id,
            fence_message_id=fence_message_id,
            genesis=genesis,
        )
        speculative = self.apply_sync_projection(
            canonical,
            namespace=namespace,
            chat_id=chat_id,
            fence_message_id=fence_message_id,
        )
        return canonical, speculative

    @staticmethod
    def purge_pending(db: sqlite3.Connection) -> bool:
        return (
            db.execute("SELECT 1 FROM purge_job WHERE state NOT IN ('done','rejected')").fetchone()
            is not None
        )

    @classmethod
    def require_purge_idle(cls, db: sqlite3.Connection) -> None:
        if cls.purge_pending(db):
            raise VaultError(
                "purge_pending", "Conclua o lote pendente antes de excluir ou recuperar itens."
            )

    @staticmethod
    def require_purge_tombstone(db: sqlite3.Connection) -> None:
        if db.execute("SELECT 1 FROM purge_job WHERE state IN ('reserved','tombstone')").fetchone():
            raise VaultError(
                "purge_pending", "Aguarde a confirmação da exclusão no catálogo remoto."
            )

    @contextmanager
    def mutation(self) -> Iterator[sqlite3.Connection]:
        with self.transaction() as db:
            self.require_purge_tombstone(db)
            yield db

    @staticmethod
    def require(db: sqlite3.Connection, node_id: str, *, visible: bool = False) -> sqlite3.Row:
        query = "SELECT * FROM node WHERE id=?"
        if visible:
            query += " AND id IN (SELECT id FROM visible) AND state='ready'"
        row = db.execute(query, (node_id,)).fetchone()
        if row is None:
            raise VaultError("not_found", "Objeto não encontrado.")
        return row

    @classmethod
    def require_parent(cls, db: sqlite3.Connection, parent_id: str | None) -> None:
        if parent_id is not None and cls.require(db, parent_id, visible=True)["kind"] != "folder":
            raise VaultError("invalid_parent", "O destino precisa ser uma pasta ativa.")

    @staticmethod
    def put(db: sqlite3.Connection, record: dict) -> None:
        keys = (*RECORD_FIELDS, "name_key")
        values = [
            record.get(key) if key in OPTIONAL_FIELDS else record[key] for key in RECORD_FIELDS
        ]
        values.append(name_key(record["name"]))
        columns = ",".join(keys)
        placeholders = ",".join("?" for _ in keys)
        updates = ",".join(
            f"{key}=COALESCE(excluded.{key},node.{key})"
            if key in OPTIONAL_FIELDS
            else f"{key}=excluded.{key}"
            for key in keys
            if key != "id"
        )
        db.execute(
            f"INSERT INTO node({columns}) VALUES({placeholders}) "
            f"ON CONFLICT(id) DO UPDATE SET {updates}",
            values,
        )

    @classmethod
    def create(
        cls,
        db: sqlite3.Connection,
        name: str,
        parent_id: str | None,
        *,
        size: int | None = None,
        mime: str | None = None,
        source_created_at: int | None = None,
        source_modified_at: int | None = None,
    ) -> str:
        cls.require_parent(db, parent_id)
        now = time.time_ns()
        node_id = uuid.uuid4().hex
        file = size is not None
        node = Node(
            node_id,
            parent_id,
            "file" if file else "folder",
            name,
            size,
            None,
            mime,
            "uploading" if file else "ready",
            False,
            None,
            now,
            now,
            None,
            source_created_at,
            source_modified_at,
        )
        cls.put(db, {**asdict(node), "manifest": None})
        return node_id

    @classmethod
    def record(cls, db: sqlite3.Connection, op: str, ids: Sequence[str], deleted=()) -> None:
        rows = [cls.require(db, node_id) for node_id in dict.fromkeys(ids)]
        payload = encode(
            {
                "nodes": [{key: row[key] for key in RECORD_FIELDS} for row in rows],
                "deleted": list(deleted),
            }
        )
        head = db.execute("SELECT seq,token FROM journal ORDER BY seq DESC LIMIT 1").fetchone()
        db.execute(
            "INSERT INTO journal(seq,token,prev,op,payload) VALUES(?,?,?,?,?)",
            (
                head["seq"] + 1 if head else 1,
                uuid.uuid4().hex,
                head["token"] if head else "",
                op,
                payload,
            ),
        )

    @contextmanager
    def names(self):
        try:
            yield
        except sqlite3.IntegrityError as exc:
            if "sibling" not in str(exc):
                raise
            raise VaultError("name_conflict", "Nome em conflito na pasta.") from None

    def mkdir(self, name: str, parent_id: str | None = None) -> str:
        with self.names(), self.mutation() as db:
            node_id = self.create(db, name, parent_id)
            self.record(db, "mkdir", [node_id])
            return node_id

    def get(self, node_id: str) -> Node:
        with self.transaction() as db:
            return node_from(self.require(db, node_id))

    def _query(self, sql: str, args: tuple = ()) -> list[Node]:
        with self.transaction() as db:
            return [node_from(row) for row in db.execute(sql, args)]

    def list(self, parent_id: str | None = None) -> list[Node]:
        with self.transaction() as db:
            self.require_parent(db, parent_id)
            return [
                node_from(row)
                for row in db.execute(
                    "SELECT * FROM node WHERE parent_id IS ? AND trashed_at IS NULL "
                    "AND state='ready' ORDER BY kind DESC,name_key,id",
                    (parent_id,),
                )
            ]

    def search(self, text: str, limit: int = 100) -> list[Node]:
        words = re.findall(r"[^\W_]+", unicodedata.normalize("NFC", text), re.UNICODE)
        if not words:
            return []
        query = " AND ".join(f'"{word}"*' for word in words)
        return self._query(
            "SELECT n.* FROM node_fts f JOIN node n ON f.rowid=n.rowid "
            "WHERE node_fts MATCH ? AND n.state='ready' AND n.id IN (SELECT id FROM visible) "
            "ORDER BY rank,n.name_key,n.id LIMIT ?",
            (query, min(max(limit, 0), 1000)),
        )

    def favorites(self) -> list[Node]:
        return self._query(
            "SELECT * FROM node WHERE favorite=1 AND state='ready' "
            "AND id IN (SELECT id FROM visible) ORDER BY name_key,id"
        )

    def recents(self, limit: int = 50) -> list[Node]:
        return self._query(
            "SELECT * FROM node WHERE opened_at IS NOT NULL AND state='ready' "
            "AND id IN (SELECT id FROM visible) ORDER BY opened_at DESC,id LIMIT ?",
            (min(max(limit, 0), 1000),),
        )

    def trash(self) -> list[Node]:
        return self._query(
            "SELECT * FROM node WHERE trashed_at IS NOT NULL AND state='ready' "
            "AND (parent_id IS NULL OR parent_id IN (SELECT id FROM visible)) "
            "ORDER BY trashed_at DESC,id"
        )

    @staticmethod
    def subtree(db: sqlite3.Connection, node_id: str) -> list[str]:
        return [
            row[0]
            for row in db.execute(
                "WITH RECURSIVE tree(id) AS (SELECT ? UNION ALL "
                "SELECT n.id FROM node n JOIN tree ON n.parent_id=tree.id) SELECT id FROM tree",
                (node_id,),
            )
        ]

    def change(self, changes: Sequence[Change]) -> None:
        if not changes:
            return
        with self.names(), self.mutation() as db:
            for change in changes:
                self._change(db, change)
            self.record(db, "batch", [change.node_id for change in changes])

    def _change(self, db: sqlite3.Connection, change: Change) -> None:
        action, value = change.action, change.value
        row = self.require(db, change.node_id, visible=action != "restore")
        now = time.time_ns()
        if action == "rename":
            update = {"name": value, "name_key": name_key(value)}
        elif action == "move":
            self.require_parent(db, value)
            if value is not None and value in self.subtree(db, change.node_id):
                raise VaultError("cycle", "Mover o objeto criaria um ciclo.")
            update = {"parent_id": value}
        elif action == "trash":
            update = {"trashed_at": now}
        elif action == "restore":
            if row["trashed_at"] is None or row["state"] != "ready":
                raise VaultError("invalid_state", "Objeto fora da lixeira.")
            self.require_parent(db, row["parent_id"])
            update = {"trashed_at": None}
        elif action == "favorite" and type(value) is bool:
            update = {"favorite": value}
        elif action == "open":
            update = {"opened_at": now}
        else:
            raise VaultError("invalid_change", "Alteração inválida.")
        assignments = ",".join(f"{key}=?" for key in update)
        values = [*update.values()]
        if action not in ACCESS_ACTIONS:  # abrir e favoritar não alteram o objeto
            assignments += ",modified_at=?"
            values.append(now)
        db.execute(f"UPDATE node SET {assignments} WHERE id=?", (*values, change.node_id))

    def purge(self, node_id: str, *, confirm: bool = False) -> None:
        if confirm is not True:
            raise VaultError("confirmation_required", "Exclusão exige confirmação explícita.")
        with self.transaction() as db:
            self.require_purge_idle(db)
            row = self.require(db, node_id)
            if row["trashed_at"] is None or row["state"] != "ready":
                raise VaultError("invalid_state", "Exclusão exige um objeto na lixeira.")
            ids = self.subtree(db, node_id)
            for item in ids:
                active = db.execute(
                    "SELECT 1 FROM transfer WHERE node_id=? "
                    "AND state IN ('queued','running','paused','retry')",
                    (item,),
                ).fetchone()
                if active:
                    raise VaultError("busy", "Há transferências ativas na lixeira.")
            self.record(db, "purge", [], ids)
            db.executemany("DELETE FROM node WHERE id=?", ((item,) for item in reversed(ids)))
