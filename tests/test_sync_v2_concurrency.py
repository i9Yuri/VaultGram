"""Suíte de concorrência, recuperação (S1–S26) e fuzzing determinístico do sync v2."""

from __future__ import annotations

import json
import random
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

from vaultgram.core.catalog import encode
from vaultgram.core.contracts import (
    Config,
    MessageRef,
    OutboxEntry,
    RemoteDocument,
    SyncCheckpoint,
    SyncFence,
    VaultError,
)
from vaultgram.core.orphans import evaluate_v2_gc_blockers, plan_orphans, require_no_remote_claim
from vaultgram.core.purge import PurgeVolume
from vaultgram.core.service import VaultService
from vaultgram.core.sync_engine import (
    FoldState,
    RawConfirmedEvent,
    fold_events,
    fold_state_from_checkpoint,
    project_with_outbox,
)
from vaultgram.core.sync_v2 import (
    checkpoint_caption,
    collision_candidate_name,
    compute_state_hash,
    conflict_copy_name,
    decode_canonical_json,
    decode_checkpoint,
    decode_event,
    decode_fence,
    derive,
    derive_conflict_id,
    encode_canonical,
    encode_event,
    encode_fence,
    name_key,
    sha256_hex,
    split_name,
)
from vaultgram.poc.policy import Forbidden, Policy

CHAT_ID = -100777
OTHER_CHAT_ID = -100888
NS = "sync-v2-sim"
OTHER_NS = "other-ns"
BASE_AT = 1_767_225_600_000_000_000
HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64
GOLDEN_PATH = Path(__file__).parent / "fixtures" / "sync_v2_golden_vectors.json"
FUZZ_SCHEDULES = 1000


class FakeClock:
    def __init__(self, start_ns: int = BASE_AT):
        self.now_ns = start_ns

    def __call__(self) -> int:
        return self.now_ns

    def advance_seconds(self, seconds: int) -> None:
        self.now_ns += seconds * 10**9


class SharedChannelHub:
    """Canal compartilhado em memória com contador global de message_id e injeção de falhas."""

    def __init__(self, chat_id: int = CHAT_ID):
        self.chat_id = chat_id
        self.data: dict[int, tuple[RemoteDocument, bytes]] = {}
        self.send_counts: Counter[str] = Counter()
        self.lock = threading.Lock()
        self.deleted: list[int] = []

    def append(self, caption: str, raw: bytes) -> RemoteDocument:
        with self.lock:
            self.send_counts[caption] += 1
            mid = max(self.data, default=0) + 1
            doc = RemoteDocument(MessageRef(self.chat_id, mid, f"uid-{mid}"), caption, len(raw))
            self.data[mid] = (doc, raw)
            return doc

    def inject_raw(self, caption: str, raw: bytes) -> RemoteDocument:
        return self.append(caption, raw)

    def client(self, *, reverse: bool = False, shuffle_seed: int | None = None) -> ClientTransport:
        return ClientTransport(self, reverse=reverse, shuffle_seed=shuffle_seed)


class ClientTransport:
    """Visão por cliente sobre o SharedChannelHub (partição, visibilidade e perda de resposta)."""

    environment = "simulation"

    def __init__(
        self,
        hub: SharedChannelHub,
        *,
        reverse: bool = False,
        shuffle_seed: int | None = None,
    ):
        self.hub = hub
        self.chat_id = hub.chat_id
        self.offline = False
        self.hidden_ids: set[int] = set()
        self.hidden_captions: set[str] = set()
        self.accept_then_fail = False
        self.hide_last_sent = False
        self.reject_next_send = False
        self.reverse = reverse
        self.shuffle_seed = shuffle_seed

    def send(self, path, caption, progress):
        if self.offline:
            raise VaultError("network", "Cliente offline.")
        if self.reject_next_send:
            self.reject_next_send = False
            raise VaultError("send_rejected", "Envio rejeitado antes da aceitação.")
        raw = path.read_bytes()
        doc = self.hub.append(caption, raw)
        if self.hide_last_sent:
            self.hidden_ids.add(doc.ref.message_id)
            self.hidden_captions.add(caption)
            self.hide_last_sent = False
        if self.accept_then_fail:
            self.accept_then_fail = False
            raise VaultError("network", "Resposta perdida após envio efetivo.")
        progress(len(raw), len(raw))
        return doc

    def download(self, ref, caption, dest, progress):
        if self.offline:
            raise VaultError("network", "Cliente offline.")
        with self.hub.lock:
            if ref.chat_id != self.chat_id or ref.message_id not in self.hub.data:
                raise VaultError("remote_missing", "Documento ausente.")
            doc, raw = self.hub.data[ref.message_id]
        if doc.ref != ref or doc.caption != caption:
            raise VaultError("remote_identity", "Documento divergente.")
        dest.write_bytes(raw)
        progress(len(raw), len(raw))

    def documents(self):
        if self.offline:
            raise VaultError("network", "Cliente offline.")
        with self.hub.lock:
            items = [
                doc
                for mid, (doc, _) in sorted(self.hub.data.items())
                if mid not in self.hidden_ids and doc.caption not in self.hidden_captions
            ]
        if self.shuffle_seed is not None:
            random.Random(self.shuffle_seed).shuffle(items)
        elif self.reverse:
            items.reverse()
        yield from items

    def find(self, caption):
        return next((doc for doc in self.documents() if doc.caption == caption), None)

    def get_document(self, chat_id: int, message_id: int):
        with self.hub.lock:
            if chat_id != self.chat_id or message_id not in self.hub.data:
                return None
            return self.hub.data[message_id][0]

    def delete_document(self, expected: RemoteDocument):
        with self.hub.lock:
            self.hub.deleted.append(expected.ref.message_id)
            self.hub.data.pop(expected.ref.message_id, None)


def _id(seed: int) -> str:
    return f"{seed:032x}"


def _config(ns: str = NS, volume_size: int = 16) -> Config:
    return Config(CHAT_ID, ns, volume_size=volume_size)


def _service(
    db_path: Path, transport: ClientTransport, clock: FakeClock, *, ns: str = NS
) -> VaultService:
    return VaultService(db_path, transport, _config(ns), clock_ns=clock)


def _manifest(
    node_id: str,
    *,
    vol_msg: int = 900,
    size: int = 128,
    sha: str | None = HASH_A,
    storage: str | None = None,
    import_ns: str = NS,
    name: str | None = None,
) -> dict:
    doc: dict = {
        "v": 1,
        "type": "file",
        "id": node_id,
        "size": size,
        "sha256": sha,
        "volume_size": 2_000_000_000,
        "volumes": [
            {
                "i": 0,
                "size": size,
                "sha256": sha,
                "chat": CHAT_ID,
                "msg": vol_msg,
                "uid": f"vol-{vol_msg}",
            }
        ],
    }
    if storage == "telegram":
        doc["storage"] = "telegram"
        doc["import_key"] = "9" * 64
        doc["import_ns"] = import_ns
        doc["telegram_date"] = 1_767_225_600
    if name is not None:
        doc["name"] = name
    return doc


def _canonical_dict(svc: VaultService) -> dict:
    with svc._catalog.transaction() as db:
        raw = db.execute("SELECT value FROM meta WHERE key='sync_v2_canonical'").fetchone()[0]
    return decode_canonical_json(raw)


def _canonical_hash(svc: VaultService) -> str:
    return compute_state_hash(_canonical_dict(svc))


def _assert_state_invariants(state: FoldState) -> None:
    """Verifica I6 (acíclica/enraizada), I7 (name_key único ativo), I8 (pais pastas) e I10."""
    assert state.read_only_reason is None, f"read_only_reason={state.read_only_reason}"
    assert set(state.nodes).isdisjoint(state.tombstones), "I10: tombstone presente em nodes"
    siblings: dict[tuple[str | None, str], str] = {}
    for nid, node in state.nodes.items():
        pid = node["parent_id"]
        if pid is not None:
            parent = state.nodes.get(pid)
            assert parent is not None and parent["kind"] == "folder", f"I8: pai inválido {pid}"
        seen: set[str] = {nid}
        cur = pid
        while cur is not None:
            assert cur not in seen, f"I6: ciclo em {nid}"
            seen.add(cur)
            pnode = state.nodes.get(cur)
            assert pnode is not None, f"I6/I8: ancestral ausente {cur}"
            cur = pnode["parent_id"]
        if node["trashed_at"] is None:
            key = (pid, name_key(node["name"]))
            assert key not in siblings, f"I7: colisão {key} entre {siblings[key]} e {nid}"
            siblings[key] = nid


def _assert_service_invariants(svc: VaultService) -> FoldState:
    data = _canonical_dict(svc)
    state = FoldState(
        nodes={n["id"]: n for n in data["nodes"]},
        tombstones=data["tombstones"],
        devices=data["devices"],
        writer=data["writer"],
        mode=data["mode"],
        conflicts=data["conflicts"],
        read_only_reason=svc.sync_state().read_only_reason,
    )
    _assert_state_invariants(state)
    return state


def _bootstrap_two_clients(
    tmp_path: Path,
    *,
    mode: str = "multi",
) -> tuple[
    SharedChannelHub, FakeClock, ClientTransport, ClientTransport, VaultService, VaultService
]:
    hub = SharedChannelHub()
    clock = FakeClock()
    ta = hub.client()
    tb = hub.client()
    svc_a = _service(tmp_path / "a.db", ta, clock)
    svc_b = _service(tmp_path / "b.db", tb, clock)
    svc_a.migrate_to_sync_v2(label="A")
    assert svc_a.sync_state().mode == "single"
    svc_b.pull_sync_v2()
    svc_b.enqueue_sync_event([{"op": "hello", "label": "B"}])
    svc_b.publish_outbox()
    if mode == "multi":
        svc_a.enqueue_sync_event([{"op": "mode", "value": "multi"}])
        svc_a.publish_outbox()
    svc_a.pull_sync_v2()
    svc_b.pull_sync_v2()
    return hub, clock, ta, tb, svc_a, svc_b


def _sync_both(svc_a: VaultService, svc_b: VaultService) -> None:
    svc_a.publish_outbox()
    svc_b.publish_outbox()
    svc_a.pull_sync_v2()
    svc_b.pull_sync_v2()


def _make_raw_event(
    *,
    msg_id: int,
    op_id: str,
    device: str,
    dseq: int,
    dprev: str,
    base: int,
    at: int,
    ops: list[dict],
    ns: str = NS,
) -> RawConfirmedEvent:
    raw, cap = encode_event(
        {
            "v": 2,
            "t": "ev",
            "ns": ns,
            "op_id": op_id,
            "device": device,
            "dseq": dseq,
            "dprev": dprev,
            "base": base,
            "at": at,
            "ops": ops,
        },
        chat_id=CHAT_ID,
    )
    return RawConfirmedEvent(message_id=msg_id, caption=cap, body=raw)


def _upload_v1_file(svc: VaultService, tmp_path: Path, name: str, data: bytes) -> str:
    src = tmp_path / name
    src.write_bytes(data)
    tid = svc.enqueue_upload(src)
    assert svc.run_ready()[0].state == "done"
    return svc.transfer(tid).node_id


def _last_rev(svc: VaultService, node_id: str) -> str:
    nodes = {n["id"]: n for n in _canonical_dict(svc)["nodes"]}
    return nodes[node_id]["rev"]


def _last_content_rev(svc: VaultService, node_id: str) -> str:
    nodes = {n["id"]: n for n in _canonical_dict(svc)["nodes"]}
    return nodes[node_id]["content_rev"]


# ---------------------------------------------------------------------------
# Cenários obrigatórios S1–S26
# ---------------------------------------------------------------------------


def test_s01_sequential_edits_converge(tmp_path):
    _, clock, _, _, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        f1 = _id(101)
        doc1 = _id(102)
        svc_a.enqueue_sync_event([{"op": "mkdir", "node": f1, "parent": None, "name": "Projetos"}])
        _sync_both(svc_a, svc_b)
        clock.advance_seconds(1)
        svc_b.enqueue_sync_event(
            [
                {
                    "op": "put_file",
                    "node": doc1,
                    "parent": f1,
                    "name": "Plano.pdf",
                    "mime": "application/pdf",
                    "manifest": _manifest(doc1, vol_msg=501),
                    "integrity": "known",
                    "telegram_message_at": None,
                }
            ]
        )
        _sync_both(svc_a, svc_b)
        svc_a.enqueue_sync_event([{"op": "rename", "node": doc1, "name": "Plano v2.pdf"}])
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        _assert_service_invariants(svc_a)
        assert svc_a.get(doc1).name == "Plano v2.pdf"
        assert svc_b.get(doc1).name == "Plano v2.pdf"


def test_s02_partition_50_ops_each_offline_and_reconnect(tmp_path):
    _, clock, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        root_folders = [_id(1), _id(2), _id(3)]
        shared_file = _id(4)
        svc_a.enqueue_sync_event(
            [
                {"op": "mkdir", "node": root_folders[0], "parent": None, "name": "Base0"},
                {"op": "mkdir", "node": root_folders[1], "parent": None, "name": "Base1"},
                {"op": "mkdir", "node": root_folders[2], "parent": None, "name": "Base2"},
                {
                    "op": "put_file",
                    "node": shared_file,
                    "parent": root_folders[0],
                    "name": "Compartilhado.bin",
                    "mime": None,
                    "manifest": _manifest(shared_file, vol_msg=1001, sha=HASH_A),
                    "integrity": "known",
                    "telegram_message_at": None,
                },
            ]
        )
        _sync_both(svc_a, svc_b)
        shared_content_rev = _last_content_rev(svc_a, shared_file)

        # Partição offline: A e B executam 50 operações aleatórias cada.
        ta.offline = True
        tb.offline = True
        rng_a = random.Random(101)
        rng_b = random.Random(202)
        expected_content_vols: set[int] = {1001}

        for client_label, svc, rng, id_base, vol_base in (
            ("A", svc_a, rng_a, 1000, 2000),
            ("B", svc_b, rng_b, 5000, 6000),
        ):
            folders = list(root_folders)
            files = [shared_file]
            for step in range(50):
                clock.advance_seconds(1)
                action = rng.choice(
                    ["mkdir", "put_file", "rename", "move", "trash", "restore", "favorite", "open"]
                )
                if step == 0:
                    vol_msg = vol_base + step
                    expected_content_vols.add(vol_msg)
                    svc.enqueue_sync_event(
                        [
                            {
                                "op": "set_content",
                                "node": shared_file,
                                "expect": shared_content_rev,
                                "manifest": _manifest(shared_file, vol_msg=vol_msg, sha=HASH_B),
                            }
                        ]
                    )
                elif action == "mkdir":
                    nid = _id(id_base + step)
                    parent = rng.choice([None, *folders])
                    svc.enqueue_sync_event(
                        [
                            {
                                "op": "mkdir",
                                "node": nid,
                                "parent": parent,
                                "name": f"Pasta-{step % 5}",
                            }
                        ]
                    )
                    folders.append(nid)
                elif action == "put_file":
                    nid = _id(id_base + step)
                    vol_msg = vol_base + step
                    expected_content_vols.add(vol_msg)
                    parent = rng.choice([None, *folders])
                    svc.enqueue_sync_event(
                        [
                            {
                                "op": "put_file",
                                "node": nid,
                                "parent": parent,
                                "name": f"Arq-{step % 4}.pdf",
                                "mime": "application/pdf",
                                "manifest": _manifest(nid, vol_msg=vol_msg, sha=HASH_A),
                                "integrity": "known",
                                "telegram_message_at": None,
                            }
                        ]
                    )
                    files.append(nid)
                elif action == "rename":
                    target = rng.choice([*folders, *files])
                    svc.enqueue_sync_event(
                        [
                            {
                                "op": "rename",
                                "node": target,
                                "name": f"Ren-{client_label}-{step % 6}.dat",
                            }
                        ]
                    )
                elif action == "move":
                    target = rng.choice([*folders, *files])
                    dest = rng.choice([None, *folders])
                    svc.enqueue_sync_event([{"op": "move", "node": target, "parent": dest}])
                elif action == "trash":
                    target = rng.choice([*folders, *files])
                    svc.enqueue_sync_event([{"op": "trash", "node": target}])
                elif action == "restore":
                    target = rng.choice([*folders, *files])
                    svc.enqueue_sync_event([{"op": "restore", "node": target}])
                elif action == "favorite":
                    target = rng.choice([*folders, *files])
                    svc.enqueue_sync_event(
                        [{"op": "favorite", "node": target, "value": bool(step % 2)}]
                    )
                else:
                    target = rng.choice([*folders, *files])
                    svc.enqueue_sync_event([{"op": "open", "node": target}])

        # Reconexão: ambos publicam e reconciliam.
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)
        svc_a.pull_sync_v2()
        svc_b.pull_sync_v2()

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)

        # I5: todo put_file e set_content aceito permanece presente (exceto volume substituído
        # explicitamente por set_content com expect válido).
        present_vols: set[int] = set()
        for node in state.nodes.values():
            if isinstance(node["manifest"], dict):
                present_vols.update(v["msg"] for v in node["manifest"]["volumes"])
        for tomb in state.tombstones.values():
            present_vols.update(tomb["volumes"])
        superseded_vols = {1001}  # substituído in-place pelo primeiro set_content com expect válido
        assert (expected_content_vols - superseded_vols).issubset(present_vols)
        # Ambos os set_content concorrentes (2000 e 6000) devem permanecer preservados.
        assert {2000, 6000}.issubset(present_vols)

        # I11: todas as âncoras causais respeitam F <= base < message_id.
        fence_msg = svc_a.sync_state().fence_message_id
        with svc_a._catalog.transaction() as db:
            for row in db.execute("SELECT message_id, base, status FROM sync_event"):
                if row["status"] == "applied":
                    assert fence_msg <= row["base"] < row["message_id"]


def test_s03_lost_response_recovers_via_find_without_duplication(tmp_path):
    hub = SharedChannelHub()
    clock = FakeClock()
    t = hub.client()
    with _service(tmp_path / "a.db", t, clock) as svc:
        svc.migrate_to_sync_v2(label="A")
        f1, f2 = _id(1), _id(2)
        e1 = svc.enqueue_sync_event([{"op": "mkdir", "node": f1, "parent": None, "name": "Um"}])
        e2 = svc.enqueue_sync_event([{"op": "mkdir", "node": f2, "parent": None, "name": "Dois"}])

        t.accept_then_fail = True
        t.hide_last_sent = True
        with pytest.raises(VaultError) as exc1:
            svc.publish_outbox()
        assert exc1.value.code == "send_unconfirmed"
        assert hub.send_counts[e1.caption] == 1
        assert hub.send_counts[e2.caption] == 0

        with pytest.raises(VaultError) as exc2:
            svc.publish_outbox()
        assert exc2.value.code == "send_unconfirmed"
        assert hub.send_counts[e1.caption] == 1

        t.hidden_ids.clear()
        t.hidden_captions.clear()
        assert svc.publish_outbox() == 2
        svc.pull_sync_v2()
        assert hub.send_counts[e1.caption] == 1
        assert hub.send_counts[e2.caption] == 1
        assert all(e.state == "confirmed" for e in svc._catalog.outbox_entries())
        _assert_service_invariants(svc)


def test_s04_duplicate_publication_applied_once(tmp_path):
    hub, _, _, _, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        f1 = _id(10)
        entry = svc_a.enqueue_sync_event(
            [{"op": "mkdir", "node": f1, "parent": None, "name": "Unica"}]
        )
        svc_a.publish_outbox()
        # Injeta cópia idêntica em message_id maior.
        dup_doc = hub.inject_raw(entry.caption, entry.body.encode("utf-8"))
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        with svc_b._catalog.transaction() as db:
            row = db.execute(
                "SELECT status FROM sync_event WHERE message_id=?", (dup_doc.ref.message_id,)
            ).fetchone()
            assert row["status"] == "duplicate"
        assert len([n for n in _canonical_dict(svc_b)["nodes"] if n["id"] == f1]) == 1


def test_s05_late_arrival_out_of_order_refolds_to_same_hash(tmp_path):
    hub, _, _, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        f1, f2 = _id(1), _id(2)
        svc_a.enqueue_sync_event([{"op": "mkdir", "node": f1, "parent": None, "name": "Primeiro"}])
        svc_a.publish_outbox()
        m10 = max(hub.data)
        svc_b.enqueue_sync_event([{"op": "mkdir", "node": f2, "parent": None, "name": "Segundo"}])
        svc_b.publish_outbox()
        m11 = max(hub.data)
        assert m11 > m10

        # Cliente C lê m11 antes de m10 (atraso de visibilidade / late_arrival).
        tc = hub.client(reverse=True)
        tc.hidden_ids.add(m10)
        with _service(tmp_path / "c.db", tc, FakeClock()) as svc_c:
            svc_c.pull_sync_v2()
            assert svc_c.get(f2).name == "Segundo"
            assert _canonical_dict(svc_c)["nodes"]

            # Agora m10 aparece; nova dobra deve convergir ao mesmo hash de A e B.
            tc.hidden_ids.clear()
            svc_c.pull_sync_v2()
            svc_a.pull_sync_v2()
            svc_b.pull_sync_v2()
            assert _canonical_hash(svc_c) == _canonical_hash(svc_a) == _canonical_hash(svc_b)

        # Também verifica late_arrival dentro do mesmo dispositivo (gap temporário de dseq).
        f3, f4 = _id(3), _id(4)
        svc_a.enqueue_sync_event([{"op": "mkdir", "node": f3, "parent": None, "name": "A3"}])
        svc_a.publish_outbox()
        m_gap = max(hub.data)
        svc_a.enqueue_sync_event([{"op": "mkdir", "node": f4, "parent": None, "name": "A4"}])
        svc_a.publish_outbox()
        tb.hidden_ids.add(m_gap)
        svc_b.pull_sync_v2()
        assert svc_b.sync_state().stable_horizon_message_id == 0
        tb.hidden_ids.clear()
        svc_b.pull_sync_v2()
        svc_a.pull_sync_v2()
        assert _canonical_hash(svc_b) == _canonical_hash(svc_a)
        assert svc_b.get(f3).name == "A3"
        assert svc_b.get(f4).name == "A4"


def test_s06_crossed_move_cycle_rejected_and_acyclic(tmp_path):
    _, _, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        fx, fy = _id(1), _id(2)
        svc_a.enqueue_sync_event(
            [
                {"op": "mkdir", "node": fx, "parent": None, "name": "X"},
                {"op": "mkdir", "node": fy, "parent": None, "name": "Y"},
            ]
        )
        _sync_both(svc_a, svc_b)
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event([{"op": "move", "node": fx, "parent": fy}])
        svc_b.enqueue_sync_event([{"op": "move", "node": fy, "parent": fx}])
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)
        assert state.nodes[fx]["parent_id"] == fy
        assert state.nodes[fy]["parent_id"] is None
        assert any(c["code"] == "move_rejected" and c["detail"] == "cycle" for c in state.conflicts)


def test_s07_move_into_concurrently_trashed_folder_rejected(tmp_path):
    _, _, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        item, folder = _id(1), _id(2)
        svc_a.enqueue_sync_event(
            [
                {"op": "mkdir", "node": folder, "parent": None, "name": "Destino"},
                {"op": "mkdir", "node": item, "parent": None, "name": "Item"},
            ]
        )
        _sync_both(svc_a, svc_b)
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event([{"op": "trash", "node": folder}])
        svc_b.enqueue_sync_event([{"op": "move", "node": item, "parent": folder}])
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)
        assert state.nodes[item]["parent_id"] is None
        assert any(
            c["code"] == "move_rejected" and c["detail"] == "dest_trashed" for c in state.conflicts
        )


def test_s08_move_into_tombstoned_folder_rejected(tmp_path):
    _, _, _, _, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        item, folder = _id(1), _id(2)
        svc_a.enqueue_sync_event(
            [
                {"op": "mkdir", "node": folder, "parent": None, "name": "Removida"},
                {"op": "mkdir", "node": item, "parent": None, "name": "Item"},
            ]
        )
        _sync_both(svc_a, svc_b)
        rev_trash = svc_a.enqueue_sync_event([{"op": "trash", "node": folder}]).op_id
        svc_a.enqueue_sync_event(
            [{"op": "purge", "nodes": [folder], "expect": {folder: rev_trash}}]
        )
        _sync_both(svc_a, svc_b)
        svc_b.enqueue_sync_event([{"op": "move", "node": item, "parent": folder}])
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)
        assert folder not in state.nodes and folder in state.tombstones
        assert state.nodes[item]["parent_id"] is None
        assert any(
            c["code"] == "move_rejected" and c["detail"] == "dest_removed" for c in state.conflicts
        )


def test_s09_concurrent_renames_last_message_id_wins(tmp_path):
    _, clock, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        node = _id(1)
        svc_a.enqueue_sync_event([{"op": "mkdir", "node": node, "parent": None, "name": "Inicial"}])
        _sync_both(svc_a, svc_b)
        ta.offline = True
        tb.offline = True
        # Relógio de A está muito à frente, mas B é publicado depois (message_id maior).
        svc_a.enqueue_sync_event(
            [{"op": "rename", "node": node, "name": "NomeA"}], at_ns=clock.now_ns + 999_000_000
        )
        svc_b.enqueue_sync_event(
            [{"op": "rename", "node": node, "name": "NomeB"}], at_ns=clock.now_ns - 999_000_000
        )
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        assert svc_a.get(node).name == "NomeB"
        assert svc_b.get(node).name == "NomeB"


def test_s10_concurrent_rename_unicode_collision_gets_suffix(tmp_path):
    _, _, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        n1, n2 = _id(1), _id(2)
        svc_a.enqueue_sync_event(
            [
                {"op": "mkdir", "node": n1, "parent": None, "name": "Um"},
                {"op": "mkdir", "node": n2, "parent": None, "name": "Dois"},
            ]
        )
        _sync_both(svc_a, svc_b)
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event([{"op": "rename", "node": n1, "name": "Café.pdf"}])
        svc_b.enqueue_sync_event([{"op": "rename", "node": n2, "name": "CAFE\u0301.pdf"}])
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)
        assert state.nodes[n1]["name"] == "Café.pdf"
        assert state.nodes[n2]["name"] == collision_candidate_name("CAFE\u0301.pdf", 2)
        assert any(c["code"] == "name_conflict" for c in state.conflicts)


def test_s11_simultaneous_creations_same_name_no_folder_merge(tmp_path):
    _, _, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        f_a, f_b = _id(1), _id(2)
        d_a, d_b = _id(3), _id(4)
        mix_file, mix_folder = _id(5), _id(6)
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event(
            [
                {
                    "op": "put_file",
                    "node": f_a,
                    "parent": None,
                    "name": "Relatório.pdf",
                    "mime": "application/pdf",
                    "manifest": _manifest(f_a, vol_msg=1101, sha=HASH_A),
                    "integrity": "known",
                    "telegram_message_at": None,
                },
                {"op": "mkdir", "node": d_a, "parent": None, "name": "Projetos"},
                {
                    "op": "put_file",
                    "node": mix_file,
                    "parent": None,
                    "name": "Item",
                    "mime": None,
                    "manifest": _manifest(mix_file, vol_msg=1103, sha=HASH_C),
                    "integrity": "known",
                    "telegram_message_at": None,
                },
            ]
        )
        svc_b.enqueue_sync_event(
            [
                {
                    "op": "put_file",
                    "node": f_b,
                    "parent": None,
                    "name": "relatório.pdf",
                    "mime": "application/pdf",
                    "manifest": _manifest(f_b, vol_msg=1102, sha=HASH_B),
                    "integrity": "known",
                    "telegram_message_at": None,
                },
                {"op": "mkdir", "node": d_b, "parent": None, "name": "PROJETOS"},
                {"op": "mkdir", "node": mix_folder, "parent": None, "name": "item"},
            ]
        )
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)
        assert {f_a, f_b, d_a, d_b, mix_file, mix_folder}.issubset(state.nodes)
        assert state.nodes[f_a]["sha256"] == HASH_A
        assert state.nodes[f_b]["sha256"] == HASH_B
        assert state.nodes[mix_file]["sha256"] == HASH_C
        assert state.nodes[f_b]["name"] == "relatório (2).pdf"
        assert state.nodes[d_b]["name"] == "PROJETOS (2)"
        assert state.nodes[mix_folder]["name"] == "item (2)"


def test_s12_concurrent_set_content_creates_derived_conflict_copy(tmp_path):
    _, _, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        doc = _id(1)
        svc_a.enqueue_sync_event(
            [
                {
                    "op": "put_file",
                    "node": doc,
                    "parent": None,
                    "name": "Contrato.pdf",
                    "mime": "application/pdf",
                    "manifest": _manifest(doc, vol_msg=1201, sha=HASH_A),
                    "integrity": "known",
                    "telegram_message_at": None,
                }
            ]
        )
        _sync_both(svc_a, svc_b)
        expect_rev = _last_content_rev(svc_a, doc)
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event(
            [
                {
                    "op": "set_content",
                    "node": doc,
                    "expect": expect_rev,
                    "manifest": _manifest(doc, vol_msg=1202, sha=HASH_B),
                }
            ]
        )
        entry_b = svc_b.enqueue_sync_event(
            [
                {
                    "op": "set_content",
                    "node": doc,
                    "expect": expect_rev,
                    "manifest": _manifest(doc, vol_msg=1203, sha=HASH_C),
                }
            ]
        )
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)
        copy_id = derive_conflict_id(entry_b.op_id, 0)
        assert state.nodes[doc]["sha256"] == HASH_B
        assert copy_id in state.nodes
        assert state.nodes[copy_id]["sha256"] == HASH_C
        assert state.nodes[copy_id]["name"] == conflict_copy_name(
            "Contrato.pdf", svc_b.sync_state().device_id
        )
        assert any(
            c["code"] == "content_conflict" and c["node"] == copy_id for c in state.conflicts
        )


def test_s13_trash_vs_rename_and_set_content_preserves_changes_in_trash(tmp_path):
    _, _, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        doc = _id(1)
        svc_a.enqueue_sync_event(
            [
                {
                    "op": "put_file",
                    "node": doc,
                    "parent": None,
                    "name": "Nota.txt",
                    "mime": "text/plain",
                    "manifest": _manifest(doc, vol_msg=1301, sha=HASH_A),
                    "integrity": "known",
                    "telegram_message_at": None,
                }
            ]
        )
        _sync_both(svc_a, svc_b)
        expect_rev = _last_content_rev(svc_a, doc)
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event([{"op": "trash", "node": doc}])
        svc_b.enqueue_sync_event(
            [
                {"op": "rename", "node": doc, "name": "NotaAtualizada.txt"},
                {
                    "op": "set_content",
                    "node": doc,
                    "expect": expect_rev,
                    "manifest": _manifest(doc, vol_msg=1302, sha=HASH_B),
                },
            ]
        )
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)
        assert state.nodes[doc]["trashed_at"] is not None
        assert state.nodes[doc]["name"] == "NotaAtualizada.txt"
        assert state.nodes[doc]["sha256"] == HASH_B


def test_s14_atomic_purge_stale_vs_alteration_restore_new_child_and_tombstone_permanence(tmp_path):
    _, _, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        folder, child, new_child = _id(1), _id(2), _id(3)
        svc_a.enqueue_sync_event(
            [
                {"op": "mkdir", "node": folder, "parent": None, "name": "Lote"},
                {
                    "op": "put_file",
                    "node": child,
                    "parent": folder,
                    "name": "Doc.pdf",
                    "mime": "application/pdf",
                    "manifest": _manifest(child, vol_msg=1401, sha=HASH_A),
                    "integrity": "known",
                    "telegram_message_at": None,
                },
            ]
        )
        _sync_both(svc_a, svc_b)
        svc_a.enqueue_sync_event([{"op": "trash", "node": folder}])
        _sync_both(svc_a, svc_b)
        exp = {folder: _last_rev(svc_a, folder), child: _last_rev(svc_a, child)}
        nodes_sorted = sorted([folder, child])

        # 1) Alteração concorrente no lote -> purge_stale
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event([{"op": "rename", "node": child, "name": "Alterado.pdf"}])
        svc_b.enqueue_sync_event([{"op": "purge", "nodes": nodes_sorted, "expect": exp}])
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)
        state1 = _assert_service_invariants(svc_a)
        assert folder in state1.nodes and child in state1.nodes
        assert any(c["code"] == "purge_stale" for c in state1.conflicts)

        # 2) Restauração concorrente -> purge_stale
        exp2 = {folder: _last_rev(svc_a, folder), child: _last_rev(svc_a, child)}
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event([{"op": "restore", "node": folder}])
        svc_b.enqueue_sync_event([{"op": "purge", "nodes": nodes_sorted, "expect": exp2}])
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)
        state2 = _assert_service_invariants(svc_a)
        assert folder in state2.nodes and state2.nodes[folder]["trashed_at"] is None

        # 3) Novo filho dentro do lote -> purge_stale (conjunto aberto).
        # Cria new_child em pasta ativa, depois coloca só `folder` na lixeira e tenta purge sem new_child.
        svc_a.enqueue_sync_event([{"op": "trash", "node": folder}])
        _sync_both(svc_a, svc_b)
        exp3 = {folder: _last_rev(svc_a, folder), child: _last_rev(svc_a, child)}
        svc_a.enqueue_sync_event(
            [{"op": "mkdir", "node": new_child, "parent": folder, "name": "FilhoExtra"}]
        )
        _sync_both(svc_a, svc_b)
        # Pelo §7.5, mkdir em pasta na lixeira é realocado para rescue(folder)=raiz, não entra no lote.
        assert _canonical_dict(svc_a)["nodes"]
        svc_a_nodes = {n["id"]: n for n in _canonical_dict(svc_a)["nodes"]}
        assert svc_a_nodes[new_child]["parent_id"] is None

        # Agora testa explicitamente purge_stale por conjunto aberto (omitindo `child` do lote).
        svc_b.enqueue_sync_event(
            [{"op": "purge", "nodes": [folder], "expect": {folder: exp3[folder]}}]
        )
        _sync_both(svc_a, svc_b)
        state3 = _assert_service_invariants(svc_a)
        assert folder in state3.nodes and child in state3.nodes
        assert any(
            c["code"] == "purge_stale" and c["detail"] == "open_descendant"
            for c in state3.conflicts
        )

        # 4) Purge completo agora remove folder e child atomicamente e não deixa reaparecer (I10).
        exp4 = {folder: _last_rev(svc_a, folder), child: _last_rev(svc_a, child)}
        svc_a.enqueue_sync_event([{"op": "purge", "nodes": nodes_sorted, "expect": exp4}])
        _sync_both(svc_a, svc_b)
        state4 = _assert_service_invariants(svc_a)
        assert folder in state4.tombstones and child in state4.tombstones
        assert folder not in state4.nodes and child not in state4.nodes

        # Tentar restaurar ou renomear tombstone não ressuscita (I10).
        svc_b.enqueue_sync_event([{"op": "restore", "node": child}])
        _sync_both(svc_a, svc_b)
        state5 = _assert_service_invariants(svc_a)
        assert child not in state5.nodes and child in state5.tombstones
        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)


def test_s15_creation_in_trashed_folder_rescued_to_active_ancestor(tmp_path):
    _, _, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        root_f, trash_f, new_f = _id(1), _id(2), _id(3)
        svc_a.enqueue_sync_event(
            [
                {"op": "mkdir", "node": root_f, "parent": None, "name": "Raiz"},
                {"op": "mkdir", "node": trash_f, "parent": root_f, "name": "Sub"},
            ]
        )
        _sync_both(svc_a, svc_b)
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event([{"op": "trash", "node": trash_f}])
        svc_b.enqueue_sync_event(
            [{"op": "mkdir", "node": new_f, "parent": trash_f, "name": "Resgatada"}]
        )
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)
        assert state.nodes[new_f]["parent_id"] == root_f
        assert any(c["code"] == "created_relocated" and c["node"] == new_f for c in state.conflicts)


def test_s16_restore_with_trashed_parent_relocated_both_own_and_inherited_trash(tmp_path):
    _, _, ta, tb, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        root_f, mid_f, own_child, inh_child = _id(1), _id(2), _id(3), _id(4)
        svc_a.enqueue_sync_event(
            [
                {"op": "mkdir", "node": root_f, "parent": None, "name": "Raiz"},
                {"op": "mkdir", "node": mid_f, "parent": root_f, "name": "Pai"},
                {"op": "mkdir", "node": own_child, "parent": mid_f, "name": "FilhoProprio"},
                {"op": "mkdir", "node": inh_child, "parent": mid_f, "name": "FilhoHerdado"},
            ]
        )
        _sync_both(svc_a, svc_b)
        # own_child recebe trashed_at próprio; inh_child herda apenas via mid_f.
        svc_a.enqueue_sync_event(
            [{"op": "trash", "node": own_child}, {"op": "trash", "node": mid_f}]
        )
        _sync_both(svc_a, svc_b)
        ta.offline = True
        tb.offline = True
        svc_a.enqueue_sync_event([{"op": "restore", "node": own_child}])
        svc_b.enqueue_sync_event([{"op": "restore", "node": inh_child}])
        ta.offline = False
        tb.offline = False
        _sync_both(svc_a, svc_b)

        assert _canonical_hash(svc_a) == _canonical_hash(svc_b)
        state = _assert_service_invariants(svc_a)
        assert state.nodes[own_child]["parent_id"] == root_f
        assert state.nodes[own_child]["trashed_at"] is None
        assert state.nodes[inh_child]["parent_id"] == root_f
        assert state.nodes[inh_child]["trashed_at"] is None
        relocated = {c["node"] for c in state.conflicts if c["code"] == "restored_relocated"}
        assert {own_child, inh_child}.issubset(relocated)


def test_s17_concurrent_checkpoints_and_newer_events_plus_pre_ckpt_duplicate(tmp_path):
    hub, clock, _, _, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        f1, f2, f3 = _id(1), _id(2), _id(3)
        e1 = svc_a.enqueue_sync_event([{"op": "mkdir", "node": f1, "parent": None, "name": "Base"}])
        _sync_both(svc_a, svc_b)
        clock.advance_seconds(125)
        svc_a.pull_sync_v2()
        svc_b.pull_sync_v2()
        h1 = svc_a.sync_state().stable_horizon_message_id
        assert h1 == svc_b.sync_state().stable_horizon_message_id

        # Checkpoints concorrentes de A e B no mesmo H + evento publicado após H.
        ref_a = svc_a.publish_checkpoint_v2()
        ref_b = svc_b.publish_checkpoint_v2()
        assert ref_a.message_id != ref_b.message_id

        svc_a.enqueue_sync_event([{"op": "mkdir", "node": f2, "parent": None, "name": "AposH"}])
        svc_a.publish_outbox()
        # Injeta duplicata de evento pré-checkpoint (e1) com message_id > H.
        dup_e1 = hub.inject_raw(e1.caption, e1.body.encode("utf-8"))
        # Novo cliente C se recupera usando checkpoint válido + eventos > H.
        tc = hub.client()
        with _service(tmp_path / "c.db", tc, clock) as svc_c:
            svc_c.pull_sync_v2()
            svc_a.pull_sync_v2()
            assert _canonical_hash(svc_c) == _canonical_hash(svc_a)
            assert svc_c.get(f1).name == "Base"
            assert svc_c.get(f2).name == "AposH"
            # Duplicata pré-checkpoint NÃO pode gerar device_fork!
            with svc_c._catalog.transaction() as db:
                row = db.execute(
                    "SELECT status FROM sync_event WHERE message_id=?", (dup_e1.ref.message_id,)
                ).fetchone()
                assert row["status"] == "duplicate"
                assert (
                    db.execute("SELECT COUNT(*) FROM sync_device WHERE status='forked'").fetchone()[
                        0
                    ]
                    == 0
                )
            # Novo evento e segundo checkpoint com H2 > H1 (dois scans limpos após T_settle).
            svc_a.enqueue_sync_event([{"op": "mkdir", "node": f3, "parent": None, "name": "H2"}])
            svc_a.publish_outbox()
            svc_a.pull_sync_v2()
            clock.advance_seconds(125)
            svc_a.pull_sync_v2()
            svc_a.publish_checkpoint_v2()
            svc_c.pull_sync_v2()
            assert _canonical_hash(svc_c) == _canonical_hash(svc_a)


def test_s18_tampered_and_divergent_checkpoints_ignored_and_block_horizon(tmp_path):
    hub, clock, _, _, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        f1 = _id(1)
        svc_a.enqueue_sync_event([{"op": "mkdir", "node": f1, "parent": None, "name": "Real"}])
        _sync_both(svc_a, svc_b)
        fence_msg = svc_a.sync_state().fence_message_id
        upto = max(mid for mid, (doc, _) in hub.data.items() if '"t":"ev"' in doc.caption)

        # Checkpoint 1: state_hash adulterado (não bate com state).
        empty_state = {
            "conflicts": [],
            "devices": {},
            "mode": "single",
            "nodes": [],
            "tombstones": {},
            "writer": None,
        }
        bad1_raw = encode_canonical(
            {
                "v": 2,
                "t": "ckpt",
                "ns": NS,
                "op_id": _id(9001),
                "device": svc_a.sync_state().device_id,
                "upto": upto,
                "fence": fence_msg,
                "state": empty_state,
                "state_hash": HASH_B,
            }
        ).encode("utf-8")
        hub.inject_raw(checkpoint_caption(NS, upto, _id(9001), sha256_hex(bad1_raw)), bad1_raw)

        # Checkpoint 2: autoconsistente (hash bate com empty_state), mas DIVERGE da dobra real!
        bad2_hash = compute_state_hash(empty_state)
        bad2_raw = encode_canonical(
            {
                "v": 2,
                "t": "ckpt",
                "ns": NS,
                "op_id": _id(9002),
                "device": svc_a.sync_state().device_id,
                "upto": upto,
                "fence": fence_msg,
                "state": empty_state,
                "state_hash": bad2_hash,
            }
        ).encode("utf-8")
        hub.inject_raw(checkpoint_caption(NS, upto, _id(9002), sha256_hex(bad2_raw)), bad2_raw)

        # Novo cliente vazio C DEVE rejeitar ambos os checkpoints e manter horizonte instável.
        with _service(tmp_path / "c.db", hub.client(), clock) as svc_c:
            svc_c.pull_sync_v2()
            clock.advance_seconds(125)
            svc_c.pull_sync_v2()
            assert svc_c.get(f1).name == "Real"
            assert _canonical_hash(svc_c) == _canonical_hash(svc_a)
            assert svc_c.sync_state().stable_horizon_message_id == 0
            with pytest.raises(VaultError) as exc:
                svc_c.publish_checkpoint_v2()
            assert exc.value.code == "unstable_horizon"


def test_s19_crash_injection_at_all_sync_points_reopen_sqlite(tmp_path):
    hub = SharedChannelHub()
    clock = FakeClock()
    t = hub.client()
    db_path = tmp_path / "crash.db"

    # (1) Antes do commit da outbox (rollback) -> ação não ocorreu.
    with _service(db_path, t, clock) as svc:
        svc.migrate_to_sync_v2(label="A")
        with pytest.raises(RuntimeError), svc._catalog.transaction() as db:
            svc._remote._enqueue_event_tx(
                db, [{"op": "mkdir", "node": _id(1), "parent": None, "name": "Abortada"}]
            )
            raise RuntimeError("crash_before_commit")
        assert not [e for e in svc._catalog.outbox_entries() if e.state != "confirmed"]

        # (2) Após commit da outbox, antes do envio -> reabre e publica o mesmo corpo/legenda.
        f2 = _id(2)
        e2 = svc.enqueue_sync_event([{"op": "mkdir", "node": f2, "parent": None, "name": "P2"}])
    with _service(db_path, t, clock) as svc:
        assert svc.publish_outbox() == 1
        assert hub.send_counts[e2.caption] == 1

        # (3) Durante o envio (flight: gravado, mensagem invisível) -> send_unconfirmed bloqueia.
        f3 = _id(3)
        e3 = svc.enqueue_sync_event([{"op": "mkdir", "node": f3, "parent": None, "name": "P3"}])
        t.accept_then_fail = True
        t.hide_last_sent = True
        with pytest.raises(VaultError) as exc:
            svc.publish_outbox()
        assert exc.value.code == "send_unconfirmed"
    with _service(db_path, t, clock) as svc:
        with pytest.raises(VaultError) as exc2:
            svc.publish_outbox()
        assert exc2.value.code == "send_unconfirmed"
        assert hub.send_counts[e3.caption] == 1

        # (4) Envio efetivado sem registro local -> find(legenda) confirma sem reenviar.
        t.hidden_ids.clear()
        t.hidden_captions.clear()
        assert svc.publish_outbox() == 1
        assert hub.send_counts[e3.caption] == 1

        # (5) Crash após pull/dobra antes do checkpoint: reabertura preserva estado consistente.
        svc.pull_sync_v2()
        expected_hash = _canonical_hash(svc)
    with _service(db_path, t, clock) as svc:
        svc.pull_sync_v2()
        assert _canonical_hash(svc) == expected_hash

        # (6) Crash durante publicação do checkpoint opcional (resposta perdida + recuperação).
        clock.advance_seconds(125)
        svc.pull_sync_v2()
        t.accept_then_fail = True
        with pytest.raises(VaultError) as exc3:
            svc.publish_checkpoint_v2()
        assert exc3.value.code == "send_unconfirmed"
        # Reabre e continua operacional sem perda ou duplicação de eventos.
    with _service(db_path, t, clock) as svc:
        svc.pull_sync_v2()
        assert _canonical_hash(svc) == expected_hash
        _assert_service_invariants(svc)


def test_s20_migration_v1_to_v2_legacy_blocked_late_v1_quarantined_upload_crosses_migration(
    tmp_path,
):
    hub = SharedChannelHub()
    clock = FakeClock()
    ta = hub.client()
    t_legacy = hub.client()
    with _service(tmp_path / "a.db", ta, clock) as svc_a:
        folder = svc_a.mkdir("DocsV1")
        file_v1 = _upload_v1_file(svc_a, tmp_path, "v1.bin", b"0123456789abcdef0123")
        svc_a.sync()

        # Upload iniciado ANTES da migração (ainda em estado queued / uploading).
        cross_src = tmp_path / "cross.bin"
        cross_src.write_bytes(b"ABCDEFGHIJKLMNOPQRST")
        cross_tid = svc_a.enqueue_upload(cross_src, folder)
        cross_node = svc_a.transfer(cross_tid).node_id

        # Migração v1 -> v2 publica barreira v2 com t="ops".
        st = svc_a.migrate_to_sync_v2(label="Migrador")
        assert st.mode == "single"
        assert st.fence_seq == 3

        # Cliente v1 legado tenta recover() diretamente após a barreira -> falha segura (integrity).
        with _service(tmp_path / "legacy.db", t_legacy, clock) as svc_legacy:
            with pytest.raises(VaultError) as exc_legacy:
                svc_legacy._remote.recover()
            assert exc_legacy.value.code == "integrity"

        # Revisão v1 tardia (ops v=1 com seq >= fence_seq) -> quarentena legacy_after_fence.
        late_v1_body = encode(
            {
                "v": 1,
                "seq": 3,
                "prev": "",
                "token": _id(444),
                "op": "mkdir",
                "nodes": [
                    {
                        "id": _id(445),
                        "kind": "file",
                        "state": "ready",
                        "manifest": encode(_manifest(_id(445), vol_msg=2099, size=64)),
                    }
                ],
                "deleted": [],
            }
        ).encode("utf-8")
        late_v1_cap = "VG1 " + encode(
            {"v": 1, "t": "ops", "ns": NS, "u": f"3-{_id(444)}", "h": sha256_hex(late_v1_body)}
        )
        late_doc = hub.inject_raw(late_v1_cap, late_v1_body)

        # Upload que atravessou a migração conclui via put_file v2 (sem avançar journal v1).
        with svc_a._catalog.transaction() as db:
            journal_seq_before = db.execute("SELECT MAX(seq) FROM journal").fetchone()[0]
        assert svc_a.run_ready()[0].state == "done"
        with svc_a._catalog.transaction() as db:
            journal_seq_after = db.execute("SELECT MAX(seq) FROM journal").fetchone()[0]
            assert journal_seq_after == journal_seq_before
            q_row = db.execute(
                "SELECT reason FROM sync_quarantine WHERE message_id=?",
                (late_doc.ref.message_id,),
            ).fetchone()
            assert q_row is not None and q_row["reason"] == "legacy_after_fence"

        # Novo cliente B enxerga o arquivo v1 e o arquivo que atravessou a migração.
        with _service(tmp_path / "b.db", hub.client(), clock) as svc_b:
            svc_b.pull_sync_v2()
            assert svc_b.get(file_v1).name == "v1.bin"
            assert svc_b.get(cross_node).name == "cross.bin"
            assert _canonical_hash(svc_b) == _canonical_hash(svc_a)


def test_s21_concurrent_fences_lowest_message_id_wins_and_updates_loser(tmp_path):
    hub = SharedChannelHub()
    clock = FakeClock()
    ta = hub.client()
    tb = hub.client()
    with (
        _service(tmp_path / "a.db", ta, clock) as svc_a,
        _service(tmp_path / "b.db", tb, clock) as svc_b,
    ):
        folder = svc_a.mkdir("Comum")
        svc_a.sync()
        svc_b.recover()
        assert svc_b.get(folder).name == "Comum"

        # Partição: ambos publicam barreiras concorrentes sobre o mesmo estado v1.
        ta.offline = True
        tb.offline = True
        # Publica manualmente como ocorrerá na corrida entre dois clientes antes do pull.
        ta.offline = False
        st_a = svc_a.migrate_to_sync_v2(label="A")
        fence_a = st_a.fence_message_id
        genesis_hash = st_a.genesis_hash

        # Injeta segunda barreira v2 (maior message_id) simulando corrida de B.
        dev_b = svc_b.sync_state().device_id
        fence_b_obj = SyncFence(
            v=2,
            seq=st_a.fence_seq,
            prev=svc_b._catalog._db.execute(
                "SELECT token FROM journal ORDER BY seq DESC LIMIT 1"
            ).fetchone()[0],
            token=_id(7771),
            op="sync_v2_fence",
            device=dev_b,
            genesis_hash=genesis_hash,
        )
        raw_fb, cap_fb = encode_fence(fence_b_obj, NS)
        doc_fb = hub.inject_raw(cap_fb, raw_fb)
        assert doc_fb.ref.message_id > fence_a

        # Simula B tendo adotado localmente a barreira perdedora antes de enxergar fence_a.
        with svc_b._catalog.transaction() as db:
            db.execute(
                "UPDATE sync_state SET fence_message_id=?, fence_seq=?, genesis_hash=?, "
                "last_folded_message_id=? WHERE id=1",
                (doc_fb.ref.message_id, fence_b_obj.seq, genesis_hash, doc_fb.ref.message_id),
            )
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES('sync_v2_genesis', ?)",
                (
                    svc_a._catalog._db.execute(
                        "SELECT value FROM meta WHERE key='sync_v2_genesis'"
                    ).fetchone()[0],
                ),
            )

        ta.offline = False
        tb.offline = False
        svc_a.pull_sync_v2()
        svc_b.pull_sync_v2()

        assert svc_a.sync_state().fence_message_id == fence_a
        assert svc_b.sync_state().fence_message_id == fence_a
        for svc in (svc_a, svc_b):
            with svc._catalog.transaction() as db:
                row = db.execute(
                    "SELECT reason FROM sync_quarantine WHERE message_id=?",
                    (doc_fb.ref.message_id,),
                ).fetchone()
                assert row is not None and row["reason"] == "fence_conflict"


def test_s22_device_gap_and_cloned_db_fork_quarantined_and_block_horizon(tmp_path):
    hub, clock, _, _, svc_a, svc_b = _bootstrap_two_clients(tmp_path)
    with svc_a, svc_b:
        dev_a = svc_a.sync_state().device_id
        dev_b = svc_b.sync_state().device_id
        fence_msg = svc_a.sync_state().fence_message_id
        dseq_a = svc_a.sync_state().dseq
        last_op_a = svc_a.sync_state().last_local_op_id

        # Banco clonado: evento com mesmo (DEV_A, dseq_a) e op_id distinto -> device_fork.
        with svc_a._catalog.transaction() as db:
            prev_row = db.execute(
                "SELECT dprev FROM sync_event WHERE device=? AND dseq=?", (dev_a, dseq_a)
            ).fetchone()
            dprev_a = prev_row["dprev"]
        fork_raw, fork_cap = encode_event(
            {
                "v": 2,
                "t": "ev",
                "ns": NS,
                "op_id": _id(8801),
                "device": dev_a,
                "dseq": dseq_a,
                "dprev": dprev_a,
                "base": fence_msg,
                "at": BASE_AT + 100,
                "ops": [{"op": "mkdir", "node": _id(8802), "parent": None, "name": "Fork"}],
            },
            chat_id=CHAT_ID,
        )
        fork_doc = hub.inject_raw(fork_cap, fork_raw)

        # Gap de dispositivo em B (pula dseq).
        gap_raw, gap_cap = encode_event(
            {
                "v": 2,
                "t": "ev",
                "ns": NS,
                "op_id": _id(8803),
                "device": dev_b,
                "dseq": svc_b.sync_state().dseq + 5,
                "dprev": "0" * 32,
                "base": fence_msg,
                "at": BASE_AT + 101,
                "ops": [{"op": "mkdir", "node": _id(8804), "parent": None, "name": "Gap"}],
            },
            chat_id=CHAT_ID,
        )
        gap_doc = hub.inject_raw(gap_cap, gap_raw)

        svc_a.pull_sync_v2()
        clock.advance_seconds(125)
        svc_a.pull_sync_v2()
        assert svc_a.sync_state().stable_horizon_message_id == 0
        with pytest.raises(VaultError) as exc:
            svc_a.publish_checkpoint_v2()
        assert exc.value.code == "unstable_horizon"
        with svc_a._catalog.transaction() as db:
            statuses = {
                r["device"]: r["status"]
                for r in db.execute("SELECT device, status FROM sync_device")
            }
            assert statuses[dev_a] == "forked"
            assert statuses[dev_b] == "quarantined"
            reasons = {
                r["message_id"]: r["reason"]
                for r in db.execute("SELECT message_id, reason FROM sync_quarantine")
            }
            assert reasons[fork_doc.ref.message_id] == "device_fork"
            assert reasons[gap_doc.ref.message_id] == "device_gap"
            assert last_op_a != _id(8801)


def test_s23_single_writer_default_quarantines_non_writer_and_respects_handoff(tmp_path):
    hub, _, _, _, svc_a, svc_b = _bootstrap_two_clients(tmp_path, mode="single")
    with svc_a, svc_b:
        assert svc_a.sync_state().mode == "single"
        dev_a = svc_a.sync_state().device_id
        dev_b = svc_b.sync_state().device_id
        assert svc_a.sync_state().writer_device == dev_a

        # B (não escritor) tenta criar pasta -> quarentena not_writer; estado inalterado (I20).
        blocked = _id(1)
        svc_b.enqueue_sync_event(
            [{"op": "mkdir", "node": blocked, "parent": None, "name": "Bloqueada"}]
        )
        hash_before = _canonical_hash(svc_a)
        svc_b.publish_outbox()
        blocked_msg = max(hub.data)
        svc_a.pull_sync_v2()
        assert _canonical_hash(svc_a) == hash_before
        with svc_a._catalog.transaction() as db:
            assert (
                db.execute(
                    "SELECT reason FROM sync_quarantine WHERE message_id=?", (blocked_msg,)
                ).fetchone()["reason"]
                == "not_writer"
            )

        # Troca explícita de escritor para B (via evento writer válido usando dseq real aceito).
        with svc_a._catalog.transaction() as db:
            b_state = db.execute(
                "SELECT dseq, last_op FROM sync_device WHERE device=?", (dev_b,)
            ).fetchone()
        handoff_raw, handoff_cap = encode_event(
            {
                "v": 2,
                "t": "ev",
                "ns": NS,
                "op_id": _id(9101),
                "device": dev_b,
                "dseq": b_state["dseq"] + 1,
                "dprev": b_state["last_op"],
                "base": svc_a.sync_state().fence_message_id,
                "at": BASE_AT + 10,
                "ops": [{"op": "writer", "device": dev_b}],
            },
            chat_id=CHAT_ID,
        )
        hub.inject_raw(handoff_cap, handoff_raw)
        allowed = _id(2)
        write_b_raw, write_b_cap = encode_event(
            {
                "v": 2,
                "t": "ev",
                "ns": NS,
                "op_id": _id(9102),
                "device": dev_b,
                "dseq": b_state["dseq"] + 2,
                "dprev": _id(9101),
                "base": svc_a.sync_state().fence_message_id,
                "at": BASE_AT + 11,
                "ops": [{"op": "mkdir", "node": allowed, "parent": None, "name": "Liberada"}],
            },
            chat_id=CHAT_ID,
        )
        hub.inject_raw(write_b_cap, write_b_raw)
        # Escritor antigo A agora é bloqueado.
        old_writer_node = _id(3)
        svc_a.pull_sync_v2()
        assert svc_a.sync_state().writer_device == dev_b
        assert svc_a.get(allowed).name == "Liberada"
        svc_a.enqueue_sync_event(
            [{"op": "mkdir", "node": old_writer_node, "parent": None, "name": "AntigoA"}]
        )
        svc_a.publish_outbox()
        old_msg = max(hub.data)
        svc_a.pull_sync_v2()
        with svc_a._catalog.transaction() as db:
            assert (
                db.execute(
                    "SELECT reason FROM sync_quarantine WHERE message_id=?", (old_msg,)
                ).fetchone()["reason"]
                == "not_writer"
            )
        assert not [n for n in _canonical_dict(svc_a)["nodes"] if n["id"] == old_writer_node]


def test_s24_destructive_guards_d1_to_d7_and_each_d3_condition_in_isolation_and_policy_i19(
    tmp_path,
):
    # I19 + D7: Policy permite deleteFile local, exige chat permitido e nega edição/exclusão remota.
    policy = Policy({CHAT_ID})
    policy.harvest({"@type": "file", "id": 77})
    policy.check({"@type": "deleteFile", "file_id": 77})
    for forbidden in (
        {"@type": "editMessageText", "chat_id": CHAT_ID},
        {"@type": "editMessageCaption", "chat_id": CHAT_ID},
        {"@type": "deleteMessages", "chat_id": CHAT_ID, "message_ids": [1]},
        {"@type": "getChatHistory", "chat_id": OTHER_CHAT_ID},
    ):
        with pytest.raises(Forbidden):
            policy.check(forbidden)

    hub, clock, _, _, svc_a, svc_b = _bootstrap_two_clients(tmp_path, mode="single")
    with svc_a, svc_b:
        file_id = _id(1)
        vol_msg = 2401
        svc_a.enqueue_sync_event(
            [
                {
                    "op": "put_file",
                    "node": file_id,
                    "parent": None,
                    "name": "Alvo.bin",
                    "mime": None,
                    "manifest": _manifest(file_id, vol_msg=vol_msg, sha=HASH_A),
                    "integrity": "known",
                    "telegram_message_at": None,
                }
            ]
        )
        _sync_both(svc_a, svc_b)
        rev_trash = svc_a.enqueue_sync_event([{"op": "trash", "node": file_id}]).op_id
        _sync_both(svc_a, svc_b)

        # D1, D4, D5: exclusão física, GC de órfãos e retenção automática bloqueados.
        assert svc_a.prepare_retention() is None
        with svc_a._catalog.transaction() as db:
            plan_o = plan_orphans(db, svc_a.config)
            assert "sync_v2_gc_disabled" in {b.code for b in plan_o.issues}
            assert not plan_o.discardable.volumes
        with pytest.raises(VaultError) as exc_o:
            svc_a.start_orphan_cleanup(plan_o, confirm=True)
        assert exc_o.value.code == "purge_unsupported"
        purge_plan = svc_a.plan_purge([file_id])
        assert "sync_v2_purge_disabled" in {b.code for b in purge_plan.blockers}
        with pytest.raises(VaultError) as exc_p:
            svc_a.start_purge(purge_plan, confirm=True)
        assert exc_p.value.code == "purge_unsupported"
        with pytest.raises(VaultError) as exc_r:
            require_no_remote_claim(
                svc_a._remote, PurgeVolume(MessageRef(CHAT_ID, vol_msg, "u"), "VG1 {}", 128, HASH_A)
            )
        assert exc_r.value.code == "purge_unsupported"

        # D3(1): sem tombstone confirmado.
        with svc_a._catalog.transaction() as db:
            b1 = evaluate_v2_gc_blockers(db, svc_a.config, vol_msg)
            assert "d1_physical_purge_disabled" in b1
            assert "d3_no_confirmed_tombstone" in b1

        # Aplica tombstone e estabiliza horizonte.
        svc_a.enqueue_sync_event(
            [{"op": "purge", "nodes": [file_id], "expect": {file_id: rev_trash}}]
        )
        _sync_both(svc_a, svc_b)
        svc_a.enqueue_sync_event([{"op": "ack"}])
        svc_b.enqueue_sync_event([{"op": "ack"}])
        _sync_both(svc_a, svc_b)
        clock.advance_seconds(125)
        svc_a.pull_sync_v2()

        # Baseline pós-ack + horizonte estável: apenas d1_physical_purge_disabled deve restar.
        with svc_a._catalog.transaction() as db:
            assert evaluate_v2_gc_blockers(db, svc_a.config, vol_msg, remote=svc_a._remote) == (
                "d1_physical_purge_disabled",
            )

        # D3(2): horizonte instável.
        with svc_a._catalog.transaction() as db:
            orig_h = db.execute(
                "SELECT stable_horizon_message_id FROM sync_state WHERE id=1"
            ).fetchone()[0]
            db.execute("UPDATE sync_state SET stable_horizon_message_id=0 WHERE id=1")
            assert "d3_unstable_horizon" in evaluate_v2_gc_blockers(db, svc_a.config, vol_msg)
            db.execute("UPDATE sync_state SET stable_horizon_message_id=? WHERE id=1", (orig_h,))

        # D3(3): dispositivo ativo sem ack; depois aposentado (retired) libera D3(3).
        dev_b = svc_b.sync_state().device_id
        with svc_a._catalog.transaction() as db:
            orig_ack = db.execute(
                "SELECT ack_base FROM sync_device WHERE device=?", (dev_b,)
            ).fetchone()[0]
            db.execute("UPDATE sync_device SET ack_base=0 WHERE device=?", (dev_b,))
            assert "d3_missing_device_ack" in evaluate_v2_gc_blockers(db, svc_a.config, vol_msg)
            db.execute("UPDATE sync_device SET status='retired' WHERE device=?", (dev_b,))
            assert "d3_missing_device_ack" not in evaluate_v2_gc_blockers(db, svc_a.config, vol_msg)
            db.execute(
                "UPDATE sync_device SET status='active', ack_base=? WHERE device=?",
                (orig_ack, dev_b),
            )

        # D3(4): estado não limpo (quarentena).
        with svc_a._catalog.transaction() as db:
            db.execute(
                "INSERT INTO sync_quarantine(message_id, device, dseq, op_id, reason, detail, body, caption, recorded_at_ns) "
                "VALUES(99999, NULL, NULL, NULL, 'device_gap', 'x', '{}', 'VG1 {}', 0)"
            )
            assert "d3_unclean_state" in evaluate_v2_gc_blockers(db, svc_a.config, vol_msg)
            db.execute("DELETE FROM sync_quarantine WHERE message_id=99999")

        # D3(5): volume compartilhado em manifesto remoto / nó vivo.
        shared_node = _id(2499)
        shared_raw = encode_canonical(_manifest(shared_node, vol_msg=vol_msg, sha=HASH_A)).encode()
        shared_cap = "VG1 " + encode_canonical(
            {"v": 1, "t": "manifest", "ns": NS, "u": shared_node, "h": sha256_hex(shared_raw)}
        )
        shared_doc = hub.inject_raw(shared_cap, shared_raw)
        with svc_a._catalog.transaction() as db:
            assert "d3_volume_referenced" in evaluate_v2_gc_blockers(
                db, svc_a.config, vol_msg, remote=svc_a._remote
            )
        hub.data.pop(shared_doc.ref.message_id)

        # D3(6): metadado de outro namespace.
        other_ev = _make_raw_event(
            msg_id=1,
            op_id=_id(2498),
            device=_id(2497),
            dseq=1,
            dprev="",
            base=1,
            at=BASE_AT,
            ops=[{"op": "hello", "label": "Outro"}],
            ns=OTHER_NS,
        )
        other_doc = hub.inject_raw(other_ev.caption, other_ev.body)
        with svc_a._catalog.transaction() as db:
            assert "d3_other_namespace" in evaluate_v2_gc_blockers(
                db, svc_a.config, vol_msg, remote=svc_a._remote
            )
        hub.data.pop(other_doc.ref.message_id)

        # D3(7): transferência local ativa usando o volume.
        with svc_a._catalog.transaction() as db:
            db.execute(
                "INSERT INTO node(id, parent_id, kind, name, name_key, size, sha256, mime, state, "
                "manifest, favorite, trashed_at, created_at, modified_at, opened_at) "
                "VALUES(?, NULL, 'file', 'Ativo.bin', 'ativo.bin', 128, ?, NULL, 'ready', ?, 0, NULL, ?, ?, NULL)",
                (
                    _id(2496),
                    HASH_A,
                    encode(_manifest(_id(2496), vol_msg=vol_msg)),
                    BASE_AT,
                    BASE_AT,
                ),
            )
            db.execute(
                "INSERT INTO transfer(node_id, direction, state, path, volume_size) VALUES(?, 'down', 'running', 'x', 128)",
                (_id(2496),),
            )
            b_tr = evaluate_v2_gc_blockers(db, svc_a.config, vol_msg)
            assert "d3_active_transfer" in b_tr
            assert "d3_volume_referenced" in b_tr


def test_s25_canonical_golden_vectors_for_android():
    vectors = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    assert vectors["version"] == 1

    canon = vectors["canonical_json"]
    encoded = encode_canonical(canon["input"])
    assert encoded == canon["encoded"]
    assert sha256_hex(encoded.encode("utf-8")) == canon["sha256"]

    for item in vectors["name_keys"]:
        assert name_key(item["input"]) == item["expected"]

    for item in vectors["split_name"]:
        assert list(split_name(item["input"])) == item["expected"]

    for item in vectors["collision_names"]:
        assert collision_candidate_name(item["name"], item["k"]) == item["expected"]

    for item in vectors["conflict_copy_names"]:
        assert conflict_copy_name(item["name"], item["device"]) == item["expected"]

    for item in vectors["derived_ids"]:
        assert derive(item["tag"], item["op_id"], item["k"]) == item["expected"]

    sh = vectors["state_hash"]
    assert compute_state_hash(sh["state"]) == sh["expected_sha256"]

    caps = vectors["captions"]
    ev = decode_event(caps["event"]["body"].encode("utf-8"), caption=caps["event"]["caption"])
    assert ev.v == 2
    ckpt = decode_checkpoint(
        caps["checkpoint"]["body"].encode("utf-8"), caption=caps["checkpoint"]["caption"]
    )
    assert ckpt.v == 2
    fence = decode_fence(
        caps["fence"]["body"].encode("utf-8"),
        caption=caps["fence"]["caption"],
        expected_ns=caps["fence"]["ns"],
    )
    assert fence.v == 2


def test_s26_remote_tombstone_preserves_active_download_without_fk_cascade(tmp_path):
    hub = SharedChannelHub()
    clock = FakeClock()
    ta = hub.client()
    tb = hub.client()
    with (
        _service(tmp_path / "a.db", ta, clock) as svc_a,
        _service(tmp_path / "b.db", tb, clock) as svc_b,
    ):
        file_id = _upload_v1_file(svc_a, tmp_path, "preservar.bin", b"0123456789abcdef")
        svc_a.sync()
        svc_a.migrate_to_sync_v2(label="A")
        svc_b.pull_sync_v2()

        tid = svc_b.enqueue_download(file_id, tmp_path / "saida.bin")
        assert svc_b.transfer(tid).state == "queued"

        rev_trash = svc_a.enqueue_sync_event([{"op": "trash", "node": file_id}]).op_id
        svc_a.enqueue_sync_event(
            [{"op": "purge", "nodes": [file_id], "expect": {file_id: rev_trash}}]
        )
        svc_a.publish_outbox()
        svc_b.pull_sync_v2()

        status = svc_b.transfer(tid)
        assert status.state == "paused"
        assert status.pause_reason == "remote_removed"
        assert status.error == "remote_removed"
        with pytest.raises(VaultError) as exc:
            svc_b.resume(tid)
        assert exc.value.code == "remote_removed"
        with svc_b._catalog.transaction() as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("SELECT COUNT(*) FROM transfer WHERE id=?", (tid,)).fetchone()[0] == 1
        svc_b.cancel(tid)
        assert svc_b.transfer(tid).state == "cancelled"


# ---------------------------------------------------------------------------
# Fuzzing determinístico (I1–I3, I5–I8, I10–I12, I16)
# ---------------------------------------------------------------------------


def _event_volume_ids(ev: RawConfirmedEvent) -> set[int]:
    parsed = json.loads(ev.body)
    vols: set[int] = set()
    for op in parsed.get("ops", ()):
        if op.get("op") in {"put_file", "set_content"}:
            vols.update(v["msg"] for v in op["manifest"]["volumes"])
    return vols


def test_deterministic_fuzz_concurrent_schedules():
    started = time.monotonic()
    rng = random.Random(20270101)
    fence_msg = 10
    dev_ids = [_id(0xA000 + i) for i in range(3)]
    name_pool = ["Doc.pdf", "doc.pdf", "Café.pdf", "Cafe\u0301.pdf", "Pasta", "pasta", "Item"]

    for sched in range(FUZZ_SCHEDULES):
        num_devs = 2 if sched % 2 == 0 else 3
        active_devs = dev_ids[:num_devs]
        dseq = {d: 0 for d in active_devs}
        last_op = {d: "" for d in active_devs}
        op_counter = sched * 10_000 + 1
        node_counter = sched * 10_000 + 5_000
        vol_counter = sched * 10_000 + 50_000

        events: list[RawConfirmedEvent] = []
        msg_id = fence_msg

        def emit(
            dev: str,
            ops: list[dict],
            base: int,
            at: int,
            _dseq: dict[str, int] = dseq,
            _last_op: dict[str, str] = last_op,
            _events: list[RawConfirmedEvent] = events,
        ) -> RawConfirmedEvent:
            nonlocal msg_id, op_counter
            msg_id += 1
            op_counter += 1
            _dseq[dev] += 1
            oid = _id(op_counter)
            ev = _make_raw_event(
                msg_id=msg_id,
                op_id=oid,
                device=dev,
                dseq=_dseq[dev],
                dprev=_last_op[dev],
                base=base,
                at=at,
                ops=ops,
            )
            _last_op[dev] = oid
            _events.append(ev)
            return ev

        # Bootstrap em multi.
        emit(active_devs[0], [{"op": "hello", "label": "D0"}], fence_msg, BASE_AT + 1)
        emit(active_devs[0], [{"op": "writer", "device": active_devs[0]}], msg_id, BASE_AT + 2)
        emit(active_devs[0], [{"op": "mode", "value": "multi"}], msg_id, BASE_AT + 3)
        for idx in range(1, num_devs):
            emit(active_devs[idx], [{"op": "hello", "label": f"D{idx}"}], msg_id, BASE_AT + 3 + idx)

        known_folders: list[str] = []
        known_files: list[str] = []
        expected_vols: set[int] = set()
        revs: dict[str, str] = {}
        content_revs: dict[str, str] = {}
        num_ops = rng.randint(12, 20)

        for step in range(num_ops):
            dev = rng.choice(active_devs)
            # Simula partições escolhendo uma âncora base possivelmente antiga.
            base = rng.randint(fence_msg, msg_id)
            # Relógio deliberadamente não monotônico.
            at = BASE_AT + rng.randint(-1000, 1000)

            choices = ["mkdir", "put_file"]
            if known_folders or known_files:
                choices.extend(["rename", "move", "trash", "restore", "favorite", "open"])
            if known_files:
                choices.extend(["set_content", "record_hash"])
            if known_folders or known_files:
                choices.append("purge")
            if step % 7 == 0:
                choices.append("ack")
            kind = rng.choice(choices)

            if kind == "mkdir":
                node_counter += 1
                nid = _id(node_counter)
                parent = rng.choice([None, *known_folders]) if known_folders else None
                ev = emit(
                    dev,
                    [{"op": "mkdir", "node": nid, "parent": parent, "name": rng.choice(name_pool)}],
                    base,
                    at,
                )
                known_folders.append(nid)
                revs[nid] = last_op[dev]
            elif kind == "put_file":
                node_counter += 1
                vol_counter += 1
                nid = _id(node_counter)
                parent = rng.choice([None, *known_folders]) if known_folders else None
                is_tg = rng.random() < 0.25
                manifest = _manifest(
                    nid,
                    vol_msg=vol_counter,
                    sha=None if is_tg else HASH_A,
                    storage="telegram" if is_tg else None,
                )
                emit(
                    dev,
                    [
                        {
                            "op": "put_file",
                            "node": nid,
                            "parent": parent,
                            "name": rng.choice(name_pool),
                            "mime": None,
                            "manifest": manifest,
                            "integrity": "unknown" if is_tg else "known",
                            "telegram_message_at": None,
                        }
                    ],
                    base,
                    at,
                )
                known_files.append(nid)
                expected_vols.add(vol_counter)
                revs[nid] = last_op[dev]
                content_revs[nid] = last_op[dev]
            elif kind == "set_content":
                target = rng.choice(known_files)
                vol_counter += 1
                expect = content_revs[target] if rng.random() < 0.5 else "stale"
                emit(
                    dev,
                    [
                        {
                            "op": "set_content",
                            "node": target,
                            "expect": expect,
                            "manifest": _manifest(target, vol_msg=vol_counter, sha=HASH_B),
                        }
                    ],
                    base,
                    at,
                )
                expected_vols.add(vol_counter)
                content_revs[target] = last_op[dev]
                revs[target] = last_op[dev]
            elif kind == "rename":
                target = rng.choice([*known_folders, *known_files])
                emit(
                    dev, [{"op": "rename", "node": target, "name": rng.choice(name_pool)}], base, at
                )
                revs[target] = last_op[dev]
            elif kind == "move":
                target = rng.choice([*known_folders, *known_files])
                dest = rng.choice([None, *known_folders, *known_files])
                emit(dev, [{"op": "move", "node": target, "parent": dest}], base, at)
            elif kind == "trash":
                target = rng.choice([*known_folders, *known_files])
                emit(dev, [{"op": "trash", "node": target}], base, at)
                revs[target] = last_op[dev]
            elif kind == "restore":
                target = rng.choice([*known_folders, *known_files])
                emit(dev, [{"op": "restore", "node": target}], base, at)
                revs[target] = last_op[dev]
            elif kind == "favorite":
                target = rng.choice([*known_folders, *known_files])
                emit(
                    dev,
                    [{"op": "favorite", "node": target, "value": rng.choice([True, False])}],
                    base,
                    at,
                )
            elif kind == "open":
                target = rng.choice([*known_folders, *known_files])
                emit(dev, [{"op": "open", "node": target}], base, at)
            elif kind == "record_hash":
                target = rng.choice(known_files)
                emit(
                    dev,
                    [
                        {
                            "op": "record_hash",
                            "node": target,
                            "expect": content_revs[target],
                            "sha256": rng.choice([HASH_A, HASH_C]),
                        }
                    ],
                    base,
                    at,
                )
            elif kind == "purge":
                sample_size = rng.randint(1, min(2, len(known_folders) + len(known_files)))
                targets = sorted(rng.sample([*known_folders, *known_files], sample_size))
                expect = {t: (revs[t] if rng.random() < 0.7 else "stale") for t in targets}
                emit(dev, [{"op": "purge", "nodes": targets, "expect": expect}], base, at)
            else:
                emit(dev, [{"op": "ack"}], base, at)

            # Injeção ocasional de duplicata e evento de outro namespace (I3, I16).
            if rng.random() < 0.15 and events:
                dup_src = rng.choice(events)
                msg_id += 1
                events.append(
                    RawConfirmedEvent(message_id=msg_id, caption=dup_src.caption, body=dup_src.body)
                )
            if rng.random() < 0.10:
                msg_id += 1
                events.append(
                    _make_raw_event(
                        msg_id=msg_id,
                        op_id=_id(op_counter + 9_000_000),
                        device=_id(0xF000),
                        dseq=1,
                        dprev="",
                        base=fence_msg,
                        at=at,
                        ops=[{"op": "hello", "label": "Alien"}],
                        ns=OTHER_NS,
                    )
                )
                op_counter += 1

        # Réplica A: dobra ordenada passo a passo (verifica I5 a cada evento aceito sem custo dobrado).
        state_a = fold_events([], namespace=NS, chat_id=CHAT_ID, fence_message_id=fence_msg)
        expected_preserved: set[int] = set()
        prev_vols: set[int] = set()
        for ev in events:
            parsed = json.loads(ev.body)
            is_local_ns = parsed.get("ns") == NS
            replaced_vols: set[int] = set()
            if is_local_ns:
                for op in parsed.get("ops", ()):
                    if op.get("op") == "set_content":
                        target_before = state_a.nodes.get(op["node"])
                        if (
                            target_before is not None
                            and target_before["kind"] == "file"
                            and target_before["content_rev"] == op["expect"]
                            and isinstance(target_before["manifest"], dict)
                        ):
                            replaced_vols.update(
                                v["msg"] for v in target_before["manifest"]["volumes"]
                            )
            state_a = fold_events(
                [ev], namespace=NS, chat_id=CHAT_ID, fence_message_id=fence_msg, genesis=state_a
            )
            if not is_local_ns:
                continue
            after_vols = {
                v["msg"]
                for n in state_a.nodes.values()
                if isinstance(n["manifest"], dict)
                for v in n["manifest"]["volumes"]
            } | {v for t in state_a.tombstones.values() for v in t["volumes"]}
            expected_preserved.difference_update(replaced_vols)
            for op in parsed.get("ops", ()):
                if op.get("op") in {"put_file", "set_content"}:
                    new_v = {v["msg"] for v in op["manifest"]["volumes"]}
                    if new_v.issubset(after_vols):
                        expected_preserved.update(new_v)
            assert prev_vols - after_vols <= prev_vols - expected_preserved
            prev_vols = after_vols
        hash_a = state_a.state_hash()
        _assert_state_invariants(state_a)
        assert expected_preserved.issubset(prev_vols), f"I5 falhou no schedule {sched}"

        # Réplica B: leitura embaralhada + duplicata de message_id (I1, I2, I3).
        shuffled = list(events)
        if shuffled:
            shuffled.append(rng.choice(shuffled))
        rng.shuffle(shuffled)
        state_b = fold_events(shuffled, namespace=NS, chat_id=CHAT_ID, fence_message_id=fence_msg)
        assert state_b.state_hash() == hash_a

        # Réplica C: checkpoint no ponto médio H + dobra dos eventos > H (I12).
        mid_idx = len(events) // 2
        if mid_idx > 0:
            upto_msg = events[mid_idx - 1].message_id
            prefix = [e for e in events if e.message_id <= upto_msg]
            suffix = [e for e in events if e.message_id > upto_msg]
            pre_state = fold_events(
                prefix, namespace=NS, chat_id=CHAT_ID, fence_message_id=fence_msg
            )
            ckpt = SyncCheckpoint(
                v=2,
                t="ckpt",
                ns=NS,
                op_id=_id(0xC0000000 + sched),
                device=active_devs[0],
                upto=upto_msg,
                fence=fence_msg,
                state=pre_state.to_canonical_dict(),
                state_hash=pre_state.state_hash(),
            )
            ckpt_base = fold_state_from_checkpoint(ckpt)
            ckpt_base.consumed_op_ids.update(pre_state.consumed_op_ids)
            ckpt_base.device_op_history.update(pre_state.device_op_history)
            ckpt_base.device_labels.update(pre_state.device_labels)
            state_c = fold_events(
                suffix,
                namespace=NS,
                chat_id=CHAT_ID,
                fence_message_id=fence_msg,
                genesis=ckpt_base,
            )
            assert state_c.state_hash() == hash_a

        # I16: nenhum dispositivo de outro namespace vazou.
        assert _id(0xF000) not in state_a.devices

        # Projeção especulativa com outbox também preserva I6–I8.
        if sched % 25 == 0:
            dev = active_devs[0]
            op_counter += 1
            raw_p, cap_p = encode_event(
                {
                    "v": 2,
                    "t": "ev",
                    "ns": NS,
                    "op_id": _id(op_counter),
                    "device": dev,
                    "dseq": dseq[dev] + 1,
                    "dprev": last_op[dev],
                    "base": state_a.last_folded_message_id,
                    "at": BASE_AT + 5000,
                    "ops": [
                        {
                            "op": "mkdir",
                            "node": _id(node_counter + 1),
                            "parent": None,
                            "name": "Spec",
                        }
                    ],
                },
                chat_id=CHAT_ID,
            )
            spec = project_with_outbox(
                state_a,
                [
                    OutboxEntry(
                        dseq=dseq[dev] + 1,
                        op_id=_id(op_counter),
                        body=raw_p.decode("utf-8"),
                        caption=cap_p,
                        state="pending",
                        message_id=None,
                        created_at_ns=BASE_AT + 5000,
                    )
                ],
                namespace=NS,
                chat_id=CHAT_ID,
                fence_message_id=fence_msg,
            )
            _assert_state_invariants(spec)

    elapsed = time.monotonic() - started
    assert elapsed < 30.0, f"Fuzz demorou demais: {elapsed:.2f}s"
