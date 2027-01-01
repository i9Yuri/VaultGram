"""Documentos imutáveis do catálogo e recuperação por snapshot mais journal."""

import hashlib
import json
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from threading import RLock

from vaultgram.local import temporary_work
from vaultgram.poc.events import build_caption, parse_caption

from .catalog import RECORD_FIELDS, Catalog, encode
from .contracts import (
    MAX_VOLUME,
    Config,
    MessageRef,
    OutboxEntry,
    Progress,
    RemoteDocument,
    SyncCheckpoint,
    SyncFence,
    SyncStateSummary,
    TelegramDocument,
    TelegramImportTransport,
    TransferControl,
    Transport,
    VaultError,
)
from .sync_engine import (
    FoldState,
    QuarantineRecord,
    RawConfirmedEvent,
    empty_genesis,
    fold_events,
    fold_state_from_canonical_dict,
    fold_state_from_checkpoint,
    genesis_from_db,
    materialize_projection,
    project_with_outbox,
    record_confirmed_events,
)
from .sync_v2 import (
    decode_canonical_json,
    decode_checkpoint,
    decode_fence,
    encode_canonical,
    encode_checkpoint,
    encode_event,
    encode_fence,
    sha256_hex,
)

MAX_METADATA = 16 << 20
DEFAULT_SETTLE_NS = 120 * 10**9
HEX = re.compile(r"[0-9a-f]{64}")
UUID = re.compile(r"[0-9a-f]{32}")


def ignore_progress(_done: int, _total: int) -> None:
    pass


def valid_instant(value) -> bool:
    return value is None or (type(value) is int and abs(value) < 2**63)


def copy_caption(namespace: str, node_id: str, index: int, key: str) -> str:
    return "VG1 " + encode(
        {"v": 1, "t": "copy", "ns": namespace, "u": node_id, "i": index, "h": key}
    )


def valid_copy_caption(caption: str, cap: dict, namespace: str) -> bool:
    return (
        cap.get("t") == "copy"
        and cap.get("ns") == namespace
        and isinstance(cap.get("u"), str)
        and UUID.fullmatch(cap["u"]) is not None
        and type(cap.get("i")) is int
        and 0 <= cap["i"] < MAX_METADATA
        and isinstance(cap.get("h"), str)
        and HEX.fullmatch(cap["h"]) is not None
        and caption == copy_caption(namespace, cap["u"], cap["i"], cap["h"])
    )


def volume_caption(manifest: dict, index: int) -> str:
    if "import_key" in manifest:
        return copy_caption(manifest["import_ns"], manifest["id"], index, manifest["import_key"])
    return build_caption(
        manifest["id"], index, len(manifest["volumes"]), manifest["volumes"][index]["sha256"]
    )


def validate_manifest(raw: dict, chat_id: int) -> None:
    if not isinstance(raw, dict) or raw.get("v") != 1 or raw.get("type") != "file":
        raise VaultError("integrity", "Versão ou tipo de manifesto inválido.")
    try:
        node_id, size, digest = raw["id"], raw["size"], raw["sha256"]
        limit, volumes = raw["volume_size"], raw["volumes"]
        single = raw.get("storage") == "telegram"
        imported = "import_key" in raw
        if not (
            UUID.fullmatch(node_id)
            and (digest is None if single else HEX.fullmatch(digest))
            and type(size) is int
            and 0 <= size < 2**63
            and type(limit) is int
            and 0 < limit <= MAX_VOLUME
            and isinstance(volumes, list)
            and len(volumes) == (1 if single else (size + limit - 1) // limit)
            and ("storage" not in raw or (single and imported))
            and (
                not imported
                or (
                    HEX.fullmatch(raw["import_key"])
                    and re.fullmatch(r"[a-z0-9_-]{1,40}", raw["import_ns"])
                    and valid_instant(raw.get("telegram_date"))
                    and (raw.get("telegram_date") is None or 0 < raw["telegram_date"] < 2**31)
                )
            )
        ):
            raise ValueError
        ids = set()
        for index, volume in enumerate(volumes):
            if not (
                type(volume["i"]) is int
                and volume["i"] == index
                and type(volume["size"]) is int
                and volume["size"] == (size if single else min(limit, size - index * limit))
                and (volume["sha256"] is None if single else HEX.fullmatch(volume["sha256"]))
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


def validate_file_record(record, manifest: dict, chat_id: int) -> None:
    validate_manifest(manifest, chat_id)
    if any(record[key] != manifest[key] for key in ("id", "size")):
        raise VaultError("integrity", "Arquivo e manifesto divergentes.")
    digest = record["sha256"]
    integrity = dict(record).get("integrity")
    if manifest.get("storage") == "telegram":
        if not (
            (digest is None and integrity == "unknown")
            or (isinstance(digest, str) and HEX.fullmatch(digest) and integrity == "recorded")
        ):
            raise VaultError("integrity", "Estado do SHA-256 importado inválido.")
    elif digest != manifest["sha256"] or integrity not in (None, "known"):
        raise VaultError("integrity", "Hash do arquivo e manifesto divergentes.")


class RemoteStore:
    def __init__(
        self,
        catalog: Catalog,
        transport: Transport,
        config: Config,
        *,
        clock_ns: Callable[[], int] = time.time_ns,
        settle_ns: int = DEFAULT_SETTLE_NS,
    ):
        self.catalog = catalog
        self.transport = transport
        self.config = config
        self.lock = RLock()
        self._clock_ns = clock_ns
        self._settle_ns = settle_ns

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
        return self.call(
            self.transport.send, path, caption, self.publication_control(caption, progress)
        )

    def publication_control(self, caption: str, progress: Progress) -> TransferControl:
        check = progress.check if isinstance(progress, TransferControl) else lambda: None

        def mark():
            check()
            with self.catalog.transaction() as db:
                db.execute(
                    "INSERT OR REPLACE INTO meta VALUES(?,?)",
                    ("flight:" + caption, parse_caption(caption)["u"]),
                )

        def reject():
            with self.catalog.transaction() as db:
                db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))

        return TransferControl(
            progress, check, mark, reject, priority=getattr(progress, "priority", 16)
        )

    def copy(
        self,
        transport: TelegramImportTransport,
        volume: dict,
        caption: str,
        progress: Progress,
        *,
        reconcile: bool = False,
    ) -> MessageRef | None:
        ref = MessageRef(volume["chat"], volume["msg"], volume["uid"])
        marker = "send:" + caption
        with self.catalog.transaction() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (marker,)).fetchone()
            if row is not None and row[0]:
                return MessageRef(**json.loads(row[0]))
            if row is None:
                db.execute("INSERT INTO meta VALUES(?, '')", (marker,))
        doc = self.find(caption, progress) if row is not None else None
        if doc is None:
            if reconcile:
                return None
            control = self.publication_control(caption, progress)
            doc = self.call(
                transport.copy_document, ref, volume["caption"], volume["size"], caption, control
            )
        copied = self.check(doc, caption, volume["size"])
        if copied.unique_id != ref.unique_id or copied == ref:
            raise VaultError("remote_identity", "A cópia não confirmou o documento esperado.")
        with self.catalog.transaction() as db:
            db.execute("UPDATE meta SET value=? WHERE key=?", (encode(vars(copied)), marker))
            db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))
        return copied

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
            with temporary_work(prefix="vaultgram-meta-") as work:
                path = Path(work) / f"{kind}.{key}.json"
                path.write_bytes(raw)
                found = self.send(path, caption, progress)
        ref = self.check(found, caption, len(raw))
        with self.catalog.transaction() as db:
            db.execute("UPDATE meta SET value=? WHERE key=?", (encode(vars(ref)), marker))
            db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))
        return ref

    def _publish_raw(
        self,
        raw: bytes,
        caption: str,
        filename: str,
        progress: Progress = ignore_progress,
        *,
        flight_value: str | None = None,
    ) -> MessageRef:
        if not 0 < len(raw) <= MAX_METADATA:
            raise VaultError("metadata_size", "Documento do catálogo excede o limite.")
        marker = "send:" + caption
        with self.catalog.transaction() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (marker,)).fetchone()
            if row is None:
                db.execute("INSERT INTO meta VALUES(?, '')", (marker,))
            elif row[0]:
                return MessageRef(**json.loads(row[0]))
        found = self.find(caption, progress) if row is not None else None
        if found is None:
            key_val = flight_value if flight_value is not None else parse_caption(caption)["u"]
            with self.catalog.transaction() as db:
                db.execute(
                    "INSERT OR REPLACE INTO meta VALUES(?,?)",
                    ("flight:" + caption, key_val),
                )
            try:
                with temporary_work(prefix="vaultgram-meta-") as work:
                    path = Path(work) / filename
                    path.write_bytes(raw)
                    found = self.send(path, caption, progress)
            except VaultError as exc:
                if exc.code == "send_rejected":
                    with self.catalog.transaction() as db:
                        db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))
                    raise
                raise VaultError(
                    "send_unconfirmed", "Aguardando confirmação remota do envio."
                ) from exc
        ref = self.check(found, caption, len(raw))
        with self.catalog.transaction() as db:
            db.execute("UPDATE meta SET value=? WHERE key=?", (encode(vars(ref)), marker))
            db.execute("DELETE FROM meta WHERE key=?", ("flight:" + caption,))
        return ref

    def is_sync_v2_active(self) -> bool:
        with self.catalog.transaction() as db:
            row = db.execute("SELECT fence_message_id FROM sync_state WHERE id=1").fetchone()
            return row is not None and row["fence_message_id"] is not None

    def _read_raw_metadata(self, doc: RemoteDocument) -> bytes:
        if type(doc.size) is not int or not 0 < doc.size <= MAX_METADATA:
            raise VaultError("integrity", "Documento de catálogo fora dos limites.")
        with temporary_work(prefix="vaultgram-meta-") as work:
            path = Path(work) / "metadata.json"
            self.call(self.transport.download, doc.ref, doc.caption, path, ignore_progress)
            with path.open("rb") as stream:
                raw = stream.read(doc.size + 1)
        if len(raw) != doc.size:
            raise VaultError("integrity", "Tamanho do documento remoto divergente.")
        return raw

    def _scan_remote_v2(self, *, known_v1_msg_ids: set[int] | None = None):
        docs = self.call(lambda: list(self.transport.documents()))
        fences: list[tuple[RemoteDocument, SyncFence, bytes]] = []
        ev_docs: list[RemoteDocument] = []
        ckpt_docs: list[RemoteDocument] = []
        legacy_docs: list[tuple[RemoteDocument, dict]] = []
        for doc in docs:
            cap = parse_caption(doc.caption)
            if not cap or doc.ref.chat_id != self.config.chat_id:
                continue
            if cap.get("ns") != self.config.namespace:
                continue
            kind = cap.get("t")
            if kind == "ev":
                ev_docs.append(doc)
            elif kind == "ckpt":
                ckpt_docs.append(doc)
            elif kind in ("ops", "snapshot"):
                if kind == "ops" and (
                    known_v1_msg_ids is None or doc.ref.message_id not in known_v1_msg_ids
                ):
                    try:
                        raw = self._read_raw_metadata(doc)
                    except VaultError:
                        legacy_docs.append((doc, cap))
                        continue
                    try:
                        parsed = json.loads(raw)
                    except (ValueError, RecursionError):
                        legacy_docs.append((doc, cap))
                        continue
                    if isinstance(parsed, dict) and parsed.get("v") == 2:
                        try:
                            fence = decode_fence(
                                raw, caption=doc.caption, expected_ns=self.config.namespace
                            )
                            fences.append((doc, fence, raw))
                        except VaultError:
                            legacy_docs.append((doc, cap))
                        continue
                legacy_docs.append((doc, cap))
        fences.sort(key=lambda item: item[0].ref.message_id)
        return fences, ev_docs, ckpt_docs, legacy_docs

    def _build_genesis_from_db(self, db: sqlite3.Connection) -> FoldState:
        state = empty_genesis(mode="single", writer=None)
        for row in db.execute("SELECT * FROM node WHERE state='ready' ORDER BY id"):
            manifest_raw = row["manifest"]
            manifest = decode_canonical_json(manifest_raw) if manifest_raw is not None else None
            state.nodes[row["id"]] = {
                "id": row["id"],
                "parent_id": row["parent_id"],
                "kind": row["kind"],
                "name": row["name"],
                "size": row["size"],
                "sha256": row["sha256"],
                "mime": row["mime"],
                "favorite": bool(row["favorite"]),
                "trashed_at": row["trashed_at"],
                "created_at": row["created_at"],
                "modified_at": row["modified_at"],
                "opened_at": row["opened_at"],
                "source_created_at": row["source_created_at"],
                "source_modified_at": row["source_modified_at"],
                "telegram_message_at": row["telegram_message_at"],
                "integrity": row["integrity"],
                "manifest": manifest,
                "rev": "",
                "content_rev": "",
            }
        return state

    def _recover_v1_up_to(
        self, max_seq: int, legacy_docs: Sequence[tuple[RemoteDocument, dict]]
    ) -> None:
        if max_seq <= 0:
            return
        history: dict[str, dict[int, tuple[RemoteDocument, dict]]] = {"snapshot": {}, "ops": {}}
        for doc, cap in legacy_docs:
            kind = cap.get("t")
            if kind not in history:
                continue
            self.check(doc, doc.caption, doc.size)
            sequence, token = cap["u"].split("-", 1)
            seq = int(sequence)
            if seq > max_seq:
                continue
            if seq < 0 or (seq and not UUID.fullmatch(token)) or (not seq and token):
                raise VaultError("integrity", "Sequência do catálogo inválida.")
            previous = history[kind].get(seq)
            if previous and cap != previous[1]:
                raise VaultError("catalog_conflict", "Divergência no histórico remoto.")
            history[kind][seq] = (doc, cap)
        with self.catalog.transaction() as db:
            head = db.execute("SELECT * FROM journal ORDER BY seq DESC LIMIT 1").fetchone()
            has_nodes = (
                db.execute("SELECT 1 FROM node WHERE state='ready' LIMIT 1").fetchone() is not None
            )
        seq, token = (head["seq"], head["token"]) if head else (0, "")
        snapshot = None
        if not has_nodes and not head and history["snapshot"]:
            doc, cap = history["snapshot"][max(history["snapshot"])]
            snapshot = self.read(doc, cap)
            seq, token = snapshot["seq"], snapshot["token"]
            if type(seq) is not int or f"{seq}-{token}" != cap["u"]:
                raise VaultError("integrity", "Snapshot divergente.")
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
        with self.catalog.transaction() as db:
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

    def _enqueue_event_tx(
        self,
        db: sqlite3.Connection,
        ops: Sequence[dict[str, object]],
        *,
        at_ns: int | None = None,
    ) -> OutboxEntry:
        sync_row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
        fence_msg = sync_row["fence_message_id"]
        if fence_msg is None:
            raise VaultError("invalid_state", "Sync v2 não está ativo neste catálogo.")
        if sync_row["read_only_reason"] is not None:
            raise VaultError(
                "read_only", f"Catálogo em modo leitura: {sync_row['read_only_reason']}"
            )
        op_names = {op.get("op") for op in ops if isinstance(op, dict)}
        if "writer" in op_names and "mode" in op_names:
            raise VaultError(
                "invalid_state",
                "Transição de writer deve ocorrer em evento separado antes de mode.",
            )
        device_id = self.catalog.ensure_device_id(db)
        dseq, dprev = self.catalog.next_local_dseq(db)
        base = max(sync_row["last_folded_message_id"], fence_msg)
        op_id = uuid.uuid4().hex
        at = self._clock_ns() if at_ns is None else at_ns
        raw, caption = encode_event(
            {
                "v": 2,
                "t": "ev",
                "ns": self.config.namespace,
                "op_id": op_id,
                "device": device_id,
                "dseq": dseq,
                "dprev": dprev,
                "base": base,
                "at": at,
                "ops": [dict(op) for op in ops],
            },
            chat_id=self.config.chat_id,
        )
        return self.catalog.enqueue_outbox(
            db,
            op_id=op_id,
            body=raw.decode("utf-8"),
            caption=caption,
            expected_dseq=dseq,
            created_at_ns=at,
        )

    def _reproject_local(self) -> FoldState:
        with self.catalog.transaction() as db:
            sync_row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
            fence_msg = sync_row["fence_message_id"] or 1
            canon_row = db.execute(
                "SELECT value FROM meta WHERE key='sync_v2_canonical'"
            ).fetchone()
            if canon_row is not None:
                canonical = fold_state_from_canonical_dict(
                    decode_canonical_json(canon_row[0]),
                    last_folded_message_id=sync_row["last_folded_message_id"],
                )
                for row in db.execute("SELECT device, label FROM sync_device"):
                    canonical.device_labels[row["device"]] = row["label"]
                for row in db.execute(
                    "SELECT op_id, device, dseq FROM sync_event WHERE status='applied' ORDER BY message_id"
                ):
                    canonical.device_op_history[(row["device"], row["dseq"])] = row["op_id"]
                    canonical.consumed_op_ids.add(row["op_id"])
                for row in db.execute("SELECT * FROM sync_quarantine ORDER BY id"):
                    canonical.quarantine.append(
                        QuarantineRecord(
                            message_id=row["message_id"],
                            device=row["device"],
                            dseq=row["dseq"],
                            op_id=row["op_id"],
                            reason=row["reason"],
                            detail=row["detail"],
                            body=row["body"],
                            caption=row["caption"],
                            recorded_at_ns=row["recorded_at_ns"],
                        )
                    )
                canonical.read_only_reason = sync_row["read_only_reason"]
            else:
                canonical = genesis_from_db(db)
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
                for row in db.execute(
                    "SELECT * FROM sync_outbox WHERE state != 'confirmed' ORDER BY dseq"
                )
            ]
            speculative = project_with_outbox(
                canonical,
                pending,
                namespace=self.config.namespace,
                chat_id=self.config.chat_id,
                fence_message_id=fence_msg,
            )
            materialize_projection(db, canonical, speculative)
            return speculative

    def enqueue_sync_event(
        self, ops: Sequence[dict[str, object]], *, at_ns: int | None = None
    ) -> OutboxEntry:
        with self.catalog.transaction() as db:
            entry = self._enqueue_event_tx(db, ops, at_ns=at_ns)
        self._reproject_local()
        return entry

    def migrate_to_sync_v2(self, *, label: str = "Desktop") -> SyncStateSummary:
        with self.lock:
            with self.catalog.transaction() as db:
                self.catalog.require_purge_idle(db)
                sync_row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
                if sync_row["fence_message_id"] is not None:
                    raise VaultError("invalid_state", "Sync v2 já está ativo neste catálogo.")
                if db.execute("SELECT 1 FROM journal WHERE remote_message_id IS NULL").fetchone():
                    raise VaultError(
                        "sync_pending", "Sincronize as alterações v1 pendentes antes de migrar."
                    )
            self._recover(None)
            with self.catalog.transaction() as db:
                genesis = self._build_genesis_from_db(db)
                genesis_hash = genesis.state_hash()
                head = db.execute(
                    "SELECT seq, token FROM journal ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                seq, token = (head["seq"] + 1, head["token"]) if head else (1, "")
                device_id = self.catalog.ensure_device_id(db)
            fence = SyncFence(
                v=2,
                seq=seq,
                prev=token,
                token=uuid.uuid4().hex,
                op="sync_v2_fence",
                device=device_id,
                genesis_hash=genesis_hash,
            )
            raw_fence, cap_fence = encode_fence(fence, self.config.namespace)
            ref = self._publish_raw(raw_fence, cap_fence, f"fence.{fence.seq}.json")
            fence_msg = ref.message_id
            genesis_json = encode_canonical(genesis.to_canonical_dict())
            with self.catalog.transaction() as db:
                db.execute(
                    "UPDATE sync_state SET "
                    "mode='single', writer_device=NULL, fence_message_id=?, fence_seq=?, "
                    "genesis_hash=?, watermark_message_id=MAX(watermark_message_id, ?), "
                    "last_folded_message_id=?, stable_horizon_message_id=0, "
                    "stable_horizon_at_ns=NULL, read_only_reason=NULL WHERE id=1",
                    (fence_msg, fence.seq, genesis_hash, fence_msg, fence_msg),
                )
                db.execute(
                    "INSERT OR REPLACE INTO meta VALUES('sync_v2_genesis', ?)", (genesis_json,)
                )
                db.execute(
                    "INSERT OR REPLACE INTO meta VALUES('sync_v2_canonical', ?)", (genesis_json,)
                )
                # §10.1: hello e writer em eventos separados, mantendo mode='single'.
                self._enqueue_event_tx(db, [{"op": "hello", "label": label}])
                self._enqueue_event_tx(db, [{"op": "writer", "device": device_id}])
            self._publish_outbox()
            self._pull_v2()
            return self.catalog.sync_state()

    def publish_outbox(self) -> int:
        with self.lock:
            return self._publish_outbox()

    def _publish_outbox(self) -> int:
        with self.catalog.transaction() as db:
            sync_row = db.execute("SELECT read_only_reason FROM sync_state WHERE id=1").fetchone()
            if sync_row["read_only_reason"] is not None:
                raise VaultError(
                    "read_only", f"Catálogo em modo leitura: {sync_row['read_only_reason']}"
                )
        published = 0
        while True:
            with self.catalog.transaction() as db:
                row = db.execute(
                    "SELECT * FROM sync_outbox WHERE state != 'confirmed' ORDER BY dseq LIMIT 1"
                ).fetchone()
                if row is None:
                    return published
                db.execute("UPDATE sync_outbox SET state='in_flight' WHERE dseq=?", (row["dseq"],))
                dseq = row["dseq"]
                op_id = row["op_id"]
                body = row["body"]
                caption = row["caption"]
            try:
                ref = self._publish_raw(
                    body.encode("utf-8"),
                    caption,
                    f"ev.{op_id}.json",
                    flight_value=op_id,
                )
            except VaultError as exc:
                with self.catalog.transaction() as db:
                    next_state = (
                        "pending"
                        if exc.code == "send_rejected"
                        else ("uncertain" if exc.code == "send_unconfirmed" else "pending")
                    )
                    db.execute(
                        "UPDATE sync_outbox SET state=? WHERE dseq=?",
                        (next_state, dseq),
                    )
                raise
            with self.catalog.transaction() as db:
                db.execute(
                    "UPDATE sync_outbox SET state='confirmed', message_id=? WHERE dseq=?",
                    (ref.message_id, dseq),
                )
            published += 1

    def pull_v2(self) -> int:
        with self.lock:
            return self._pull_v2()

    def _pull_v2(self) -> int:
        fences, ev_docs, ckpt_docs, legacy_docs = self._scan_remote_v2()
        with self.catalog.transaction() as db:
            sync_row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
            local_fence_msg = sync_row["fence_message_id"]
            local_fence_seq = sync_row["fence_seq"]
            local_genesis_hash = sync_row["genesis_hash"]
            prev_last_folded = sync_row["last_folded_message_id"]
            prev_scan_row = db.execute(
                "SELECT value FROM meta WHERE key='sync_v2_scan_digest'"
            ).fetchone()
            has_quarantine_prev = (
                db.execute("SELECT 1 FROM sync_quarantine LIMIT 1").fetchone() is not None
            )
            has_pending_outbox = (
                db.execute(
                    "SELECT 1 FROM sync_outbox WHERE state != 'confirmed' LIMIT 1"
                ).fetchone()
                is not None
            )
            existing_events: dict[int, RawConfirmedEvent] = {
                row["message_id"]: RawConfirmedEvent(
                    message_id=row["message_id"],
                    caption=row["caption"],
                    body=row["body"],
                )
                for row in db.execute("SELECT message_id, caption, body FROM sync_event")
            }

        extra_quarantine: list[QuarantineRecord] = []
        fence_changed = False
        if fences:
            primary_doc, primary_fence, _ = fences[0]
            fence_msg = primary_doc.ref.message_id
            fence_seq = primary_fence.seq
            fence_hash = primary_fence.genesis_hash
            fence_changed = local_fence_msg is not None and local_fence_msg != fence_msg
            for extra_doc, _, extra_raw in fences[1:]:
                extra_quarantine.append(
                    QuarantineRecord(
                        message_id=extra_doc.ref.message_id,
                        device=None,
                        dseq=None,
                        op_id=None,
                        reason="fence_conflict",
                        detail=f"primary_fence={fence_msg}",
                        body=extra_raw.decode("utf-8", errors="replace"),
                        caption=extra_doc.caption,
                        recorded_at_ns=0,
                    )
                )
            if local_fence_msg is None or fence_changed:
                if local_fence_msg is None or local_genesis_hash != fence_hash:
                    with self.catalog.transaction() as db:
                        head_row = db.execute("SELECT MAX(seq) FROM journal").fetchone()
                        local_max_seq = head_row[0] or 0
                    if local_fence_msg is None or local_max_seq < fence_seq - 1:
                        self._recover_v1_up_to(fence_seq - 1, legacy_docs)
                    with self.catalog.transaction() as db:
                        genesis = self._build_genesis_from_db(db)
                        computed_hash = genesis.state_hash()
                        if computed_hash != fence_hash:
                            raise VaultError(
                                "integrity", "Hash de gênese local diverge da barreira remota."
                            )
                        genesis_json = encode_canonical(genesis.to_canonical_dict())
                        db.execute(
                            "INSERT OR REPLACE INTO meta VALUES('sync_v2_genesis', ?)",
                            (genesis_json,),
                        )
                with self.catalog.transaction() as db:
                    db.execute(
                        "UPDATE sync_state SET "
                        "mode='single', writer_device=NULL, fence_message_id=?, fence_seq=?, "
                        "genesis_hash=?, watermark_message_id=MAX(watermark_message_id, ?), "
                        "last_folded_message_id=? WHERE id=1",
                        (fence_msg, fence_seq, fence_hash, fence_msg, fence_msg),
                    )
                local_fence_msg = fence_msg
                local_fence_seq = fence_seq
                local_genesis_hash = fence_hash
                prev_last_folded = fence_msg
        elif local_fence_msg is None:
            raise VaultError("invalid_state", "Nenhuma barreira sync v2 encontrada.")
        else:
            fence_msg = local_fence_msg
            fence_seq = local_fence_seq or 1
            fence_hash = local_genesis_hash or ""

        for doc, cap in legacy_docs:
            seq_val: int | None = None
            try:
                seq_val = int(cap["u"].split("-", 1)[0])
            except (KeyError, TypeError, ValueError):
                pass
            if doc.ref.message_id > fence_msg or (seq_val is not None and seq_val >= fence_seq):
                try:
                    raw_leg = self._read_raw_metadata(doc)
                    body_text = raw_leg.decode("utf-8", errors="replace")
                except VaultError:
                    body_text = ""
                extra_quarantine.append(
                    QuarantineRecord(
                        message_id=doc.ref.message_id,
                        device=None,
                        dseq=None,
                        op_id=None,
                        reason="legacy_after_fence",
                        detail=f"seq={seq_val}",
                        body=body_text,
                        caption=doc.caption,
                        recorded_at_ns=0,
                    )
                )

        # Baixa eventos remotos ainda não vistos localmente
        new_events_count = 0
        late_arrival = False
        all_events = dict(existing_events)
        remote_op_msgs: dict[str, int] = {}
        for doc in ev_docs:
            mid = doc.ref.message_id
            if mid <= fence_msg:
                continue
            if mid in all_events:
                continue
            raw_body = self._read_raw_metadata(doc)
            all_events[mid] = RawConfirmedEvent(message_id=mid, caption=doc.caption, body=raw_body)
            new_events_count += 1
            if mid <= prev_last_folded:
                late_arrival = True

        # Carrega gênese v1->v2
        with self.catalog.transaction() as db:
            gen_row = db.execute("SELECT value FROM meta WHERE key='sync_v2_genesis'").fetchone()
            genesis_state = (
                fold_state_from_canonical_dict(
                    decode_canonical_json(gen_row[0]), last_folded_message_id=fence_msg
                )
                if gen_row is not None
                else empty_genesis(mode="single", writer=None)
            )
            genesis_state.last_folded_message_id = max(
                genesis_state.last_folded_message_id, fence_msg
            )

        # Valida checkpoints remotos (§9)
        has_checkpoint_mismatch = False
        valid_ckpts: list[tuple[SyncCheckpoint, int, str]] = []
        for doc in ckpt_docs:
            if doc.ref.message_id <= fence_msg:
                continue
            try:
                raw_ckpt = self._read_raw_metadata(doc)
                ckpt = decode_checkpoint(
                    raw_ckpt, caption=doc.caption, expected_ns=self.config.namespace
                )
                if ckpt.fence != fence_msg:
                    raise VaultError("checkpoint_mismatch", "Fence do checkpoint divergente.")
            except VaultError:
                has_checkpoint_mismatch = True
                continue
            valid_ckpts.append((ckpt, doc.ref.message_id, encode_canonical(ckpt.state)))
        valid_ckpts.sort(key=lambda item: item[0].upto, reverse=True)

        accepted_ckpt: (
            tuple[SyncCheckpoint, int, str, FoldState | None, list[RawConfirmedEvent]] | None
        ) = None
        for ckpt, ckpt_msg_id, ckpt_json in valid_ckpts:
            # Sempre verifica contra os eventos locais até ckpt.upto quando disponíveis (§9 / S18).
            events_up_to = [
                ev for mid, ev in sorted(all_events.items()) if fence_msg < mid <= ckpt.upto
            ]
            check_fold: FoldState | None = None
            if events_up_to:
                check_fold = fold_events(
                    events_up_to,
                    namespace=self.config.namespace,
                    chat_id=self.config.chat_id,
                    fence_message_id=fence_msg,
                    genesis=genesis_state,
                )
                if check_fold.state_hash() != ckpt.state_hash:
                    has_checkpoint_mismatch = True
                    continue
            accepted_ckpt = (ckpt, ckpt_msg_id, ckpt_json, check_fold, events_up_to)
            break

        # Seleciona base de dobra e eventos a aplicar
        if accepted_ckpt is not None:
            ckpt, _, _, check_fold, _ = accepted_ckpt
            with self.catalog.transaction() as db:
                base_state = fold_state_from_checkpoint(ckpt, db=db)
            if check_fold is not None:
                base_state.consumed_op_ids.update(check_fold.consumed_op_ids)
                base_state.device_op_history.update(check_fold.device_op_history)
                base_state.device_labels.update(check_fold.device_labels)
                base_state.quarantine.extend(check_fold.quarantine)
                if base_state.read_only_reason is None:
                    base_state.read_only_reason = check_fold.read_only_reason
            folded_input = [ev for mid, ev in sorted(all_events.items()) if mid > ckpt.upto]
        elif (
            not fence_changed
            and not late_arrival
            and prev_last_folded > fence_msg
            and not has_pending_outbox
            and not has_quarantine_prev
        ):
            with self.catalog.transaction() as db:
                canon_row = db.execute(
                    "SELECT value FROM meta WHERE key='sync_v2_canonical'"
                ).fetchone()
                if canon_row is not None:
                    base_state = fold_state_from_canonical_dict(
                        decode_canonical_json(canon_row[0]),
                        last_folded_message_id=prev_last_folded,
                    )
                    for row in db.execute("SELECT device, label FROM sync_device"):
                        base_state.device_labels[row["device"]] = row["label"]
                    for row in db.execute(
                        "SELECT op_id, device, dseq FROM sync_event "
                        "WHERE status='applied' ORDER BY message_id"
                    ):
                        base_state.device_op_history[(row["device"], row["dseq"])] = row["op_id"]
                        base_state.consumed_op_ids.add(row["op_id"])
                    folded_input = [
                        ev for mid, ev in sorted(all_events.items()) if mid > prev_last_folded
                    ]
                else:
                    base_state = genesis_state
                    folded_input = [ev for mid, ev in sorted(all_events.items()) if mid > fence_msg]
        else:
            base_state = genesis_state
            folded_input = [ev for mid, ev in sorted(all_events.items()) if mid > fence_msg]

        canonical = fold_events(
            folded_input,
            namespace=self.config.namespace,
            chat_id=self.config.chat_id,
            fence_message_id=fence_msg,
            genesis=base_state,
        )
        canonical.last_folded_message_id = max(canonical.last_folded_message_id, fence_msg)
        if extra_quarantine:
            canonical.quarantine.extend(extra_quarantine)

        for mid, ev in sorted(all_events.items()):
            try:
                parsed = decode_canonical_json(ev.body)
                oid = parsed.get("op_id")
                if isinstance(oid, str) and oid not in remote_op_msgs:
                    remote_op_msgs[oid] = mid
            except VaultError:
                continue

        # Horizonte estável T_settle (§8.5)
        now_ns = self._clock_ns()
        horizon = canonical.last_folded_message_id
        clean = (
            horizon > fence_msg
            and not late_arrival
            and not has_checkpoint_mismatch
            and not canonical.quarantine
            and canonical.read_only_reason is None
            and all(dev["status"] in ("active", "retired") for dev in canonical.devices.values())
        )
        scan_digest_payload: str | None = None
        stable_msg = 0
        stable_at: int | None = None
        if clean:
            digest = sha256_hex(
                encode_canonical(
                    {"ids": sorted(mid for mid in all_events if fence_msg < mid <= horizon)}
                ).encode("utf-8")
            )
            prev_scan = json.loads(prev_scan_row[0]) if prev_scan_row is not None else None
            if (
                isinstance(prev_scan, dict)
                and prev_scan.get("upto") == horizon
                and prev_scan.get("digest") == digest
                and type(prev_scan.get("at_ns")) is int
            ):
                first_at = prev_scan["at_ns"]
                scan_digest_payload = encode_canonical(
                    {"upto": horizon, "digest": digest, "at_ns": first_at}
                )
                if now_ns - first_at >= self._settle_ns:
                    stable_msg = horizon
                    stable_at = now_ns
            else:
                scan_digest_payload = encode_canonical(
                    {"upto": horizon, "digest": digest, "at_ns": now_ns}
                )

        canonical_json = encode_canonical(canonical.to_canonical_dict())
        with self.catalog.transaction() as db:
            if accepted_ckpt is not None:
                ckpt, ckpt_msg_id, ckpt_json, check_fold, events_up_to = accepted_ckpt
                db.execute(
                    "INSERT OR REPLACE INTO sync_checkpoint("
                    "upto, op_id, device, fence, state_hash, state_json, remote_message_id"
                    ") VALUES(?,?,?,?,?,?,?)",
                    (
                        ckpt.upto,
                        ckpt.op_id,
                        ckpt.device,
                        ckpt.fence,
                        ckpt.state_hash,
                        ckpt_json,
                        ckpt_msg_id,
                    ),
                )
                if check_fold is not None and events_up_to:
                    record_confirmed_events(db, events_up_to, check_fold)
            record_confirmed_events(db, folded_input, canonical)
            for out_row in db.execute(
                "SELECT dseq, op_id, caption FROM sync_outbox WHERE state != 'confirmed'"
            ).fetchall():
                oid = out_row["op_id"]
                if oid in canonical.consumed_op_ids or oid in remote_op_msgs:
                    mid = remote_op_msgs.get(oid)
                    if mid is not None:
                        db.execute(
                            "UPDATE sync_outbox SET state='confirmed', message_id=? WHERE dseq=?",
                            (mid, out_row["dseq"]),
                        )
                        db.execute(
                            "DELETE FROM meta WHERE key=?", ("flight:" + out_row["caption"],)
                        )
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
                for row in db.execute(
                    "SELECT * FROM sync_outbox WHERE state != 'confirmed' ORDER BY dseq"
                )
            ]
            speculative = project_with_outbox(
                canonical,
                pending,
                namespace=self.config.namespace,
                chat_id=self.config.chat_id,
                fence_message_id=fence_msg,
            )
            materialize_projection(db, canonical, speculative)
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES('sync_v2_canonical', ?)", (canonical_json,)
            )
            if scan_digest_payload is not None:
                db.execute(
                    "INSERT OR REPLACE INTO meta VALUES('sync_v2_scan_digest', ?)",
                    (scan_digest_payload,),
                )
            else:
                db.execute("DELETE FROM meta WHERE key='sync_v2_scan_digest'")
            db.execute(
                "UPDATE sync_state SET stable_horizon_message_id=?, stable_horizon_at_ns=? "
                "WHERE id=1",
                (stable_msg, stable_at),
            )
        return new_events_count

    def publish_checkpoint_v2(self) -> MessageRef:
        with self.lock:
            with self.catalog.transaction() as db:
                sync_row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
                fence_msg = sync_row["fence_message_id"]
                stable = sync_row["stable_horizon_message_id"]
                last_folded = sync_row["last_folded_message_id"]
                if fence_msg is None:
                    raise VaultError("invalid_state", "Sync v2 não está ativo neste catálogo.")
                if sync_row["read_only_reason"] is not None:
                    raise VaultError(
                        "read_only", f"Catálogo em modo leitura: {sync_row['read_only_reason']}"
                    )
                if stable <= fence_msg or stable != last_folded:
                    raise VaultError(
                        "unstable_horizon",
                        "Horizonte ainda não atingiu estabilidade (T_settle) para checkpoint.",
                    )
                if db.execute("SELECT 1 FROM sync_quarantine LIMIT 1").fetchone():
                    raise VaultError(
                        "unstable_horizon", "Há itens em quarentena bloqueando checkpoint."
                    )
                if db.execute(
                    "SELECT 1 FROM sync_device WHERE status IN ('quarantined','forked') LIMIT 1"
                ).fetchone():
                    raise VaultError("unstable_horizon", "Há dispositivo em fork ou quarentena.")
                canon_row = db.execute(
                    "SELECT value FROM meta WHERE key='sync_v2_canonical'"
                ).fetchone()
                if canon_row is None:
                    raise VaultError("invalid_state", "Estado canônico indisponível.")
                state_dict = decode_canonical_json(canon_row[0])
                device_id = self.catalog.ensure_device_id(db)
            canonical = fold_state_from_canonical_dict(state_dict, last_folded_message_id=stable)
            ckpt = SyncCheckpoint(
                v=2,
                t="ckpt",
                ns=self.config.namespace,
                op_id=uuid.uuid4().hex,
                device=device_id,
                upto=stable,
                fence=fence_msg,
                state=canonical.to_canonical_dict(),
                state_hash=canonical.state_hash(),
            )
            raw_ckpt, cap_ckpt = encode_checkpoint(ckpt)
            ref = self._publish_raw(
                raw_ckpt, cap_ckpt, f"ckpt.{ckpt.upto}.{ckpt.op_id}.json", flight_value=ckpt.op_id
            )
            with self.catalog.transaction() as db:
                db.execute(
                    "INSERT OR REPLACE INTO sync_checkpoint("
                    "upto, op_id, device, fence, state_hash, state_json, remote_message_id"
                    ") VALUES(?,?,?,?,?,?,?)",
                    (
                        ckpt.upto,
                        ckpt.op_id,
                        ckpt.device,
                        ckpt.fence,
                        ckpt.state_hash,
                        encode_canonical(ckpt.state),
                        ref.message_id,
                    ),
                )
            return ref

    def reconcile(self, *, max_sequence: int | None = None) -> int:
        with self.lock:
            if self.is_sync_v2_active():
                return self._pull_v2()
            with self.catalog.transaction() as db:
                known_v1_msg_ids = {
                    row[0]
                    for row in db.execute(
                        "SELECT remote_message_id FROM journal WHERE remote_message_id IS NOT NULL"
                    )
                }
            fences, _, _, _ = self._scan_remote_v2(known_v1_msg_ids=known_v1_msg_ids)
            if fences:
                return self._pull_v2()
            return self._recover(max_sequence)

    def read(self, doc: RemoteDocument, cap: dict) -> dict:
        self.check(doc, self.caption(cap["t"], cap["u"], cap["h"]), doc.size)
        return self._read_metadata(
            doc.size,
            cap,
            lambda path: self.call(
                self.transport.download, doc.ref, doc.caption, path, ignore_progress
            ),
        )

    def read_import_manifest(
        self, transport: TelegramImportTransport, doc: TelegramDocument, cap: dict
    ) -> dict:
        return self._read_metadata(
            doc.size, cap, lambda path: self.call(transport.read_import_manifest, doc, path)
        )

    @staticmethod
    def _read_metadata(size: int | None, cap: dict, download) -> dict:
        if (
            type(size) is not int
            or not 0 < size <= MAX_METADATA
            or not isinstance(cap.get("h"), str)
            or not HEX.fullmatch(cap["h"])
        ):
            raise VaultError("integrity", "Documento de catálogo fora dos limites.")
        with temporary_work(prefix="vaultgram-meta-") as work:
            path = Path(work) / "metadata.json"
            download(path)
            with path.open("rb") as stream:
                raw = stream.read(size + 1)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != cap["h"]:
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
            for key in ("source_created_at", "source_modified_at", "telegram_message_at"):
                if not valid_instant(record.get(key)):
                    raise VaultError("integrity", "Timestamp original inválido.")
            if record["kind"] == "file":
                manifest = json.loads(record["manifest"])
                validate_file_record(record, manifest, self.config.chat_id)
                if (
                    "import_key" in manifest and manifest["import_ns"] != self.config.namespace
                ) or record.get("telegram_message_at") != manifest.get("telegram_date"):
                    raise VaultError("integrity", "Origem do manifesto importado divergente.")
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
