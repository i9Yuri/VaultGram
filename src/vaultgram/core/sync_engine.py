"""Motor determinístico de dobra v2, resolução de conflitos e projeção especulativa."""

from __future__ import annotations

import copy
import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from vaultgram.poc.events import parse_caption

from .contracts import DeviceStatus, OutboxEntry, SyncCheckpoint, SyncEvent, SyncMode, VaultError
from .sync_v2 import (
    INT64_BOUND,
    STATE_NODE_KEYS,
    canonical_state_payload,
    collision_candidate_name,
    compute_state_hash,
    conflict_copy_name,
    decode_canonical_json,
    derive_collision_id,
    derive_conflict_id,
    encode_canonical,
    name_key,
    validate_event_dict,
    validate_name,
    verify_caption,
)

WRITER_EXEMPT_OPS = frozenset({"hello", "ack", "writer"})
EventDispositionStatus = Literal["applied", "duplicate", "quarantined", "invalid"]


@dataclass(frozen=True)
class RawConfirmedEvent:
    message_id: int
    caption: str
    body: bytes | str


@dataclass(frozen=True)
class QuarantineRecord:
    message_id: int
    device: str | None
    dseq: int | None
    op_id: str | None
    reason: str
    detail: str
    body: str
    caption: str
    recorded_at_ns: int


@dataclass(frozen=True)
class EventDisposition:
    message_id: int
    status: EventDispositionStatus
    reason: str | None = None
    op_id: str | None = None
    device: str | None = None
    dseq: int | None = None


@dataclass
class FoldState:
    """Estado canônico da dobra v2 (§6.1) e metadados auxiliares fora do state_hash."""

    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    tombstones: dict[str, dict[str, Any]] = field(default_factory=dict)
    devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    writer: str | None = None
    mode: SyncMode = "single"
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    consumed_op_ids: set[str] = field(default_factory=set)
    device_op_history: dict[tuple[str, int], str] = field(default_factory=dict)
    device_labels: dict[str, str] = field(default_factory=dict)
    quarantine: list[QuarantineRecord] = field(default_factory=list)
    dispositions: dict[int, EventDisposition] = field(default_factory=dict)
    read_only_reason: str | None = None
    last_folded_message_id: int = 0

    def clone(self) -> FoldState:
        return FoldState(
            nodes=copy.deepcopy(self.nodes),
            tombstones=copy.deepcopy(self.tombstones),
            devices=copy.deepcopy(self.devices),
            writer=self.writer,
            mode=self.mode,
            conflicts=copy.deepcopy(self.conflicts),
            consumed_op_ids=set(self.consumed_op_ids),
            device_op_history=dict(self.device_op_history),
            device_labels=dict(self.device_labels),
            quarantine=list(self.quarantine),
            dispositions=dict(self.dispositions),
            read_only_reason=self.read_only_reason,
            last_folded_message_id=self.last_folded_message_id,
        )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "conflicts": [dict(item) for item in self.conflicts],
            "devices": {key: dict(self.devices[key]) for key in sorted(self.devices)},
            "mode": self.mode,
            "nodes": [copy.deepcopy(self.nodes[key]) for key in sorted(self.nodes)],
            "tombstones": {
                key: {
                    "msg": self.tombstones[key]["msg"],
                    "parent": self.tombstones[key]["parent"],
                    "volumes": list(self.tombstones[key]["volumes"]),
                }
                for key in sorted(self.tombstones)
            },
            "writer": self.writer,
        }

    def state_hash(self) -> str:
        return compute_state_hash(self.to_canonical_dict())

    def active(self, node_id: str) -> bool:
        """Retorna True se o nó existe, não é tombstone e nenhum ancestral está na lixeira."""
        seen: set[str] = set()
        current: str | None = node_id
        while current is not None:
            if current in seen or current in self.tombstones:
                return False
            node = self.nodes.get(current)
            if node is None or node["trashed_at"] is not None:
                return False
            seen.add(current)
            current = node["parent_id"]
        return True

    def valid_parent(self, parent_id: str | None) -> bool:
        """Retorna True se parent_id é raiz (None) ou pasta ativa (§6.3)."""
        if parent_id is None:
            return True
        node = self.nodes.get(parent_id)
        return node is not None and node["kind"] == "folder" and self.active(parent_id)

    def rescue(self, parent_id: str | None) -> str | None:
        """Primeiro ancestral que satisfaz valid_parent, subindo por nodes e tombstones (§6.3)."""
        seen: set[str] = set()
        current = parent_id
        while current is not None:
            if current in seen:
                return None
            seen.add(current)
            if self.valid_parent(current):
                return current
            node = self.nodes.get(current)
            if node is not None:
                current = node["parent_id"]
                continue
            tomb = self.tombstones.get(current)
            if tomb is not None:
                current = tomb["parent"]
                continue
            return None
        return None

    def is_in_subtree(self, ancestor_id: str, candidate_id: str | None) -> bool:
        """Retorna True se candidate_id for ancestor_id ou qualquer descendente dele."""
        seen: set[str] = set()
        current = candidate_id
        while current is not None:
            if current == ancestor_id:
                return True
            if current in seen:
                return False
            seen.add(current)
            node = self.nodes.get(current)
            if node is None:
                return False
            current = node["parent_id"]
        return False


def empty_genesis(*, mode: SyncMode = "single", writer: str | None = None) -> FoldState:
    return FoldState(mode=mode, writer=writer)


def genesis_from_db(db: sqlite3.Connection) -> FoldState:
    """Reconstrói um FoldState a partir das tabelas SQLite do catálogo."""
    state = FoldState()
    sync_row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
    if sync_row is not None:
        state.mode = sync_row["mode"]
        state.writer = sync_row["writer_device"]
        state.last_folded_message_id = sync_row["last_folded_message_id"]
        state.read_only_reason = sync_row["read_only_reason"]

    for row in db.execute("SELECT * FROM node WHERE state='ready' ORDER BY id"):
        manifest_raw = row["manifest"]
        manifest = decode_canonical_json(manifest_raw) if manifest_raw is not None else None
        node = {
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
            "rev": row["rev"],
            "content_rev": row["content_rev"],
        }
        state.nodes[row["id"]] = node

    for row in db.execute("SELECT * FROM sync_tombstone ORDER BY node_id"):
        volumes = json.loads(row["volumes"])
        state.tombstones[row["node_id"]] = {
            "msg": row["message_id"],
            "parent": row["parent_id"],
            "volumes": list(volumes) if isinstance(volumes, list) else [],
        }

    for row in db.execute("SELECT * FROM sync_device ORDER BY device"):
        status: DeviceStatus = row["status"]
        state.devices[row["device"]] = {
            "hello_msg": row["hello_msg"],
            "dseq": row["dseq"],
            "last_op": row["last_op"],
            "ack_base": row["ack_base"],
            "status": status,
        }
        state.device_labels[row["device"]] = row["label"]
        state.device_op_history[(row["device"], row["dseq"])] = row["last_op"]
        state.consumed_op_ids.add(row["last_op"])

    for row in db.execute(
        "SELECT op_id, device, dseq FROM sync_event WHERE status='applied' ORDER BY message_id"
    ):
        state.device_op_history[(row["device"], row["dseq"])] = row["op_id"]
        state.consumed_op_ids.add(row["op_id"])

    for row in db.execute("SELECT * FROM sync_conflict ORDER BY id"):
        state.conflicts.append(
            {
                "msg": row["message_id"],
                "index": row["op_index"],
                "code": row["code"],
                "node": row["node_id"],
                "detail": row["detail"],
            }
        )

    return state


def fold_state_from_canonical_dict(
    data: Mapping[str, Any], *, last_folded_message_id: int = 0
) -> FoldState:
    """Reconstrói um FoldState a partir de um dicionário canônico validado (§5.6)."""
    normalized = canonical_state_payload(data)
    state = FoldState(
        nodes={node["id"]: copy.deepcopy(node) for node in normalized["nodes"]},
        tombstones={
            nid: {
                "msg": tomb["msg"],
                "parent": tomb["parent"],
                "volumes": list(tomb["volumes"]),
            }
            for nid, tomb in normalized["tombstones"].items()
        },
        devices={dev_id: dict(dev) for dev_id, dev in normalized["devices"].items()},
        writer=normalized["writer"],
        mode=normalized["mode"],
        conflicts=[dict(item) for item in normalized["conflicts"]],
        last_folded_message_id=last_folded_message_id,
    )
    for dev_id, dev in state.devices.items():
        state.device_op_history[(dev_id, dev["dseq"])] = dev["last_op"]
        state.consumed_op_ids.add(dev["last_op"])
    return state


def fold_state_from_checkpoint(
    ckpt: SyncCheckpoint, *, db: sqlite3.Connection | None = None
) -> FoldState:
    """Constrói FoldState base a partir de um checkpoint v2 validado (§9)."""
    state = fold_state_from_canonical_dict(ckpt.state, last_folded_message_id=ckpt.upto)
    if db is not None:
        for row in db.execute("SELECT device, label FROM sync_device"):
            state.device_labels[row["device"]] = row["label"]
        for row in db.execute(
            "SELECT op_id, device, dseq FROM sync_event "
            "WHERE status='applied' AND message_id <= ? ORDER BY message_id",
            (ckpt.upto,),
        ):
            state.device_op_history[(row["device"], row["dseq"])] = row["op_id"]
            state.consumed_op_ids.add(row["op_id"])
    return state


def record_confirmed_events(
    db: sqlite3.Connection,
    events: Sequence[RawConfirmedEvent],
    canonical: FoldState,
) -> None:
    """Persiste em sync_event os eventos processados com envelope válido."""
    for ev in events:
        disp = canonical.dispositions.get(ev.message_id)
        if disp is None:
            continue
        _, body_text = _body_bytes_and_text(ev.body)
        try:
            parsed = decode_canonical_json(ev.body)
        except VaultError:
            continue
        op_id = parsed.get("op_id")
        device = parsed.get("device")
        dseq = parsed.get("dseq")
        dprev = parsed.get("dprev")
        base = parsed.get("base")
        at = parsed.get("at")
        if not (
            isinstance(op_id, str)
            and isinstance(device, str)
            and type(dseq) is int
            and dseq >= 1
            and isinstance(dprev, str)
            and type(base) is int
            and base >= 1
            and type(at) is int
        ):
            continue
        db.execute(
            "INSERT OR REPLACE INTO sync_event("
            "message_id, op_id, device, dseq, dprev, base, at, body, caption, status"
            ") VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                ev.message_id,
                op_id,
                device,
                dseq,
                dprev,
                base,
                at,
                body_text,
                ev.caption,
                disp.status,
            ),
        )


def _body_bytes_and_text(body: bytes | str) -> tuple[bytes, str]:
    if isinstance(body, bytes):
        return body, body.decode("utf-8", errors="replace")
    if isinstance(body, str):
        return body.encode("utf-8"), body
    raise VaultError("integrity", "Corpo do evento deve ser bytes ou str.")


def _extract_hint_fields(
    parsed: dict[str, Any] | None,
) -> tuple[str | None, int | None, str | None, int]:
    if not isinstance(parsed, dict):
        return None, None, None, 0
    raw_device = parsed.get("device")
    raw_dseq = parsed.get("dseq")
    raw_op_id = parsed.get("op_id")
    raw_at = parsed.get("at")
    device = raw_device if isinstance(raw_device, str) else None
    dseq = raw_dseq if type(raw_dseq) is int and raw_dseq >= 1 else None
    op_id = raw_op_id if isinstance(raw_op_id, str) else None
    at_ns = raw_at if type(raw_at) is int and abs(raw_at) < INT64_BOUND else 0
    return device, dseq, op_id, at_ns


def _add_conflict(
    state: FoldState,
    msg_id: int,
    op_index: int,
    code: str,
    node_id: str | None,
    detail: str,
) -> None:
    state.conflicts.append(
        {
            "msg": msg_id,
            "index": op_index,
            "code": code,
            "node": node_id,
            "detail": detail,
        }
    )


def _add_quarantine(
    state: FoldState,
    *,
    message_id: int,
    device: str | None,
    dseq: int | None,
    op_id: str | None,
    reason: str,
    detail: str,
    body_text: str,
    caption: str,
    recorded_at_ns: int,
    status: EventDispositionStatus,
) -> None:
    state.quarantine.append(
        QuarantineRecord(
            message_id=message_id,
            device=device,
            dseq=dseq,
            op_id=op_id,
            reason=reason,
            detail=detail,
            body=body_text,
            caption=caption,
            recorded_at_ns=recorded_at_ns,
        )
    )
    state.dispositions[message_id] = EventDisposition(
        message_id=message_id,
        status=status,
        reason=reason,
        op_id=op_id,
        device=device,
        dseq=dseq,
    )


def _active_sibling_keys(state: FoldState, parent_id: str | None, exclude_id: str) -> set[str]:
    keys: set[str] = set()
    for oid, node in state.nodes.items():
        if oid != exclude_id and node["parent_id"] == parent_id and node["trashed_at"] is None:
            keys.add(name_key(node["name"]))
    return keys


def _place(state: FoldState, node_id: str, msg_id: int, op_index: int) -> None:
    """Resolve colisão de nome entre irmãos fora da lixeira (§7.4), sem fusão de pastas."""
    node = state.nodes[node_id]
    if node["trashed_at"] is not None:
        return
    sibling_keys = _active_sibling_keys(state, node["parent_id"], node_id)
    orig_name = node["name"]
    if name_key(orig_name) not in sibling_keys:
        return
    k = 2
    while True:
        candidate = collision_candidate_name(orig_name, k)
        if name_key(candidate) not in sibling_keys:
            node["name"] = candidate
            _add_conflict(
                state,
                msg_id,
                op_index,
                "name_conflict",
                node_id,
                f"original={orig_name};final={candidate}",
            )
            return
        k += 1


def _validate_manifest_semantics(
    manifest: dict[str, Any],
    *,
    namespace: str,
    expected_node_id: str | None = None,
    expected_integrity: str | None = None,
) -> str | None:
    """Valida regras semânticas de manifesto além da estrutura (§7.1). Retorna motivo de erro ou None."""
    if expected_node_id is not None and manifest["id"] != expected_node_id:
        return "manifest_id_mismatch"
    if "import_key" in manifest and manifest["import_ns"] != namespace:
        return "import_ns_mismatch"
    is_telegram = manifest.get("storage") == "telegram"
    if expected_integrity is not None:
        if is_telegram and (expected_integrity != "unknown" or manifest["sha256"] is not None):
            return "integrity_mismatch"
        if not is_telegram and (expected_integrity != "known" or manifest["sha256"] is None):
            return "integrity_mismatch"
    return None


def _check_structural_invariants(state: FoldState) -> str | None:
    """Verifica I6 (acíclica/enraizada), I7 (name_key único ativo) e I8 (pais pastas existentes)."""
    siblings: dict[tuple[str | None, str], str] = {}
    for node_id, node in state.nodes.items():
        if set(node.keys()) != STATE_NODE_KEYS:
            return "node_schema"
        parent_id = node["parent_id"]
        if parent_id is not None:
            parent = state.nodes.get(parent_id)
            if parent is None or parent["kind"] != "folder":
                return "I8_invalid_parent"
        # I6: detecção de ciclo
        seen: set[str] = {node_id}
        cursor = parent_id
        while cursor is not None:
            if cursor in seen:
                return "I6_cycle"
            seen.add(cursor)
            parent = state.nodes.get(cursor)
            if parent is None:
                return "I8_missing_ancestor"
            cursor = parent["parent_id"]
        # I7: nomes únicos entre irmãos fora da lixeira
        if node["trashed_at"] is None:
            key = (parent_id, name_key(node["name"]))
            if key in siblings:
                return "I7_name_collision"
            siblings[key] = node_id
    return None


def _create_node_record(
    *,
    node_id: str,
    parent_id: str | None,
    kind: Literal["folder", "file"],
    name: str,
    at: int,
    op_id: str,
    size: int | None = None,
    sha256: str | None = None,
    mime: str | None = None,
    source_created_at: int | None = None,
    source_modified_at: int | None = None,
    telegram_message_at: int | None = None,
    integrity: str | None = None,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": node_id,
        "parent_id": parent_id,
        "kind": kind,
        "name": name,
        "size": size,
        "sha256": sha256,
        "mime": mime,
        "favorite": False,
        "trashed_at": None,
        "created_at": at,
        "modified_at": at,
        "opened_at": None,
        "source_created_at": source_created_at,
        "source_modified_at": source_modified_at,
        "telegram_message_at": telegram_message_at,
        "integrity": integrity,
        "manifest": copy.deepcopy(manifest) if manifest is not None else None,
        "rev": op_id,
        "content_rev": op_id,
    }


def _apply_mkdir(
    state: FoldState, event: SyncEvent, msg_id: int, op_index: int, op: dict[str, Any]
) -> None:
    target_id = op["node"]
    if target_id in state.nodes or target_id in state.tombstones:
        new_id = derive_collision_id(event.op_id, op_index)
        _add_conflict(
            state,
            msg_id,
            op_index,
            "id_collision",
            new_id,
            f"original={target_id};final={new_id}",
        )
        target_id = new_id
    parent_id = op["parent"]
    if not state.valid_parent(parent_id):
        rescued = state.rescue(parent_id)
        _add_conflict(
            state,
            msg_id,
            op_index,
            "created_relocated",
            target_id,
            f"original_parent={parent_id or ''};final_parent={rescued or ''}",
        )
        parent_id = rescued
    state.nodes[target_id] = _create_node_record(
        node_id=target_id,
        parent_id=parent_id,
        kind="folder",
        name=op["name"],
        at=event.at,
        op_id=event.op_id,
    )
    _place(state, target_id, msg_id, op_index)


def _apply_put_file(
    state: FoldState,
    event: SyncEvent,
    msg_id: int,
    op_index: int,
    op: dict[str, Any],
    *,
    namespace: str,
) -> None:
    manifest = op["manifest"]
    reason = _validate_manifest_semantics(
        manifest,
        namespace=namespace,
        expected_node_id=op["node"],
        expected_integrity=op["integrity"],
    )
    if reason is not None:
        _add_conflict(state, msg_id, op_index, "invalid_manifest", op["node"], reason)
        return
    target_id = op["node"]
    if target_id in state.nodes or target_id in state.tombstones:
        new_id = derive_collision_id(event.op_id, op_index)
        _add_conflict(
            state,
            msg_id,
            op_index,
            "id_collision",
            new_id,
            f"original={target_id};final={new_id}",
        )
        target_id = new_id
    parent_id = op["parent"]
    if not state.valid_parent(parent_id):
        rescued = state.rescue(parent_id)
        _add_conflict(
            state,
            msg_id,
            op_index,
            "created_relocated",
            target_id,
            f"original_parent={parent_id or ''};final_parent={rescued or ''}",
        )
        parent_id = rescued
    state.nodes[target_id] = _create_node_record(
        node_id=target_id,
        parent_id=parent_id,
        kind="file",
        name=op["name"],
        at=event.at,
        op_id=event.op_id,
        size=manifest["size"],
        sha256=manifest["sha256"],
        mime=op["mime"],
        source_created_at=manifest.get("src_created_ns"),
        source_modified_at=manifest.get("src_modified_ns"),
        telegram_message_at=op["telegram_message_at"],
        integrity=op["integrity"],
        manifest=manifest,
    )
    _place(state, target_id, msg_id, op_index)


def _create_conflict_copy(
    state: FoldState,
    event: SyncEvent,
    msg_id: int,
    op_index: int,
    *,
    parent_id: str | None,
    base_name: str,
    mime: str | None,
    manifest: dict[str, Any],
    detail: str,
) -> None:
    conflict_id = derive_conflict_id(event.op_id, op_index)
    target_parent = parent_id if state.valid_parent(parent_id) else state.rescue(parent_id)
    copy_name = conflict_copy_name(base_name, event.device)
    integrity = "unknown" if manifest.get("storage") == "telegram" else "known"
    state.nodes[conflict_id] = _create_node_record(
        node_id=conflict_id,
        parent_id=target_parent,
        kind="file",
        name=copy_name,
        at=event.at,
        op_id=event.op_id,
        size=manifest["size"],
        sha256=manifest["sha256"],
        mime=mime,
        source_created_at=manifest.get("src_created_ns"),
        source_modified_at=manifest.get("src_modified_ns"),
        telegram_message_at=manifest.get("telegram_date"),
        integrity=integrity,
        manifest=manifest,
    )
    _place(state, conflict_id, msg_id, op_index)
    _add_conflict(state, msg_id, op_index, "content_conflict", conflict_id, detail)


def _apply_set_content(
    state: FoldState,
    event: SyncEvent,
    msg_id: int,
    op_index: int,
    op: dict[str, Any],
    *,
    namespace: str,
) -> None:
    manifest = op["manifest"]
    reason = _validate_manifest_semantics(manifest, namespace=namespace)
    if reason is not None:
        _add_conflict(state, msg_id, op_index, "invalid_manifest", op["node"], reason)
        return
    node_id = op["node"]
    existing = state.nodes.get(node_id)
    if existing is not None:
        if existing["kind"] != "file":
            _add_conflict(state, msg_id, op_index, "content_conflict", node_id, "target_not_file")
            return
        if existing["content_rev"] == op["expect"]:
            existing["size"] = manifest["size"]
            existing["sha256"] = manifest["sha256"]
            existing["integrity"] = "unknown" if manifest.get("storage") == "telegram" else "known"
            existing["manifest"] = copy.deepcopy(manifest)
            if manifest.get("src_created_ns") is not None:
                existing["source_created_at"] = manifest["src_created_ns"]
            if manifest.get("src_modified_ns") is not None:
                existing["source_modified_at"] = manifest["src_modified_ns"]
            existing["rev"] = event.op_id
            existing["content_rev"] = event.op_id
            existing["modified_at"] = event.at
            return
        _create_conflict_copy(
            state,
            event,
            msg_id,
            op_index,
            parent_id=existing["parent_id"],
            base_name=existing["name"],
            mime=existing["mime"],
            manifest=manifest,
            detail=f"target={node_id};reason=content_rev_mismatch",
        )
        return

    # Nó em tombstone ou ausente: cópia de conflito em rescue(parent)
    manifest_name = manifest.get("name")
    base_name = f"{node_id[:8]}.bin"
    if isinstance(manifest_name, str):
        try:
            base_name = validate_name(manifest_name)
        except VaultError:
            pass
    tomb = state.tombstones.get(node_id)
    raw_parent = tomb["parent"] if tomb is not None else None
    detail = (
        f"target={node_id};reason=target_removed"
        if tomb is not None
        else f"target={node_id};reason=target_missing"
    )
    _create_conflict_copy(
        state,
        event,
        msg_id,
        op_index,
        parent_id=state.rescue(raw_parent),
        base_name=base_name,
        mime=None,
        manifest=manifest,
        detail=detail,
    )


def _apply_move(
    state: FoldState, event: SyncEvent, msg_id: int, op_index: int, op: dict[str, Any]
) -> None:
    node_id = op["node"]
    node = state.nodes.get(node_id)
    if node is None:
        _add_conflict(state, msg_id, op_index, "target_removed", node_id, "move")
        return
    dest = op["parent"]
    if dest is not None:
        reason: str | None = None
        if dest in state.tombstones:
            reason = "dest_removed"
        elif dest not in state.nodes:
            reason = "dest_missing"
        elif state.nodes[dest]["kind"] != "folder":
            reason = "dest_not_folder"
        elif state.is_in_subtree(node_id, dest):
            reason = "cycle"
        elif not state.active(dest):
            reason = "dest_trashed"
        if reason is not None:
            _add_conflict(state, msg_id, op_index, "move_rejected", node_id, reason)
            return
    node["parent_id"] = dest
    node["rev"] = event.op_id
    node["modified_at"] = event.at
    _place(state, node_id, msg_id, op_index)


def _apply_purge(state: FoldState, msg_id: int, op_index: int, op: dict[str, Any]) -> None:
    nodes_list: list[str] = op["nodes"]
    expect: dict[str, str] = op["expect"]
    node_set = set(nodes_list)

    # 1 e 2: todos existem em nodes (não tombstone) e rev coincide com expect
    for nid in nodes_list:
        node = state.nodes.get(nid)
        if node is None or nid in state.tombstones:
            _add_conflict(state, msg_id, op_index, "purge_stale", nid, "missing_or_removed")
            return
        if node["rev"] != expect.get(nid):
            _add_conflict(state, msg_id, op_index, "purge_stale", nid, "rev_mismatch")
            return

    # 3: conjunto fechado por descendentes
    for oid, node in state.nodes.items():
        if oid not in node_set and node["parent_id"] in node_set:
            _add_conflict(state, msg_id, op_index, "purge_stale", oid, "open_descendant")
            return

    # 4: todo ID está na lixeira por trashed_at próprio ou ancestral do conjunto
    def _trashed_in_set(nid: str) -> bool:
        seen: set[str] = set()
        current: str | None = nid
        while current is not None and current in node_set:
            if current in seen:
                return False
            seen.add(current)
            node = state.nodes[current]
            if node["trashed_at"] is not None:
                return True
            current = node["parent_id"]
        return False

    for nid in nodes_list:
        if not _trashed_in_set(nid):
            _add_conflict(state, msg_id, op_index, "purge_stale", nid, "not_trashed")
            return

    # Aplicação atômica
    for nid in nodes_list:
        removed = state.nodes.pop(nid)
        manifest = removed["manifest"]
        volumes = [vol["msg"] for vol in manifest["volumes"]] if isinstance(manifest, dict) else []
        state.tombstones[nid] = {
            "msg": msg_id,
            "parent": removed["parent_id"],
            "volumes": volumes,
        }


def _apply_operation(
    state: FoldState,
    event: SyncEvent,
    msg_id: int,
    op_index: int,
    op: dict[str, Any],
    *,
    namespace: str,
) -> None:
    kind = op["op"]
    if kind == "hello":
        state.device_labels[event.device] = op["label"]
    elif kind == "mkdir":
        _apply_mkdir(state, event, msg_id, op_index, op)
    elif kind == "put_file":
        _apply_put_file(state, event, msg_id, op_index, op, namespace=namespace)
    elif kind == "set_content":
        _apply_set_content(state, event, msg_id, op_index, op, namespace=namespace)
    elif kind == "rename":
        node_id = op["node"]
        node = state.nodes.get(node_id)
        if node is None:
            _add_conflict(state, msg_id, op_index, "target_removed", node_id, "rename")
            return
        node["name"] = op["name"]
        node["rev"] = event.op_id
        node["modified_at"] = event.at
        _place(state, node_id, msg_id, op_index)
    elif kind == "move":
        _apply_move(state, event, msg_id, op_index, op)
    elif kind == "trash":
        node_id = op["node"]
        node = state.nodes.get(node_id)
        if node is None:
            _add_conflict(state, msg_id, op_index, "target_removed", node_id, "trash")
            return
        if node["trashed_at"] is None:
            node["trashed_at"] = event.at
            node["rev"] = event.op_id
            node["modified_at"] = event.at
    elif kind == "restore":
        node_id = op["node"]
        node = state.nodes.get(node_id)
        if node is None:
            _add_conflict(state, msg_id, op_index, "target_removed", node_id, "restore")
            return
        if node["trashed_at"] is None and state.active(node_id):
            return
        node["trashed_at"] = None
        if not state.valid_parent(node["parent_id"]):
            original_parent = node["parent_id"]
            rescued = state.rescue(original_parent)
            node["parent_id"] = rescued
            _add_conflict(
                state,
                msg_id,
                op_index,
                "restored_relocated",
                node_id,
                f"original_parent={original_parent or ''};final_parent={rescued or ''}",
            )
        node["rev"] = event.op_id
        node["modified_at"] = event.at
        _place(state, node_id, msg_id, op_index)
    elif kind == "favorite":
        node_id = op["node"]
        node = state.nodes.get(node_id)
        if node is None:
            _add_conflict(state, msg_id, op_index, "target_removed", node_id, "favorite")
            return
        node["favorite"] = op["value"]
        node["rev"] = event.op_id
    elif kind == "open":
        node_id = op["node"]
        node = state.nodes.get(node_id)
        if node is None:
            _add_conflict(state, msg_id, op_index, "target_removed", node_id, "open")
            return
        node["opened_at"] = event.at
        node["rev"] = event.op_id
    elif kind == "record_hash":
        node_id = op["node"]
        node = state.nodes.get(node_id)
        if node is None:
            _add_conflict(state, msg_id, op_index, "target_removed", node_id, "record_hash")
            return
        if node["kind"] == "file" and node["content_rev"] == op["expect"]:
            if node["integrity"] == "unknown":
                node["sha256"] = op["sha256"]
                node["integrity"] = "recorded"
                node["rev"] = event.op_id
                node["modified_at"] = event.at
            elif node["integrity"] in ("recorded", "known") and node["sha256"] != op["sha256"]:
                _add_conflict(
                    state,
                    msg_id,
                    op_index,
                    "hash_conflict",
                    node_id,
                    f"existing={node['sha256'] or ''};incoming={op['sha256']}",
                )
    elif kind == "purge":
        _apply_purge(state, msg_id, op_index, op)
    elif kind == "ack":
        dev = state.devices.get(event.device)
        if dev is not None:
            dev["ack_base"] = max(dev["ack_base"], event.base)
    elif kind == "writer":
        state.writer = op["device"]
    elif kind == "mode":
        state.mode = op["value"]
    elif kind == "retire":
        target = state.devices.get(op["device"])
        if target is not None:
            target["status"] = "retired"
    elif kind == "abandon_upload":
        return


def _dedupe_and_sort_events(
    events: Sequence[RawConfirmedEvent],
) -> list[tuple[int, str, bytes, str]]:
    seen: dict[int, tuple[str, bytes, str]] = {}
    for ev in events:
        if type(ev.message_id) is not int or ev.message_id <= 0:
            raise VaultError("integrity", "message_id inválido na dobra.")
        raw_bytes, body_text = _body_bytes_and_text(ev.body)
        existing = seen.get(ev.message_id)
        if existing is not None:
            if existing[0] != ev.caption or existing[1] != raw_bytes:
                raise VaultError(
                    "integrity",
                    f"Duas mensagens distintas para o mesmo message_id={ev.message_id}.",
                )
            continue
        seen[ev.message_id] = (ev.caption, raw_bytes, body_text)
    return [(mid, seen[mid][0], seen[mid][1], seen[mid][2]) for mid in sorted(seen)]


def fold_events(
    events: Sequence[RawConfirmedEvent],
    *,
    namespace: str,
    chat_id: int,
    fence_message_id: int = 1,
    genesis: FoldState | None = None,
) -> FoldState:
    """Dobra eventos confirmados em ordem canônica estrita por message_id (§6 e §7)."""
    if type(fence_message_id) is not int or fence_message_id < 1:
        raise VaultError("integrity", "fence_message_id inválido.")
    state = genesis.clone() if genesis is not None else empty_genesis()
    ordered = _dedupe_and_sort_events(events)

    for msg_id, caption, raw_bytes, body_text in ordered:
        if state.read_only_reason and state.read_only_reason.startswith("invariant_violation:"):
            break

        # Isolamento de namespace (I16): eventos ev válidos de outro namespace são ignorados.
        cap_hint = parse_caption(caption)
        if (
            isinstance(cap_hint, dict)
            and cap_hint.get("t") == "ev"
            and isinstance(cap_hint.get("ns"), str)
            and cap_hint["ns"] != namespace
        ):
            continue

        state.last_folded_message_id = max(state.last_folded_message_id, msg_id)

        parsed: dict[str, Any] | None = None
        try:
            cap = verify_caption(
                caption,
                raw_bytes,
                expected_kind="ev",
                expected_ns=namespace,
            )
            parsed = decode_canonical_json(raw_bytes)
            event = validate_event_dict(parsed, chat_id=chat_id)
            if event.ns != namespace or cap["u"] != event.op_id:
                raise VaultError("integrity", "Namespace ou op_id divergente da legenda.")
        except VaultError as exc:
            device, dseq, op_id, at_ns = _extract_hint_fields(parsed)
            if exc.code == "unsupported_op":
                state.read_only_reason = "unsupported_op"
                _add_quarantine(
                    state,
                    message_id=msg_id,
                    device=device,
                    dseq=dseq,
                    op_id=op_id,
                    reason="unsupported_op",
                    detail=str(exc),
                    body_text=body_text,
                    caption=caption,
                    recorded_at_ns=at_ns,
                    status="quarantined",
                )
            else:
                _add_quarantine(
                    state,
                    message_id=msg_id,
                    device=device,
                    dseq=dseq,
                    op_id=op_id,
                    reason="invalid_event",
                    detail=f"{exc.code}: {exc}",
                    body_text=body_text,
                    caption=caption,
                    recorded_at_ns=at_ns,
                    status="invalid",
                )
            continue

        # §6.2.2: deduplicação idempotente por op_id
        if event.op_id in state.consumed_op_ids:
            state.dispositions[msg_id] = EventDisposition(
                message_id=msg_id,
                status="duplicate",
                reason="duplicate_op_id",
                op_id=event.op_id,
                device=event.device,
                dseq=event.dseq,
            )
            continue

        # §6.2.5: âncora causal F <= base < message_id
        if not (fence_message_id <= event.base < msg_id):
            _add_quarantine(
                state,
                message_id=msg_id,
                device=event.device,
                dseq=event.dseq,
                op_id=event.op_id,
                reason="invalid_event",
                detail=f"invalid_base={event.base};fence={fence_message_id};msg={msg_id}",
                body_text=body_text,
                caption=caption,
                recorded_at_ns=event.at,
                status="invalid",
            )
            continue

        # §6.2.3 e §6.2.4: admissão de dispositivo, sequência e fork
        is_new_device = event.device not in state.devices
        if is_new_device:
            if not (
                event.dseq == 1
                and event.dprev == ""
                and len(event.ops) == 1
                and event.ops[0]["op"] == "hello"
            ):
                _add_quarantine(
                    state,
                    message_id=msg_id,
                    device=event.device,
                    dseq=event.dseq,
                    op_id=event.op_id,
                    reason="unknown_device",
                    detail="expected_hello_dseq_1",
                    body_text=body_text,
                    caption=caption,
                    recorded_at_ns=event.at,
                    status="quarantined",
                )
                continue
        else:
            dev = state.devices[event.device]
            status = dev["status"]
            if status in ("quarantined", "forked", "retired"):
                reason = (
                    "device_fork"
                    if status == "forked"
                    else ("device_retired" if status == "retired" else "device_quarantined")
                )
                _add_quarantine(
                    state,
                    message_id=msg_id,
                    device=event.device,
                    dseq=event.dseq,
                    op_id=event.op_id,
                    reason=reason,
                    detail=f"device_status={status}",
                    body_text=body_text,
                    caption=caption,
                    recorded_at_ns=event.at,
                    status="quarantined",
                )
                continue
            if event.dseq <= dev["dseq"]:
                recorded_op = state.device_op_history.get((event.device, event.dseq))
                if recorded_op == event.op_id:
                    state.dispositions[msg_id] = EventDisposition(
                        message_id=msg_id,
                        status="duplicate",
                        reason="duplicate_device_dseq",
                        op_id=event.op_id,
                        device=event.device,
                        dseq=event.dseq,
                    )
                    continue
                dev["status"] = "forked"
                detail = (
                    f"device={event.device};dseq={event.dseq};"
                    f"existing={recorded_op or ''};incoming={event.op_id}"
                )
                _add_conflict(state, msg_id, 0, "device_fork", None, detail)
                _add_quarantine(
                    state,
                    message_id=msg_id,
                    device=event.device,
                    dseq=event.dseq,
                    op_id=event.op_id,
                    reason="device_fork",
                    detail=detail,
                    body_text=body_text,
                    caption=caption,
                    recorded_at_ns=event.at,
                    status="quarantined",
                )
                continue
            if event.dseq > dev["dseq"] + 1 or event.dprev != dev["last_op"]:
                dev["status"] = "quarantined"
                detail = (
                    f"expected_dseq={dev['dseq'] + 1};got_dseq={event.dseq};"
                    f"expected_dprev={dev['last_op']};got_dprev={event.dprev}"
                )
                _add_quarantine(
                    state,
                    message_id=msg_id,
                    device=event.device,
                    dseq=event.dseq,
                    op_id=event.op_id,
                    reason="device_gap",
                    detail=detail,
                    body_text=body_text,
                    caption=caption,
                    recorded_at_ns=event.at,
                    status="quarantined",
                )
                continue

        # §6.2.6: em mode=single, apenas writer pode executar ops fora de hello/ack/writer
        if (
            state.mode == "single"
            and event.device != state.writer
            and any(op["op"] not in WRITER_EXEMPT_OPS for op in event.ops)
        ):
            _add_quarantine(
                state,
                message_id=msg_id,
                device=event.device,
                dseq=event.dseq,
                op_id=event.op_id,
                reason="not_writer",
                detail=f"writer={state.writer or ''};sender={event.device}",
                body_text=body_text,
                caption=caption,
                recorded_at_ns=event.at,
                status="quarantined",
            )
            continue

        # §6.2.8: registra dispositivo antes das ops (permite ack/hello consistente) e aplica em ordem
        if is_new_device:
            state.devices[event.device] = {
                "hello_msg": msg_id,
                "dseq": 1,
                "last_op": event.op_id,
                "ack_base": 0,
                "status": "active",
            }
        else:
            dev = state.devices[event.device]
            dev["dseq"] = event.dseq
            dev["last_op"] = event.op_id

        for op_index, op in enumerate(event.ops):
            _apply_operation(state, event, msg_id, op_index, op, namespace=namespace)

        state.consumed_op_ids.add(event.op_id)
        state.device_op_history[(event.device, event.dseq)] = event.op_id
        state.dispositions[msg_id] = EventDisposition(
            message_id=msg_id,
            status="applied",
            op_id=event.op_id,
            device=event.device,
            dseq=event.dseq,
        )

        # §6.3: verificação obrigatória de I6, I7 e I8 após cada evento
        violation = _check_structural_invariants(state)
        if violation is not None:
            state.read_only_reason = f"invariant_violation:{violation}"
            break

    return state


def project_with_outbox(
    canonical: FoldState,
    outbox: Sequence[OutboxEntry],
    *,
    namespace: str,
    chat_id: int,
    fence_message_id: int = 1,
) -> FoldState:
    """Calcula o estado especulativo aplicando outbox pendente por dseq sobre S(topo)."""
    pending = sorted(
        (entry for entry in outbox if entry.state != "confirmed"),
        key=lambda entry: entry.dseq,
    )
    cursor = max(canonical.last_folded_message_id, fence_message_id)
    synthetic_events: list[RawConfirmedEvent] = []
    for entry in pending:
        if entry.op_id in canonical.consumed_op_ids:
            continue
        base_hint = 0
        try:
            parsed = decode_canonical_json(entry.body)
            raw_base = parsed.get("base")
            if type(raw_base) is int and raw_base >= 1:
                base_hint = raw_base
        except VaultError:
            pass
        synthetic_msg_id = max(cursor, base_hint) + 1
        cursor = synthetic_msg_id
        synthetic_events.append(
            RawConfirmedEvent(
                message_id=synthetic_msg_id,
                caption=entry.caption,
                body=entry.body,
            )
        )
    if not synthetic_events:
        return canonical.clone()
    return fold_events(
        synthetic_events,
        namespace=namespace,
        chat_id=chat_id,
        fence_message_id=fence_message_id,
        genesis=canonical,
    )


def _topological_node_order(nodes: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    ordered: list[dict[str, Any]] = []
    visited: set[str] = set()

    def _visit(node_id: str) -> None:
        if node_id in visited:
            return
        node = nodes[node_id]
        parent_id = node["parent_id"]
        if parent_id is not None and parent_id in nodes:
            _visit(parent_id)
        visited.add(node_id)
        ordered.append(node)

    for node_id in sorted(nodes):
        _visit(node_id)
    return ordered


def materialize_projection(
    db: sqlite3.Connection,
    canonical: FoldState,
    speculative: FoldState,
) -> None:
    """Materializa estado especulativo e metadados canônicos atomicamente no SQLite."""
    # Remove apenas nós ready; transfer/volume permanecem preservados sem cascata (ponto A4).
    db.execute("DELETE FROM node WHERE state='ready'")

    # Reconcilia nós uploading remanescentes para evitar conflito de FK ou índice sibling.
    active_keys_by_parent: dict[str | None, set[str]] = {}
    for node in speculative.nodes.values():
        if node["trashed_at"] is None:
            active_keys_by_parent.setdefault(node["parent_id"], set()).add(name_key(node["name"]))

    uploading_rows = db.execute(
        "SELECT id, parent_id, name, trashed_at FROM node WHERE state='uploading' ORDER BY id"
    ).fetchall()
    for row in uploading_rows:
        uid = row["id"]
        if uid in speculative.nodes or uid in speculative.tombstones:
            db.execute("DELETE FROM node WHERE id=?", (uid,))
            continue
        parent_id = row["parent_id"]
        new_parent = parent_id
        if parent_id is not None and parent_id not in speculative.nodes:
            new_parent = speculative.rescue(parent_id)
        new_name = row["name"]
        if row["trashed_at"] is None:
            used = active_keys_by_parent.setdefault(new_parent, set())
            if name_key(new_name) in used:
                k = 2
                while True:
                    candidate = collision_candidate_name(row["name"], k)
                    if name_key(candidate) not in used:
                        new_name = candidate
                        break
                    k += 1
            used.add(name_key(new_name))
        if new_parent != parent_id or new_name != row["name"]:
            db.execute(
                "UPDATE node SET parent_id=?, name=?, name_key=? WHERE id=?",
                (new_parent, new_name, name_key(new_name), uid),
            )

    # Insere nós ready em ordem topológica; triggers node_insert atualizam node_fts.
    for node in _topological_node_order(speculative.nodes):
        manifest_json = encode_canonical(node["manifest"]) if node["manifest"] is not None else None
        db.execute(
            "INSERT INTO node("
            "id, parent_id, kind, name, name_key, size, sha256, mime, state, manifest, "
            "favorite, trashed_at, created_at, modified_at, opened_at, "
            "source_created_at, source_modified_at, telegram_message_at, integrity, "
            "rev, content_rev"
            ") VALUES(?,?,?,?,?,?,?,?, 'ready', ?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                node["id"],
                node["parent_id"],
                node["kind"],
                node["name"],
                name_key(node["name"]),
                node["size"],
                node["sha256"],
                node["mime"],
                manifest_json,
                1 if node["favorite"] else 0,
                node["trashed_at"],
                node["created_at"],
                node["modified_at"],
                node["opened_at"],
                node["source_created_at"],
                node["source_modified_at"],
                node["telegram_message_at"],
                node["integrity"],
                node["rev"],
                node["content_rev"],
            ),
        )

    db.execute("DELETE FROM sync_tombstone")
    for node_id in sorted(speculative.tombstones):
        tomb = speculative.tombstones[node_id]
        db.execute(
            "INSERT INTO sync_tombstone(node_id, message_id, parent_id, volumes) VALUES(?,?,?,?)",
            (
                node_id,
                tomb["msg"],
                tomb["parent"],
                json.dumps(tomb["volumes"], separators=(",", ":")),
            ),
        )

    db.execute("DELETE FROM sync_conflict")
    for conflict in speculative.conflicts:
        db.execute(
            "INSERT INTO sync_conflict(message_id, op_index, code, node_id, detail) "
            "VALUES(?,?,?,?,?)",
            (
                conflict["msg"],
                conflict["index"],
                conflict["code"],
                conflict["node"],
                conflict["detail"],
            ),
        )

    db.execute("DELETE FROM sync_device")
    for dev_id in sorted(canonical.devices):
        dev = canonical.devices[dev_id]
        db.execute(
            "INSERT INTO sync_device(device, label, hello_msg, dseq, last_op, ack_base, status) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                dev_id,
                canonical.device_labels.get(dev_id, ""),
                dev["hello_msg"],
                dev["dseq"],
                dev["last_op"],
                dev["ack_base"],
                dev["status"],
            ),
        )

    db.execute("DELETE FROM sync_quarantine")
    for rec in canonical.quarantine:
        db.execute(
            "INSERT OR REPLACE INTO sync_quarantine("
            "message_id, device, dseq, op_id, reason, detail, body, caption, recorded_at_ns"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                rec.message_id,
                rec.device,
                rec.dseq,
                rec.op_id,
                rec.reason,
                rec.detail,
                rec.body,
                rec.caption,
                rec.recorded_at_ns,
            ),
        )

    db.execute(
        "UPDATE sync_state SET "
        "mode=?, writer_device=?, last_folded_message_id=?, "
        "watermark_message_id=MAX(watermark_message_id, ?), "
        "read_only_reason=? "
        "WHERE id=1",
        (
            canonical.mode,
            canonical.writer,
            canonical.last_folded_message_id,
            canonical.last_folded_message_id,
            canonical.read_only_reason,
        ),
    )
