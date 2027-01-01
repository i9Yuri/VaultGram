"""Política local de retenção da lixeira, em nanossegundos Unix UTC."""

import sqlite3
from collections import defaultdict
from dataclasses import dataclass

from .contracts import Config, VaultError
from .purge import PurgePlan, plan_purge

TRASH_RETENTION_NS = 30 * 86_400 * 10**9


@dataclass(frozen=True)
class TrashRetention:
    node_id: str
    expires_at_ns: int
    remaining_ns: int

    @property
    def eligible(self) -> bool:
        return self.remaining_ns == 0


def _retention_tree(db: sqlite3.Connection, now_ns: int):
    children = defaultdict(list)
    states = {}
    for row in db.execute("SELECT id,parent_id,state,trashed_at FROM node ORDER BY id"):
        children[row["parent_id"]].append(row["id"])
        states[row["id"]] = row

    entries = []
    due = set()
    ordered = []
    stack = [(node_id, None) for node_id in reversed(children[None])]
    while stack:
        node_id, inherited = stack.pop()
        node = states[node_id]
        ordered.append(node_id)
        own = node["trashed_at"]
        if own is not None and type(own) is not int:
            raise VaultError("integrity", "Data de envio à lixeira inválida.")
        # Um item descartado separadamente conserva seu prazo, mesmo sob uma pasta mais antiga.
        stamp = inherited if own is None else own if inherited is None else max(inherited, own)
        if stamp is not None and node["state"] == "ready":
            deadline = stamp + TRASH_RETENTION_NS
            entry = TrashRetention(node_id, deadline, max(0, deadline - now_ns))
            entries.append(entry)
            if entry.eligible:
                due.add(node_id)
        stack.extend((child, stamp) for child in reversed(children[node_id]))

    # Só uma subárvore inteira vencida pode ser entregue ao planejador recursivo.
    complete = set()
    for node_id in reversed(ordered):
        if node_id in due and all(child in complete for child in children[node_id]):
            complete.add(node_id)
    roots = [
        node_id
        for node_id in ordered
        if node_id in complete and states[node_id]["parent_id"] not in complete
    ]
    return tuple(entries), children, complete, roots


def trash_retention(db: sqlite3.Connection, now_ns: int) -> tuple[TrashRetention, ...]:
    return _retention_tree(db, now_ns)[0]


def require_expired(db: sqlite3.Connection, now_ns: int, node_ids: tuple[str, ...]) -> None:
    complete = _retention_tree(db, now_ns)[2]
    if not complete.issuperset(node_ids):
        raise VaultError("purge_stale", "A seleção já não cumpre o prazo de retenção da lixeira.")


def plan_retention(db: sqlite3.Connection, config: Config, now_ns: int) -> PurgePlan | None:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if "sync_state" in tables:
        row = db.execute("SELECT fence_message_id, mode FROM sync_state WHERE id=1").fetchone()
        if row is not None and (row["fence_message_id"] is not None or row["mode"] == "multi"):
            return None
    _, children, _, roots = _retention_tree(db, now_ns)
    if not roots:
        return None
    preview = plan_purge(db, config, roots)
    if not preview.blockers:
        return preview
    if any(item.node_id is None and item.message_id is None for item in preview.blockers):
        return None

    # Isola bloqueios por grupos antes de descer para os filhos de uma pasta impedida.
    safe = []
    stack = [(tuple(roots), preview)]
    while stack:
        ids, cached = stack.pop()
        branch = cached if cached is not None else plan_purge(db, config, ids)
        if not branch.blockers:
            safe.append((ids, branch))
        elif len(ids) > 1:
            middle = len(ids) // 2
            stack.extend(((ids[middle:], None), (ids[:middle], None)))
        elif children[ids[0]]:
            stack.append((tuple(children[ids[0]]), None))
    if not safe:
        return None
    first = safe[0][1]
    if len(safe) == 1:
        return first
    merged = plan_purge(db, config, tuple(node_id for ids, _ in safe for node_id in ids))
    return first if merged.blockers else merged
