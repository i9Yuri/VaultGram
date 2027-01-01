"""Planejamento local de remoção definitiva de volumes."""

import json
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from vaultgram.poc.events import build_caption, parse_caption

from .catalog import Catalog
from .contracts import Config, MessageRef, VaultError
from .remote import HEX, UUID, valid_copy_caption, validate_file_record, volume_caption
from .transfers import ACTIVE


@dataclass(frozen=True)
class PurgeBlocker:
    code: str
    node_id: str | None = None
    message_id: int | None = None


@dataclass(frozen=True)
class PurgeVolume:
    ref: MessageRef
    caption: str
    size: int
    sha256: str


@dataclass(frozen=True)
class PurgePlan:
    chat_id: int
    namespace: str
    node_ids: tuple[str, ...]
    file_count: int
    folder_count: int
    volume_count: int
    logical_size: int
    shared_volumes: tuple[MessageRef, ...]
    candidates: tuple[PurgeVolume, ...]
    blockers: tuple[PurgeBlocker, ...]
    # A intenção original precisa sobreviver à expansão da seleção.
    selection: tuple[str, ...] | None = field(default=None, compare=False, repr=False)


def _selection(db, node_ids, blockers):
    nodes = {row["id"]: row for row in db.execute("SELECT * FROM node")}
    children = defaultdict(list)
    for row in nodes.values():
        children[row["parent_id"]].append(row["id"])

    trashed = set()
    visited = set()
    stack = [(node_id, False) for node_id in children[None]]
    while stack:
        node_id, inherited = stack.pop()
        visited.add(node_id)
        in_trash = inherited or nodes[node_id]["trashed_at"] is not None
        if in_trash:
            trashed.add(node_id)
        stack.extend((child, in_trash) for child in children[node_id])
    if len(visited) != len(nodes) or any(
        children[node_id] and node["kind"] != "folder" for node_id, node in nodes.items()
    ):
        blockers.add(PurgeBlocker("invalid_hierarchy"))

    selected = set()
    stack = list(trashed if node_ids is None else set(node_ids))
    while stack:
        node_id = stack.pop()
        if node_id in selected:
            continue
        if node_id not in trashed:
            code = "outside_trash" if node_id in nodes else "missing"
            blockers.add(PurgeBlocker(code, node_id))
            continue
        selected.add(node_id)
        stack.extend(children[node_id])
    return nodes, selected


def _stored_ref(raw: str, chat_id: int) -> MessageRef:
    ref = MessageRef(**json.loads(raw))
    if (
        type(ref.chat_id) is not int
        or ref.chat_id != chat_id
        or type(ref.message_id) is not int
        or ref.message_id <= 0
        or not isinstance(ref.unique_id, str)
        or not ref.unique_id
    ):
        raise ValueError
    return ref


def _require_storage_identity(db: sqlite3.Connection, config: Config) -> None:
    Catalog.check_storage_identity(db, config.identity)


def _node_manifest(node, chat_id: int) -> dict:
    raw = json.loads(node["manifest"])
    validate_file_record(node, raw, chat_id)
    return raw


def _publication_protection(db, config, nodes, blockers):
    protected = set()
    uncertain = set()
    for (message_id,) in db.execute(
        "SELECT remote_message_id FROM journal WHERE remote_message_id IS NOT NULL"
    ):
        if type(message_id) is int and message_id > 0:
            protected.add(message_id)
        else:
            blockers.add(PurgeBlocker("invalid_journal_reference"))

    for key, value in db.execute(
        "SELECT key,value FROM meta WHERE key GLOB 'send:*' OR key GLOB 'flight:*'"
    ):
        marker, caption = key.split(":", 1)
        if marker == "send" and value:
            try:
                protected.add(_stored_ref(value, config.chat_id).message_id)
            except (TypeError, ValueError, RecursionError):
                blockers.add(PurgeBlocker("invalid_publication_reference"))
            continue

        try:
            cap = parse_caption(caption) or {}
        except RecursionError:
            cap = {}
        owner = cap.get("u")
        digest = cap.get("h")
        if (
            isinstance(owner, str)
            and cap.get("ns") == config.namespace
            and cap.get("t") in ("ev", "ckpt")
            and isinstance(digest, str)
            and HEX.fullmatch(digest)
        ):
            blockers.add(PurgeBlocker("sync_v2_uncertain"))
            continue
        if (
            isinstance(owner, str)
            and owner in nodes
            and nodes[owner]["kind"] == "file"
            and isinstance(digest, str)
            and HEX.fullmatch(digest)
            and (
                (cap.get("t") == "manifest" and cap.get("ns") == config.namespace)
                or valid_copy_caption(caption, cap, config.namespace)
                or (
                    marker == "flight"
                    and type(cap.get("i")) is int
                    and type(cap.get("n")) is int
                    and 0 <= cap["i"] < cap["n"]
                    and caption == build_caption(owner, cap["i"], cap["n"], digest)
                )
            )
            and (marker != "flight" or owner == value)
        ):
            uncertain.add(owner)
        else:
            # Uma publicação sem dono atribuível pode afetar o catálogo inteiro.
            blockers.add(PurgeBlocker("publication_uncertain"))
    return protected, uncertain


def _volume_plan(db, config, nodes, selected, blockers):
    # A chave é o ID da mensagem dentro do canal autorizado. UID não identifica uma mensagem.
    manifests = defaultdict(dict)
    checkpoints = defaultdict(dict)
    targets = set()
    imported = set()
    for node_id, node in nodes.items():
        if node["kind"] != "file":
            continue
        if node["manifest"] is None and node["state"] == "uploading":
            continue
        try:
            raw = _node_manifest(node, config.chat_id)
        except (VaultError, ValueError, TypeError, RecursionError):
            blockers.add(PurgeBlocker("invalid_manifest", node_id))
            continue
        for vol in raw["volumes"]:
            message_id = vol["msg"]
            if node_id in selected:
                targets.add(message_id)
            if "import_key" in raw:
                imported.add(message_id)
                continue
            ref = MessageRef(config.chat_id, message_id, vol["uid"])
            caption = volume_caption(raw, vol["i"])
            manifests[message_id][node_id] = (
                vol["i"],
                PurgeVolume(ref, caption, vol["size"], vol["sha256"]),
            )

    for row in db.execute("SELECT * FROM volume"):
        owner = row["node_id"]
        if row["ref"] is None:
            if owner in selected:
                blockers.add(PurgeBlocker("unconfirmed_volume", owner))
            continue
        try:
            ref = _stored_ref(row["ref"], config.chat_id)
        except (TypeError, ValueError, RecursionError):
            blockers.add(PurgeBlocker("invalid_checkpoint_reference", owner))
            continue
        checkpoints[ref.message_id].setdefault(owner, []).append(
            (row["idx"], ref, row["size"], row["sha256"])
        )
        if owner in selected:
            targets.add(ref.message_id)

    protected, uncertain = _publication_protection(db, config, nodes, blockers)
    for owner in selected & uncertain:
        blockers.add(PurgeBlocker("publication_uncertain", owner))

    shared = []
    candidates = []
    for message_id in sorted(targets):
        claims = manifests[message_id]
        records = checkpoints[message_id]
        owners = claims.keys() | records.keys()
        identities = {(vol.ref, vol.size, vol.sha256) for _, vol in claims.values()}
        identities.update(
            (ref, size, digest) for rows in records.values() for _, ref, size, digest in rows
        )
        if len(identities) != 1:
            blockers.add(PurgeBlocker("reference_conflict", message_id=message_id))
            continue
        if message_id in protected or message_id in imported:
            blockers.add(PurgeBlocker("recovery_metadata", message_id=message_id))
            continue
        if owners - selected:
            shared.append(next(iter(identities))[0])
            continue

        # Uma prova local liga a mensagem ao índice, conteúdo e legenda do upload original.
        if len(records) == 1:
            owner, rows = next(iter(records.items()))
            if owner in claims:
                index, vol = claims[owner]
                if rows == [(index, vol.ref, vol.size, vol.sha256)]:
                    candidates.append(vol)
                    continue
        blockers.add(PurgeBlocker("ownership_unknown", message_id=message_id))

    return len(targets), tuple(shared), tuple(candidates)


def plan_purge(
    db: sqlite3.Connection, config: Config, node_ids: Sequence[str] | None = None
) -> PurgePlan:
    """Lê uma visão transacional do catálogo. None seleciona toda a lixeira."""
    _require_storage_identity(db, config)

    blockers: set[PurgeBlocker] = set()
    selection = None if node_ids is None else tuple(sorted(set(node_ids)))
    nodes, selected = _selection(db, selection, blockers)
    files = [nodes[node_id] for node_id in selected if nodes[node_id]["kind"] == "file"]
    volume_count, shared, candidates = 0, (), ()
    if selected:
        for node_id in selected:
            node = nodes[node_id]
            if node["state"] != "ready":
                blockers.add(PurgeBlocker("incomplete_node", node_id))
            if not UUID.fullmatch(node_id) or (node["kind"] == "file" and node["size"] is None):
                blockers.add(PurgeBlocker("invalid_node", node_id))
        for (node_id,) in db.execute(
            "SELECT DISTINCT node_id FROM transfer WHERE state IN (?,?,?,?,?)", (*ACTIVE, "failed")
        ):
            if node_id in selected:
                blockers.add(PurgeBlocker("transfer_pending", node_id))
        volume_count, shared, candidates = _volume_plan(db, config, nodes, selected, blockers)

    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if "sync_state" in tables:
        sync_row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
        if sync_row is not None and (
            sync_row["fence_message_id"] is not None
            or sync_row["mode"] == "multi"
            or sync_row["read_only_reason"] is not None
        ):
            blockers.add(PurgeBlocker("sync_v2_purge_disabled"))
        if (
            "sync_quarantine" in tables
            and db.execute("SELECT 1 FROM sync_quarantine LIMIT 1").fetchone()
        ):
            blockers.add(PurgeBlocker("sync_v2_purge_disabled"))
        if (
            "sync_device" in tables
            and db.execute(
                "SELECT 1 FROM sync_device WHERE status IN ('quarantined','forked') LIMIT 1"
            ).fetchone()
        ):
            blockers.add(PurgeBlocker("sync_v2_purge_disabled"))

    return PurgePlan(
        chat_id=config.chat_id,
        namespace=config.namespace,
        node_ids=tuple(sorted(selected)),
        selection=selection,
        file_count=len(files),
        folder_count=len(selected) - len(files),
        volume_count=volume_count,
        logical_size=sum(row["size"] or 0 for row in files),
        shared_volumes=shared,
        candidates=() if blockers else candidates,
        blockers=tuple(
            sorted(blockers, key=lambda b: (b.code, b.node_id or "", b.message_id or 0))
        ),
    )
