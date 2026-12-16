"""Documentos imutáveis do catálogo e recuperação por snapshot mais journal."""

import hashlib
import json
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from threading import RLock

from vaultgram.poc.events import parse_caption

from .catalog import OPTIONAL_FIELDS, RECORD_FIELDS, Catalog, encode
from .contracts import (
    MAX_VOLUME,
    Config,
    MessageRef,
    Progress,
    RemoteDocument,
    TransferControl,
    Transport,
    VaultError,
)

MAX_METADATA = 16 << 20
HEX = re.compile(r"[0-9a-f]{64}")
UUID = re.compile(r"[0-9a-f]{32}")


def ignore_progress(_done: int, _total: int) -> None:
    pass


def valid_instant(value) -> bool:
    return value is None or (type(value) is int and abs(value) < 2**63)


def validate_manifest(raw: dict, chat_id: int) -> None:
    if not isinstance(raw, dict) or raw.get("v") != 1 or raw.get("type") != "file":
        raise VaultError("integrity", "Versão ou tipo de manifesto inválido.")
    try:
        node_id, size, digest = raw["id"], raw["size"], raw["sha256"]
        limit, volumes = raw["volume_size"], raw["volumes"]
        if not (
            UUID.fullmatch(node_id)
            and HEX.fullmatch(digest)
            and type(size) is int
            and size >= 0
            and type(limit) is int
            and 0 < limit <= MAX_VOLUME
            and isinstance(volumes, list)
            and len(volumes) == (size + limit - 1) // limit
        ):
            raise ValueError
        ids = set()
        for index, volume in enumerate(volumes):
            if not (
                type(volume["i"]) is int
                and volume["i"] == index
                and type(volume["size"]) is int
                and volume["size"] == min(limit, size - index * limit)
                and HEX.fullmatch(volume["sha256"])
                and type(volume["chat"]) is int
                and volume["chat"] == chat_id
                and type(volume["msg"]) is int
                and volume["msg"] > 0
                and volume["msg"] not in ids
                and isinstance(volume["uid"], str)
                and volume["uid"]
            ):
                raise ValueError
            ids.add(volume["msg"])
        for key in ("src_created_ns", "src_modified_ns"):
            if not valid_instant(raw.get(key)):
                raise ValueError
    except (KeyError, TypeError, ValueError):
        raise VaultError("integrity", "Estrutura do manifesto ou referência inválida.") from None


class RemoteStore:
    def __init__(self, catalog: Catalog, transport: Transport, config: Config):
        self.catalog = catalog
        self.transport = transport
        self.config = config
        self.lock = RLock()

    def blocked_until(self, db) -> float:
        row = db.execute("SELECT value FROM meta WHERE key='flood_until'").fetchone()
        return float(row[0]) if row else 0.0

    def has_catalog(self) -> bool:
        def inspect():
            for doc in self.transport.documents():
                cap = parse_caption(doc.caption)
                if (
                    cap
                    and doc.ref.chat_id == self.config.chat_id
                    and cap.get("ns") == self.config.namespace
                    and cap.get("t") in ("ops", "snapshot")
                    and cap.get("u") != "0-"
                ):
                    return True
            return False

        return self.call(inspect)

    def call(self, fn, *args):
        with self.catalog.transaction() as db:
            until = self.blocked_until(db)
        if (remaining := until - time.time()) > 0:
            raise VaultError(
                "flood_wait", "Aguarde a liberação do transporte.", retry_after=remaining
            )
        try:
            return fn(*args)
        except VaultError as error:
            if error.code == "flood_wait":
                # Já iniciados podem terminar. Nenhum novo volume é iniciado durante o bloqueio.
                with self.catalog.transaction() as db:
                    until = max(self.blocked_until(db), time.time() + (error.retry_after or 60))
                    db.execute("REPLACE INTO meta VALUES('flood_until',?)", (str(until),))
            raise

    def check(self, doc: RemoteDocument, caption: str, size: int) -> MessageRef:
        if (
            doc.ref.chat_id != self.config.chat_id
            or doc.ref.message_id <= 0
            or not doc.ref.unique_id
            or doc.caption != caption
            or doc.size != size
        ):
            raise VaultError("remote_identity", "Identidade do documento remoto divergente.")
        return doc.ref

    def caption(self, kind: str, key: str, digest: str) -> str:
        return "VG1 " + encode(
            {
                "v": self.config.protocol_version,
                "t": kind,
                "ns": self.config.namespace,
                "u": key,
                "h": digest,
            }
        )

    def find(self, caption: str, progress: Progress) -> RemoteDocument | None:
        with self.catalog.transaction() as db:
            uncertain = db.execute(
                "SELECT 1 FROM meta WHERE key=?", ("flight:" + caption,)
            ).fetchone()
        if isinstance(progress, TransferControl):
            progress.check()
        lookup = getattr(self.transport, "find_controlled", None)
        try:
            doc = (
                self.call(lookup, caption, progress)
                if lookup and isinstance(progress, TransferControl)
                else self.call(self.transport.find, caption)
            )
        except VaultError as exc:
            if exc.code == "send_rejected":
                with self.catalog.transaction() as db:
                    db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))
                return None
            if not uncertain or exc.code != "network":
                raise
            doc = None
        if doc is None and uncertain:
            raise VaultError("send_unconfirmed", "Aguardando confirmação remota do envio.")
        return doc

    def send(self, path: Path, caption: str, progress: Progress) -> RemoteDocument:
        check = progress.check if isinstance(progress, TransferControl) else lambda: None

        def mark():
            check()
            with self.catalog.transaction() as db:
                db.execute(
                    "INSERT INTO meta VALUES(?,?)",
                    ("flight:" + caption, parse_caption(caption)["u"]),
                )

        def reject():
            with self.catalog.transaction() as db:
                db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))

        priority = getattr(progress, "priority", 16)
        return self.call(
            self.transport.send,
            path,
            caption,
            TransferControl(progress, check, mark, reject, priority=priority),
        )

    def publish(
        self, kind: str, key: str, payload: dict, progress: Progress = ignore_progress
    ) -> MessageRef:
        raw = encode(payload).encode()
        if len(raw) > MAX_METADATA:
            raise VaultError("metadata_size", "Documento do catálogo excede o limite.")
        digest = hashlib.sha256(raw).hexdigest()
        caption = self.caption(kind, key, digest)
        marker = "send:" + caption
        with self.catalog.transaction() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (marker,)).fetchone()
            if row is None:
                db.execute("INSERT INTO meta VALUES(?, '')", (marker,))
            elif row[0]:
                return MessageRef(**json.loads(row[0]))
        found = self.find(caption, progress) if row is not None else None
        if found is None:
            with tempfile.TemporaryDirectory(prefix="vaultgram-meta-") as work:
                path = Path(work) / f"{kind}.{key}.json"
                path.write_bytes(raw)
                found = self.send(path, caption, progress)
        ref = self.check(found, caption, len(raw))
        with self.catalog.transaction() as db:
            db.execute("UPDATE meta SET value=? WHERE key=?", (encode(vars(ref)), marker))
            db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))
        return ref

    def read(self, doc: RemoteDocument, cap: dict) -> dict:
        if (
            type(doc.size) is not int
            or not 0 < doc.size <= MAX_METADATA
            or not isinstance(cap.get("h"), str)
            or not HEX.fullmatch(cap["h"])
        ):
            raise VaultError("integrity", "Documento de catálogo fora dos limites.")
        self.check(doc, self.caption(cap["t"], cap["u"], cap["h"]), doc.size)
        with tempfile.TemporaryDirectory(prefix="vaultgram-meta-") as work:
            path = Path(work) / "metadata.json"
            self.call(self.transport.download, doc.ref, doc.caption, path, ignore_progress)
            with path.open("rb") as stream:
                raw = stream.read(doc.size + 1)
        if len(raw) != doc.size or hashlib.sha256(raw).hexdigest() != cap["h"]:
            raise VaultError("integrity", "Hash do catálogo remoto divergente.")
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            raise VaultError("integrity", "JSON de catálogo inválido.") from None
        if not isinstance(value, dict) or value.get("v") != 1:
            raise VaultError("integrity", "Versão remota do catálogo não suportada.")
        return value

    def sync(self) -> int:
        with self.lock:
            return self._sync()

    def _sync(self) -> int:
        count = 0
        while True:
            with self.catalog.transaction() as db:
                row = db.execute(
                    "SELECT * FROM journal WHERE remote_message_id IS NULL ORDER BY seq LIMIT 1"
                ).fetchone()
            if row is None:
                return count
            data = {
                "v": 1,
                "seq": row["seq"],
                "prev": row["prev"],
                "token": row["token"],
                "op": row["op"],
                **json.loads(row["payload"]),
            }
            ref = self.publish("ops", f"{row['seq']}-{row['token']}", data)
            with self.catalog.transaction() as db:
                db.execute(
                    "UPDATE journal SET remote_message_id=? WHERE seq=?",
                    (ref.message_id, row["seq"]),
                )
            count += 1

    def snapshot(self) -> MessageRef:
        with self.lock:
            self._sync()
            with self.catalog.transaction() as db:
                if db.execute("SELECT 1 FROM journal WHERE remote_message_id IS NULL").fetchone():
                    raise VaultError("busy", "O catálogo mudou durante o snapshot. Tente de novo.")
                rows = db.execute("SELECT * FROM node WHERE state='ready' ORDER BY id")
                nodes = [{key: row[key] for key in RECORD_FIELDS} for row in rows]
                root = db.execute(
                    "SELECT seq,token FROM journal ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                seq, token = tuple(root) if root else (0, "")
            return self.publish(
                "snapshot", f"{seq}-{token}", {"v": 1, "seq": seq, "token": token, "nodes": nodes}
            )

    def recover(self, *, max_sequence: int | None = None) -> int:
        with self.lock:
            try:
                return self._recover(max_sequence)
            except (KeyError, ValueError, TypeError, OverflowError, RecursionError) as exc:
                raise VaultError("integrity", "Registro de catálogo inválido.") from exc

    def _recover(self, max_sequence: int | None) -> int:
        docs = self.call(lambda: list(self.transport.documents()))
        history = {"snapshot": {}, "ops": {}}
        for doc in docs:
            cap = parse_caption(doc.caption)
            if not cap or cap.get("ns") != self.config.namespace:
                continue
            kind = cap.get("t")
            if kind not in history:
                continue
            self.check(doc, doc.caption, doc.size)
            key = cap["u"]
            sequence, token = key.split("-", 1)
            seq = int(sequence)
            if seq < 0 or (seq and not UUID.fullmatch(token)) or (not seq and token):
                raise VaultError("integrity", "Sequência do catálogo inválida.")
            if max_sequence is not None and seq > max_sequence:
                raise VaultError(
                    "catalog_conflict", "O catálogo remoto avançou durante a exclusão."
                )
            previous = history[kind].get(seq)
            if previous and cap != previous[1]:
                raise VaultError("catalog_conflict", "Divergência no histórico remoto.")
            history[kind][seq] = (doc, cap)

        with self.catalog.transaction() as db:
            head = db.execute("SELECT * FROM journal ORDER BY seq DESC LIMIT 1").fetchone()
            local = list(db.execute("SELECT * FROM journal ORDER BY seq"))
            has_nodes = (
                db.execute("SELECT 1 FROM node WHERE state='ready' LIMIT 1").fetchone() is not None
            )
        seq, token = (head["seq"], head["token"]) if head else (0, "")
        start = seq
        acknowledged = []
        for anchor in local:
            for all_docs in history.values():
                match = all_docs.get(anchor["seq"])
                if match and match[1]["u"] != f"{anchor['seq']}-{anchor['token']}":
                    raise VaultError("catalog_conflict", "Bases local e remota divergentes.")
            match = history["ops"].get(anchor["seq"])
            if match and anchor["op"] != "snapshot":
                raw = {
                    "v": 1,
                    "seq": anchor["seq"],
                    "prev": anchor["prev"],
                    "token": anchor["token"],
                    "op": anchor["op"],
                    **json.loads(anchor["payload"]),
                }
                if match[1]["h"] != hashlib.sha256(encode(raw).encode()).hexdigest():
                    raise VaultError(
                        "catalog_conflict", "Alteração remota com conteúdo divergente."
                    )
                if anchor["remote_message_id"] is None:
                    acknowledged.append((match[0].ref.message_id, anchor["seq"]))

        snapshot = None
        if not has_nodes and not head and history["snapshot"]:
            doc, cap = history["snapshot"][max(history["snapshot"])]
            snapshot = self.read(doc, cap)
            seq, token = snapshot["seq"], snapshot["token"]
            if type(seq) is not int or f"{seq}-{token}" != cap["u"]:
                raise VaultError("integrity", "Snapshot divergente.")
            if seq in history["ops"] and history["ops"][seq][1]["u"] != cap["u"]:
                raise VaultError("catalog_conflict", "Snapshot e journal divergentes.")
            if not seq and snapshot["nodes"]:
                raise VaultError("integrity", "Snapshot inicial contém objetos.")

        replay = []
        for number, (doc, cap) in sorted(history["ops"].items()):
            if number <= seq:
                continue
            op = self.read(doc, cap)
            if (
                type(op["seq"]) is not int
                or op["seq"] != seq + 1
                or op["prev"] != token
                or cap["u"] != f"{op['seq']}-{op['token']}"
            ):
                raise VaultError("catalog_conflict", "Journal remoto descontínuo.")
            replay.append((op, doc.ref.message_id))
            seq, token = op["seq"], op["token"]
        if history["snapshot"] and max(history["snapshot"]) > seq:
            raise VaultError("catalog_conflict", "Snapshot remoto à frente do journal disponível.")

        try:
            with self.catalog.transaction() as db:
                current = db.execute("SELECT COALESCE(MAX(seq),0) FROM journal").fetchone()[0]
                if current != start:
                    raise VaultError("busy", "O catálogo mudou durante a recuperação.")
                db.executemany("UPDATE journal SET remote_message_id=? WHERE seq=?", acknowledged)
                if snapshot and snapshot["seq"]:
                    self._apply(db, snapshot["nodes"], [])
                    db.execute(
                        "INSERT INTO journal VALUES(?,?,'','snapshot','{}',?)",
                        (
                            snapshot["seq"],
                            snapshot["token"],
                            history["snapshot"][snapshot["seq"]][0].ref.message_id,
                        ),
                    )
                for op, message_id in replay:
                    self._apply(db, op["nodes"], op["deleted"])
                    db.execute(
                        "INSERT INTO journal VALUES(?,?,?,?,?,?)",
                        (
                            op["seq"],
                            op["token"],
                            op["prev"],
                            op["op"],
                            encode({"nodes": op["nodes"], "deleted": op["deleted"]}),
                            message_id,
                        ),
                    )
                if snapshot or replay:
                    total = db.execute("SELECT COUNT(*) FROM node").fetchone()[0]
                    rooted = db.execute(
                        "WITH RECURSIVE tree(id) AS (SELECT id FROM node WHERE parent_id IS NULL "
                        "UNION ALL SELECT n.id FROM node n JOIN tree ON n.parent_id=tree.id) "
                        "SELECT COUNT(*) FROM tree"
                    ).fetchone()[0]
                    if (
                        rooted != total
                        or db.execute(
                            "SELECT 1 FROM node n JOIN node p ON n.parent_id=p.id "
                            "WHERE p.kind!='folder' LIMIT 1"
                        ).fetchone()
                    ):
                        raise VaultError("integrity", "Hierarquia remota inválida.")
        except sqlite3.IntegrityError:
            raise VaultError(
                "catalog_conflict", "Objetos remotos violam o catálogo local."
            ) from None
        return seq - start

    def _apply(self, db, nodes: list, deleted: list) -> None:
        ids = set()
        prepared = []  # cópias: os registros originais compõem o journal e não podem mudar
        if not isinstance(nodes, list) or not isinstance(deleted, list):
            raise VaultError("integrity", "Operação remota inválida.")
        for record in nodes:
            node_id = record["id"]
            if (
                node_id in ids
                or not UUID.fullmatch(node_id)
                or record["state"] != "ready"
                or (record["parent_id"] is not None and not UUID.fullmatch(record["parent_id"]))
                or record["kind"] not in {"folder", "file"}
            ):
                raise VaultError("integrity", "Objeto remoto inválido.")
            ids.add(node_id)
            record = dict(record)
            prepared.append(record)
            for key in OPTIONAL_FIELDS:
                if not valid_instant(record.get(key)):
                    raise VaultError("integrity", "Timestamp original inválido.")
            if record["kind"] == "file":
                manifest = json.loads(record["manifest"])
                validate_manifest(manifest, self.config.chat_id)
                if any(record[key] != manifest[key] for key in ("id", "size", "sha256")):
                    raise VaultError("integrity", "Arquivo e manifesto divergentes.")
                # O manifesto guarda os instantes originais: registros sem eles os herdam dele.
                for key, field in (
                    ("src_created_ns", "source_created_at"),
                    ("src_modified_ns", "source_modified_at"),
                ):
                    known, current = manifest.get(key), record.get(field)
                    if known is not None and current is not None and known != current:
                        raise VaultError("integrity", "Timestamp original e manifesto divergentes.")
                    if current is None and known is not None:
                        record[field] = known
        for node_id in deleted:
            if node_id in ids or not UUID.fullmatch(node_id):
                raise VaultError("integrity", "Identificador de exclusão inválido.")
            # Uma importação remota não pode sobrescrever uma transferência local em andamento.
            if db.execute(
                "SELECT 1 FROM transfer WHERE node_id=? AND state IN ('queued','running','paused','retry')",
                (node_id,),
            ).fetchone():
                raise VaultError(
                    "catalog_conflict", "Exclusão remota conflita com transferência local."
                )
            db.execute("DELETE FROM node WHERE id=?", (node_id,))
        for node_id in ids:
            db.execute("UPDATE node SET name_key=? WHERE id=?", ("\0" + node_id, node_id))
        for record in prepared:
            if db.execute(
                "SELECT 1 FROM node WHERE id=? AND state='uploading'", (record["id"],)
            ).fetchone():
                raise VaultError("catalog_conflict", "Objeto remoto conflita com upload local.")
            self.catalog.put(db, record)
