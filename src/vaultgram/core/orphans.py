"""Inventário local de volumes, sem consulta ou mutação remota."""

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from vaultgram.local import temporary_work
from vaultgram.poc.events import build_caption, parse_caption

from .contracts import MAX_VOLUME, Config, MessageRef, VaultError
from .purge import (
    PurgeBlocker,
    PurgeVolume,
    _node_manifest,
    _publication_protection,
    _require_storage_identity,
    _stored_ref,
)
from .remote import HEX, UUID, RemoteStore, valid_copy_caption, validate_manifest
from .transfers import ACTIVE

Category = Literal["used", "recoverable", "discardable", "uncertain"]


@dataclass(frozen=True)
class OrphanVolume:
    message_id: int | None
    ref: MessageRef | None
    size: int | None
    node_ids: tuple[str, ...]
    reason: str
    proof: PurgeVolume | None = None
    index: int | None = None


@dataclass(frozen=True)
class OrphanGroup:
    volumes: tuple[OrphanVolume, ...] = ()

    @property
    def logical_size(self) -> int:
        return sum((item.size or 0) for item in self.volumes if item.message_id is not None)


@dataclass(frozen=True)
class OrphanPlan:
    chat_id: int
    namespace: str
    used: OrphanGroup
    recoverable: OrphanGroup
    discardable: OrphanGroup
    uncertain: OrphanGroup
    issues: tuple[PurgeBlocker, ...]


@dataclass
class _Evidence:
    identities: set[tuple[MessageRef, int, str | None]] = field(default_factory=set)
    owners: set[str] = field(default_factory=set)
    checkpoints: list[tuple[str, int]] = field(default_factory=list)
    claims: set[str] = field(default_factory=set)

    def add(self, ref: MessageRef, size: int, digest: str | None, owner: str, source: str) -> None:
        self.identities.add((ref, size, digest))
        self.owners.add(owner)
        self.claims.add(source)


def _manifest_claims(record, source, chat_id, inventory, issues):
    owner = record["id"]
    try:
        if record["manifest"] is None and record["state"] == "uploading":
            return
        raw = _node_manifest(record, chat_id)
    except (KeyError, TypeError, ValueError, VaultError, RecursionError):
        issues.add(PurgeBlocker("invalid_manifest", owner))
        return
    for volume in raw["volumes"]:
        ref = MessageRef(chat_id, volume["msg"], volume["uid"])
        inventory[ref.message_id].add(ref, volume["size"], volume["sha256"], owner, source)


def _journal_claims(db, chat_id, inventory, issues):
    sequence, token = 0, ""
    for row in db.execute("SELECT * FROM journal ORDER BY seq"):
        if row["op"] == "snapshot":
            issues.add(PurgeBlocker("snapshot_history_incomplete"))
            sequence, token = row["seq"], row["token"]
            continue
        if (
            row["seq"] != sequence + 1
            or row["prev"] != token
            or not isinstance(row["token"], str)
            or not UUID.fullmatch(row["token"])
        ):
            issues.add(PurgeBlocker("invalid_journal_history"))
        sequence, token = row["seq"], row["token"]
        try:
            payload = json.loads(row["payload"])
            records, deleted = payload["nodes"], payload["deleted"]
            if (
                not isinstance(records, list)
                or not isinstance(deleted, list)
                or any(not isinstance(item, str) or not UUID.fullmatch(item) for item in deleted)
            ):
                raise ValueError
            for node in records:
                if (
                    not isinstance(node["id"], str)
                    or not UUID.fullmatch(node["id"])
                    or node["kind"] not in {"file", "folder"}
                    or node["state"] != "ready"
                ):
                    raise ValueError
                if node["kind"] == "file":
                    _manifest_claims(node, "journal", chat_id, inventory, issues)
        except (KeyError, TypeError, ValueError, RecursionError):
            issues.add(PurgeBlocker("invalid_journal_history"))


def _purge_claims(db, config, inventory, issues, *, exclude_job):
    for job in db.execute("SELECT id,plan FROM purge_job WHERE state!='rejected'"):
        if job["id"] == exclude_job:
            continue
        try:
            plan = json.loads(job["plan"])
            if (plan["chat_id"], plan["namespace"]) != (config.chat_id, config.namespace):
                raise ValueError
            states = dict(
                db.execute(
                    "SELECT message_id,state FROM purge_volume WHERE job_id=?", (job["id"],)
                ).fetchall()
            )
            if not isinstance(plan["candidates"], list) or not isinstance(plan["node_ids"], list):
                raise TypeError
            owners = set(plan["node_ids"])
            if any(not UUID.fullmatch(owner) for owner in owners):
                raise ValueError
            claims = {}
            for item in plan["candidates"]:
                ref = _stored_ref(json.dumps(item["ref"]), config.chat_id)
                cap = parse_caption(item["caption"]) or {}
                owner, index, count, digest = cap["u"], cap["i"], cap["n"], cap["h"]
                size = item["size"]
                if (
                    not UUID.fullmatch(owner)
                    or owner not in owners
                    or type(index) is not int
                    or type(count) is not int
                    or not 0 <= index < count
                    or not HEX.fullmatch(digest)
                    or digest != item["sha256"]
                    or item["caption"] != build_caption(owner, index, count, digest)
                    or type(size) is not int
                    or not 0 < size <= MAX_VOLUME
                    or ref.message_id in claims
                ):
                    raise ValueError
                source = "purge"
                if states[ref.message_id] == "done":
                    source = (
                        "orphan_absence" if plan.get("kind") == "orphans" else "confirmed_absence"
                    )
                claims[ref.message_id] = (ref, size, digest, owner, source)
            if claims.keys() != states.keys():
                raise ValueError
            for message_id, claim in claims.items():
                inventory[message_id].add(*claim)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            issues.add(PurgeBlocker("invalid_purge_checkpoint"))


def _valid_v2_caption_key(kind: str, key: object) -> bool:
    if not isinstance(key, str):
        return False
    if kind == "ev":
        return UUID.fullmatch(key) is not None
    if kind == "ckpt":
        parts = key.split("-", 1)
        return (
            len(parts) == 2
            and parts[0].isdigit()
            and int(parts[0]) > 0
            and UUID.fullmatch(parts[1]) is not None
        )
    return False


def _publications(db, config, nodes, issues):
    protected, uncertain = _publication_protection(db, config, nodes, issues)
    published = set()
    for (key,) in db.execute("SELECT key FROM meta WHERE key GLOB 'send:*' AND value!=''"):
        try:
            caption = key[5:]
            cap = parse_caption(caption) or {}
            if valid_copy_caption(caption, cap, config.namespace):
                continue
            kind = cap.get("t")
            if (
                cap.get("ns") != config.namespace
                or kind not in ("manifest", "ops", "snapshot", "storage", "ev", "ckpt")
                or not HEX.fullmatch(cap["h"])
            ):
                raise ValueError
            if kind == "manifest":
                if not UUID.fullmatch(cap["u"]):
                    raise ValueError
                published.add(cap["u"])
            elif kind in ("ev", "ckpt") and not _valid_v2_caption_key(kind, cap.get("u")):
                raise ValueError
        except (KeyError, TypeError, ValueError, RecursionError):
            issues.add(PurgeBlocker("invalid_publication_reference"))
    return protected, uncertain, published


def _claim_manifest_dict(manifest, owner, source, chat_id, inventory, issues):
    if not isinstance(manifest, dict):
        return
    try:
        validate_manifest(manifest, chat_id)
    except (KeyError, TypeError, ValueError, VaultError, RecursionError):
        issues.add(PurgeBlocker("invalid_manifest", owner))
        return
    for volume in manifest["volumes"]:
        ref = MessageRef(chat_id, volume["msg"], volume["uid"])
        inventory[ref.message_id].add(ref, volume["size"], volume["sha256"], owner, source)


def _claim_v2_event_body(body, source, chat_id, inventory, issues):
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return
    if not isinstance(parsed, dict):
        return
    ops = parsed.get("ops")
    if isinstance(ops, list):
        for op in ops:
            if not isinstance(op, dict):
                continue
            if op.get("op") in {"put_file", "set_content"} and isinstance(op.get("manifest"), dict):
                owner = (
                    op.get("node")
                    if isinstance(op.get("node"), str)
                    else op["manifest"].get("id", "unknown")
                )
                _claim_manifest_dict(op["manifest"], owner, source, chat_id, inventory, issues)
    nodes = parsed.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, dict) or node.get("kind") != "file":
                continue
            raw_manifest = node.get("manifest")
            manifest = (
                raw_manifest
                if isinstance(raw_manifest, dict)
                else (json.loads(raw_manifest) if isinstance(raw_manifest, str) else None)
            )
            owner = node.get("id") if isinstance(node.get("id"), str) else "unknown"
            _claim_manifest_dict(manifest, owner, source, chat_id, inventory, issues)


def _sync_v2_claims(db, config, inventory, protected, issues) -> bool:
    """Protege referências compartilhadas v2 e aplica travas D1-D6 quando sync v2 estiver ativo."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if "sync_state" not in tables:
        return False

    sync_row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
    v2_active = sync_row is not None and (
        sync_row["fence_message_id"] is not None or sync_row["mode"] == "multi"
    )
    uncertain_v2 = sync_row is not None and sync_row["read_only_reason"] is not None

    for table in (
        "sync_outbox",
        "sync_quarantine",
        "sync_checkpoint",
        "sync_event",
        "sync_tombstone",
    ):
        if table in tables and db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None:
            v2_active = True

    if "sync_outbox" in tables:
        for row in db.execute("SELECT body, state FROM sync_outbox"):
            if row["state"] in ("in_flight", "uncertain"):
                uncertain_v2 = True
            _claim_v2_event_body(row["body"], "sync_outbox", config.chat_id, inventory, issues)

    if "sync_quarantine" in tables:
        for row in db.execute("SELECT body FROM sync_quarantine"):
            uncertain_v2 = True
            _claim_v2_event_body(row["body"], "sync_quarantine", config.chat_id, inventory, issues)

    if "sync_event" in tables:
        for row in db.execute("SELECT body FROM sync_event"):
            _claim_v2_event_body(row["body"], "sync_event", config.chat_id, inventory, issues)

    if "sync_checkpoint" in tables:
        for row in db.execute("SELECT state_json FROM sync_checkpoint"):
            try:
                state = json.loads(row["state_json"])
            except (TypeError, ValueError, RecursionError):
                uncertain_v2 = True
                continue
            if not isinstance(state, dict):
                uncertain_v2 = True
                continue
            nodes = state.get("nodes")
            if isinstance(nodes, list):
                for node in nodes:
                    if not isinstance(node, dict) or node.get("kind") != "file":
                        continue
                    owner = node.get("id") if isinstance(node.get("id"), str) else "unknown"
                    _claim_manifest_dict(
                        node.get("manifest"),
                        owner,
                        "sync_checkpoint",
                        config.chat_id,
                        inventory,
                        issues,
                    )

    if "sync_tombstone" in tables:
        for row in db.execute("SELECT message_id, volumes FROM sync_tombstone"):
            if type(row["message_id"]) is int and row["message_id"] > 0:
                protected.add(row["message_id"])
            try:
                vols = json.loads(row["volumes"])
                if isinstance(vols, list):
                    for mid in vols:
                        if type(mid) is int and mid > 0:
                            protected.add(mid)
            except (TypeError, ValueError, RecursionError):
                uncertain_v2 = True

    if (
        "sync_device" in tables
        and db.execute(
            "SELECT 1 FROM sync_device WHERE status IN ('quarantined','forked') LIMIT 1"
        ).fetchone()
    ):
        uncertain_v2 = True

    if v2_active:
        issues.add(PurgeBlocker("sync_v2_gc_disabled"))
    if uncertain_v2:
        issues.add(PurgeBlocker("sync_v2_uncertain"))
    return v2_active


def _checkpoint_proof(node, transfers, slots, observed):
    # O cancelamento terminal é gravado junto da ida à lixeira. O checkpoint confirma o prefixo.
    if len(transfers) != 1 or node is None or not UUID.fullmatch(node["id"]):
        return None
    transfer = transfers[0]
    size, limit, checkpoint = node["size"], transfer["volume_size"], transfer["checkpoint"]
    if not (
        node["kind"] == "file"
        and node["state"] == "uploading"
        and node["manifest"] is None
        and node["trashed_at"] is not None
        and transfer["direction"] == "up"
        and transfer["state"] == "cancelled"
        and transfer["command"] is None
        and transfer["error"] is None
        and type(size) is int
        and size > 0
        and type(limit) is int
        and 0 < limit <= MAX_VOLUME
        and type(checkpoint) is int
        and checkpoint > 0
    ):
        return None
    count = (size + limit - 1) // limit
    if checkpoint > count or transfer["bytes_done"] != min(size, checkpoint * limit):
        return None
    if (
        slots != checkpoint
        or len(observed) != checkpoint
        or max(observed) != checkpoint - 1
        or any(actual != min(limit, size - index * limit) for index, actual in observed.items())
    ):
        return None
    return count


def _classification(evidence, mid, cancelled, retryable, protected, uncertain, published):
    identities = evidence.identities
    refs = {ref for ref, _, _ in identities}
    sizes = {size for _, size, _ in identities}
    ref = next(iter(refs)) if len(refs) == 1 else None
    size = next(iter(sizes)) if len(sizes) == 1 else None
    owners = tuple(sorted(evidence.owners))
    claims = evidence.claims

    def item(category, reason, proof=None):
        return category, OrphanVolume(mid, ref, size, owners, reason, proof)

    if len(identities) != 1:
        return item("uncertain", "reference_conflict")
    if mid in protected:
        return item("uncertain", "recovery_metadata")
    if "orphan_absence" in claims:
        if (
            claims <= {"orphan_absence", "checkpoint"}
            and len(owners) == 1
            and len(evidence.checkpoints) <= 1
            and not evidence.owners & (retryable | uncertain | published)
        ):
            return None
        return item("uncertain", "confirmed_absence_conflict")
    if "confirmed_absence" in claims:
        if claims & {"catalog", "checkpoint", "purge"}:
            return item("uncertain", "confirmed_absence_conflict")
        return None
    if "catalog" in claims:
        return item("used", "catalog_manifest")
    if (
        claims
        & {"journal", "purge", "sync_outbox", "sync_quarantine", "sync_checkpoint", "sync_event"}
        or evidence.owners & published
    ):
        return item(
            "recoverable",
            "sync_v2_reference"
            if claims & {"sync_outbox", "sync_quarantine", "sync_checkpoint", "sync_event"}
            else "recovery_reference",
        )
    if evidence.owners & uncertain:
        return item("uncertain", "publication_uncertain")
    if evidence.owners & retryable:
        return item("recoverable", "retryable_transfer")
    if len(evidence.checkpoints) == 1:
        owner, index = evidence.checkpoints[0]
        if (count := cancelled.get(owner)) is not None:
            actual_ref, recorded_size, digest = next(iter(identities))
            if digest is not None:
                proof = PurgeVolume(
                    actual_ref, build_caption(owner, index, count, digest), recorded_size, digest
                )
                return item("discardable", "confirmed_cancel", proof)
    return item("uncertain", "ownership_or_state_unknown")


def plan_orphans(
    db: sqlite3.Connection, config: Config, *, exclude_job: int | None = None
) -> OrphanPlan:
    """Classifica evidência de um snapshot SQLite do armazenamento autorizado."""
    _require_storage_identity(db, config)
    issues: set[PurgeBlocker] = set()
    inventory = defaultdict(_Evidence)
    nodes = {row["id"]: row for row in db.execute("SELECT * FROM node")}
    for node in nodes.values():
        if node["kind"] == "file":
            _manifest_claims(node, "catalog", config.chat_id, inventory, issues)
    _journal_claims(db, config.chat_id, inventory, issues)
    _purge_claims(db, config, inventory, issues, exclude_job=exclude_job)
    protected, uncertain, published = _publications(db, config, nodes, issues)
    _sync_v2_claims(db, config, inventory, protected, issues)

    transfers = defaultdict(list)
    for row in db.execute("SELECT * FROM transfer ORDER BY id"):
        transfers[row["node_id"]].append(row)
    slot_counts = defaultdict(int)
    observed = defaultdict(dict)
    unlocated = {}
    for row in db.execute("SELECT * FROM volume ORDER BY node_id,idx"):
        owner, index, size, digest = row["node_id"], row["idx"], row["size"], row["sha256"]
        slot_counts[owner] += 1
        if row["ref"] is None:
            unlocated[owner, index] = "unconfirmed_volume"
            continue
        try:
            ref = _stored_ref(row["ref"], config.chat_id)
            if (
                type(index) is not int
                or index < 0
                or type(size) is not int
                or not 0 < size <= MAX_VOLUME
            ):
                raise ValueError
            if not HEX.fullmatch(digest):
                raise ValueError
        except (TypeError, ValueError, RecursionError):
            issues.add(PurgeBlocker("invalid_checkpoint_reference", owner))
            unlocated[owner, index] = "invalid_checkpoint_reference"
            continue
        observed[owner][index] = size
        evidence = inventory[ref.message_id]
        evidence.add(ref, size, digest, owner, "checkpoint")
        evidence.checkpoints.append((owner, index))

    for (key,) in db.execute("SELECT key FROM meta WHERE key GLOB 'flight:*' ORDER BY key"):
        try:
            cap = parse_caption(key[7:]) or {}
        except RecursionError:
            continue
        owner, index = cap.get("u"), cap.get("i")
        if (
            isinstance(owner, str)
            and owner in uncertain
            and type(index) is int
            and index >= 0
            and index not in observed[owner]
        ):
            unlocated[owner, index] = "publication_uncertain"

    retryable = {
        owner
        for owner, jobs in transfers.items()
        if any(job["state"] in (*ACTIVE, "failed") for job in jobs)
    }
    cancelled = {}
    if not issues:
        for owner, slots in slot_counts.items():
            count = _checkpoint_proof(nodes.get(owner), transfers[owner], slots, observed[owner])
            if count is not None:
                cancelled[owner] = count

    groups: dict[Category, list[OrphanVolume]] = defaultdict(list)
    for mid, evidence in sorted(inventory.items()):
        result = _classification(
            evidence, mid, cancelled, retryable, protected, uncertain, published
        )
        if result is not None:
            category, volume = result
            groups[category].append(volume)
    groups["uncertain"].extend(
        OrphanVolume(
            None,
            None,
            None,
            (owner,),
            reason,
            index=index if type(index) is int and index >= 0 else None,
        )
        for (owner, index), reason in unlocated.items()
    )
    return OrphanPlan(
        config.chat_id,
        config.namespace,
        OrphanGroup(tuple(groups["used"])),
        OrphanGroup(tuple(groups["recoverable"])),
        OrphanGroup(tuple(groups["discardable"])),
        OrphanGroup(tuple(groups["uncertain"])),
        tuple(
            sorted(
                issues, key=lambda issue: (issue.code, issue.node_id or "", issue.message_id or 0)
            )
        ),
    )


def require_no_remote_claim(remote: RemoteStore, volume: PurgeVolume) -> None:
    """Conservador para legendas v1 de volumes, que ainda não carregam o namespace."""
    identity = remote.config.identity
    try:
        for doc in remote.call(lambda: list(remote.transport.documents())):
            cap = parse_caption(doc.caption)
            if cap is None and not re.match(r"^VG[0-9]+ ", doc.caption):
                continue
            if cap is None:
                raise ValueError
            remote.check(doc, doc.caption, doc.size)
            if "i" in cap and "ns" not in cap and "t" not in cap:
                if not (
                    UUID.fullmatch(cap["u"])
                    and HEX.fullmatch(cap["h"])
                    and type(cap["i"]) is int
                    and type(cap["n"]) is int
                    and 0 <= cap["i"] < cap["n"]
                    and doc.caption == build_caption(cap["u"], cap["i"], cap["n"], cap["h"])
                ):
                    raise ValueError
                continue
            if cap.get("ns") != identity.namespace:
                raise VaultError("orphan_scope", "O canal contém metadados de outro namespace.")
            if valid_copy_caption(doc.caption, cap, identity.namespace):
                if doc.ref.message_id == volume.ref.message_id:
                    raise VaultError("orphan_protected", "O documento pertence a uma importação.")
                continue
            kind = cap["t"]
            if kind in {"ev", "ckpt"}:
                raise VaultError(
                    "purge_unsupported", "Limpeza de órfãos desabilitada com sync v2 ativo."
                )
            if kind not in {"manifest", "snapshot", "ops", "storage"}:
                raise ValueError
            if kind == "ops":
                try:
                    payload = remote.read(doc, cap)
                except VaultError as exc:
                    if exc.code == "integrity":
                        raise VaultError(
                            "purge_unsupported",
                            "Barreira ou metadado v2 impede limpeza de órfãos.",
                        ) from exc
                    raise
            else:
                payload = remote.read(doc, cap)
            if kind == "storage":
                if payload.get("identity") != vars(identity):
                    raise VaultError("orphan_scope", "A identidade remota diverge do perfil.")
                continue
            if kind == "manifest":
                validate_manifest(payload, identity.chat_id)
                manifests = [payload]
            else:
                if not isinstance(payload["nodes"], list):
                    raise ValueError
                manifests = []
                for node in payload["nodes"]:
                    if node["state"] != "ready" or node["kind"] not in {"file", "folder"}:
                        raise ValueError
                    if node["kind"] == "file":
                        manifests.append(_node_manifest(node, identity.chat_id))
            if any(
                item["msg"] == volume.ref.message_id
                for manifest in manifests
                for item in manifest["volumes"]
            ):
                raise VaultError("orphan_protected", "O volume ainda tem uma referência remota.")
    except (KeyError, TypeError, ValueError, RecursionError):
        raise VaultError(
            "integrity", "Os metadados remotos não permitem comprovar o descarte."
        ) from None


def _manifest_contains_volume(manifest: object, volume_msg_id: int) -> bool:
    if not isinstance(manifest, dict):
        return False
    volumes = manifest.get("volumes")
    if not isinstance(volumes, list):
        return False
    return any(isinstance(v, dict) and v.get("msg") == volume_msg_id for v in volumes)


def _body_references_volume(body: str, volume_msg_id: int) -> bool:
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return True
    if not isinstance(parsed, dict):
        return False
    ops = parsed.get("ops")
    if isinstance(ops, list):
        for op in ops:
            if (
                isinstance(op, dict)
                and op.get("op") in {"put_file", "set_content"}
                and _manifest_contains_volume(op.get("manifest"), volume_msg_id)
            ):
                return True
    nodes = parsed.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, dict):
                continue
            raw_manifest = node.get("manifest")
            if isinstance(raw_manifest, str):
                try:
                    raw_manifest = json.loads(raw_manifest)
                except (TypeError, ValueError, RecursionError):
                    return True
            if _manifest_contains_volume(raw_manifest, volume_msg_id):
                return True
    return False


def evaluate_v2_gc_blockers(
    db: sqlite3.Connection,
    config: Config,
    volume_msg_id: int,
    *,
    remote: RemoteStore | None = None,
) -> tuple[str, ...]:
    """Avalia todas as travas D1 e D3(1)-(6) para exclusão física de um volume no sync v2."""
    _require_storage_identity(db, config)
    blockers: set[str] = set()
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    sync_row = (
        db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
        if "sync_state" in tables
        else None
    )
    if sync_row is None:
        return ()

    if sync_row["fence_message_id"] is not None or sync_row["mode"] == "multi":
        blockers.add("d1_physical_purge_disabled")

    max_tombstone_msg = 0
    if "sync_tombstone" in tables:
        for row in db.execute("SELECT message_id, volumes FROM sync_tombstone"):
            try:
                vols = json.loads(row["volumes"])
            except (TypeError, ValueError, RecursionError):
                blockers.add("d3_unclean_state")
                continue
            if (
                isinstance(vols, list)
                and volume_msg_id in vols
                and type(row["message_id"]) is int
                and row["message_id"] > max_tombstone_msg
            ):
                max_tombstone_msg = row["message_id"]
    if max_tombstone_msg == 0:
        blockers.add("d3_no_confirmed_tombstone")

    stable_horizon = sync_row["stable_horizon_message_id"] or 0
    if stable_horizon <= 0 or stable_horizon < max_tombstone_msg:
        blockers.add("d3_unstable_horizon")

    if "sync_device" in tables:
        active_devs = db.execute(
            "SELECT ack_base, status FROM sync_device WHERE status != 'retired'"
        ).fetchall()
        if (not active_devs and max_tombstone_msg > 0) or any(
            (dev["ack_base"] or 0) < max_tombstone_msg for dev in active_devs
        ):
            blockers.add("d3_missing_device_ack")
        if any(dev["status"] in ("quarantined", "forked") for dev in active_devs):
            blockers.add("d3_unclean_state")
    elif max_tombstone_msg > 0:
        blockers.add("d3_missing_device_ack")

    if sync_row["read_only_reason"] is not None:
        blockers.add("d3_unclean_state")
    if (
        "sync_quarantine" in tables
        and db.execute("SELECT 1 FROM sync_quarantine LIMIT 1").fetchone() is not None
    ):
        blockers.add("d3_unclean_state")

    # D3(4): referências locais em nós (vivos ou na lixeira), outbox, quarentena e checkpoints.
    referenced = False
    for (manifest_raw,) in db.execute("SELECT manifest FROM node WHERE manifest IS NOT NULL"):
        try:
            manifest = json.loads(manifest_raw)
        except (TypeError, ValueError, RecursionError):
            referenced = True
            break
        if _manifest_contains_volume(manifest, volume_msg_id):
            referenced = True
            break
    if not referenced and "sync_outbox" in tables:
        for (body,) in db.execute("SELECT body FROM sync_outbox WHERE state != 'confirmed'"):
            if _body_references_volume(body, volume_msg_id):
                referenced = True
                break
    if not referenced and "sync_quarantine" in tables:
        for (body,) in db.execute("SELECT body FROM sync_quarantine"):
            if _body_references_volume(body, volume_msg_id):
                referenced = True
                break
    if not referenced and "sync_checkpoint" in tables:
        for (state_json,) in db.execute("SELECT state_json FROM sync_checkpoint"):
            if _body_references_volume(state_json, volume_msg_id):
                referenced = True
                break

    # D3(6): transferência local ativa que referencie volume_msg_id via volume ou manifesto.
    active_placeholders = ",".join("?" for _ in ACTIVE)
    for row in db.execute(
        f"SELECT t.node_id, n.manifest FROM transfer t "
        f"LEFT JOIN node n ON n.id = t.node_id WHERE t.state IN ({active_placeholders})",
        ACTIVE,
    ):
        if row["manifest"] is not None:
            try:
                if _manifest_contains_volume(json.loads(row["manifest"]), volume_msg_id):
                    blockers.add("d3_active_transfer")
                    break
            except (TypeError, ValueError, RecursionError):
                blockers.add("d3_active_transfer")
                break
        for (ref_raw,) in db.execute(
            "SELECT ref FROM volume WHERE node_id=? AND ref IS NOT NULL", (row["node_id"],)
        ):
            try:
                if _stored_ref(ref_raw, config.chat_id).message_id == volume_msg_id:
                    blockers.add("d3_active_transfer")
                    break
            except (TypeError, ValueError, RecursionError):
                blockers.add("d3_active_transfer")
                break
        if "d3_active_transfer" in blockers:
            break

    # D3(4) e D3(5): verificação remota opcional quando RemoteStore é fornecido.
    # Usa a conexão `db` já aberta sem reentrar em `remote.call()` (evita transação aninhada).
    if remote is not None:
        fence_msg = sync_row["fence_message_id"] or 0
        for doc in list(remote.transport.documents()):
            cap = parse_caption(doc.caption)
            if not cap:
                continue
            ns = cap.get("ns")
            if isinstance(ns, str) and ns != config.namespace:
                blockers.add("d3_other_namespace")
                continue
            kind = cap.get("t")
            if kind == "manifest":
                try:
                    remote.check(doc, doc.caption, doc.size)
                    with temporary_work(prefix="vaultgram-gc-") as work:
                        path = Path(work) / "manifest.json"
                        remote.transport.download(doc.ref, doc.caption, path, lambda _d, _t: None)
                        data = path.read_bytes()
                    if len(data) != doc.size or hashlib.sha256(data).hexdigest() != cap.get("h"):
                        referenced = True
                        continue
                    manifest = json.loads(data)
                except (VaultError, OSError, ValueError, RecursionError):
                    referenced = True
                    continue
                if _manifest_contains_volume(manifest, volume_msg_id):
                    referenced = True
            elif kind in ("ops", "snapshot") and doc.ref.message_id > fence_msg:
                try:
                    with temporary_work(prefix="vaultgram-gc-") as work:
                        path = Path(work) / "meta.json"
                        remote.transport.download(doc.ref, doc.caption, path, lambda _d, _t: None)
                        raw_body = path.read_bytes().decode("utf-8", errors="replace")
                except (VaultError, OSError):
                    referenced = True
                    continue
                if _body_references_volume(raw_body, volume_msg_id):
                    referenced = True

    if referenced:
        blockers.add("d3_volume_referenced")
    return tuple(sorted(blockers))
