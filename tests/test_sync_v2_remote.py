from __future__ import annotations

import json
import threading
from collections import Counter

import pytest

from vaultgram.core.catalog import encode
from vaultgram.core.contracts import (
    Config,
    MessageRef,
    RemoteDocument,
    SyncCheckpoint,
    VaultError,
)
from vaultgram.core.orphans import plan_orphans, require_no_remote_claim
from vaultgram.core.purge import PurgeVolume
from vaultgram.core.service import VaultService
from vaultgram.core.sync_v2 import (
    checkpoint_caption,
    encode_canonical,
    encode_event,
    sha256_hex,
)

CHAT_ID = -100555
NS = "sync-v2-test"
BASE_AT = 1_767_225_600_000_000_000
HASH_A = "a" * 64
HASH_B = "b" * 64


class FakeClock:
    def __init__(self, start_ns: int = BASE_AT):
        self.now_ns = start_ns

    def __call__(self) -> int:
        return self.now_ns

    def advance_seconds(self, seconds: int) -> None:
        self.now_ns += seconds * 10**9


class FakeSyncTransport:
    environment = "simulation"

    def __init__(self, chat_id: int = CHAT_ID):
        self.chat_id = chat_id
        self.data: dict[int, tuple[RemoteDocument, bytes]] = {}
        self.send_counts: Counter[str] = Counter()
        self.accept_then_fail = False
        self.hide_last_sent = False
        self.hidden_captions: set[str] = set()
        self.lock = threading.Lock()
        self.deleted: list[int] = []

    def send(self, path, caption, progress):
        raw = path.read_bytes()
        with self.lock:
            self.send_counts[caption] += 1
            mid = max(self.data, default=0) + 1
            doc = RemoteDocument(MessageRef(self.chat_id, mid, f"uid-{mid}"), caption, len(raw))
            self.data[mid] = (doc, raw)
            fail = self.accept_then_fail
            self.accept_then_fail = False
            if self.hide_last_sent:
                self.hidden_captions.add(caption)
                self.hide_last_sent = False
        if fail:
            raise VaultError("network", "Resposta perdida após envio efetivo.")
        progress(len(raw), len(raw))
        return doc

    def download(self, ref, caption, dest, progress):
        with self.lock:
            if ref.chat_id != self.chat_id or ref.message_id not in self.data:
                raise VaultError("remote_missing", "Documento ausente.")
            doc, raw = self.data[ref.message_id]
        if doc.ref != ref or doc.caption != caption:
            raise VaultError("remote_identity", "Documento divergente.")
        dest.write_bytes(raw)
        progress(len(raw), len(raw))

    def documents(self):
        with self.lock:
            for doc, _ in list(self.data.values()):
                if doc.caption not in self.hidden_captions:
                    yield doc

    def find(self, caption):
        return next((doc for doc in self.documents() if doc.caption == caption), None)

    def get_document(self, chat_id: int, message_id: int):
        with self.lock:
            if chat_id != self.chat_id or message_id not in self.data:
                return None
            return self.data[message_id][0]

    def delete_document(self, expected: RemoteDocument):
        with self.lock:
            self.deleted.append(expected.ref.message_id)
            self.data.pop(expected.ref.message_id, None)

    def inject_raw(self, caption: str, raw: bytes) -> RemoteDocument:
        with self.lock:
            mid = max(self.data, default=0) + 1
            doc = RemoteDocument(MessageRef(self.chat_id, mid, f"uid-{mid}"), caption, len(raw))
            self.data[mid] = (doc, raw)
            return doc


def _config() -> Config:
    return Config(CHAT_ID, NS, volume_size=16)


def _service(path, transport: FakeSyncTransport, clock: FakeClock) -> VaultService:
    return VaultService(path, transport, _config(), clock_ns=clock)


def _id(seed: int) -> str:
    return f"{seed:032x}"


def _manifest(node_id: str, *, vol_msg: int = 900, size: int = 128, sha: str = HASH_A) -> dict:
    return {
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


def _upload_v1_file(svc: VaultService, tmp_path, name: str, data: bytes) -> str:
    src = tmp_path / name
    src.write_bytes(data)
    tid = svc.enqueue_upload(src)
    assert svc.run_ready()[0].state == "done"
    return svc.transfer(tid).node_id


def test_migrate_v1_to_v2_barrier_single_writer_and_discovery(tmp_path):
    transport = FakeSyncTransport()
    clock = FakeClock()
    with _service(tmp_path / "a.db", transport, clock) as svc_a:
        folder = svc_a.mkdir("Projetos")
        file_id = _upload_v1_file(svc_a, tmp_path, "doc.bin", b"0123456789abcdef0123")
        svc_a.sync()

        state = svc_a.migrate_to_sync_v2(label="Notebook A")
        assert state.mode == "single"
        assert state.writer_device == state.device_id
        assert state.fence_message_id is not None
        assert state.fence_seq == 3

        # Tentativa de combinar writer e mode no mesmo evento deve ser rejeitada.
        with pytest.raises(VaultError) as exc:
            svc_a.enqueue_sync_event(
                [{"op": "writer", "device": state.device_id}, {"op": "mode", "value": "multi"}]
            )
        assert exc.value.code == "invalid_state"

        # Verifica que barreira v=2 existe no canal como t="ops".
        fences = [
            json.loads(raw)
            for doc, raw in transport.data.values()
            if '"t":"ops"' in doc.caption and json.loads(raw).get("v") == 2
        ]
        assert len(fences) == 1
        assert fences[0]["op"] == "sync_v2_fence"

        # Novo cliente vazio descobre a barreira e valida genesis_hash.
        with _service(tmp_path / "b.db", transport, clock) as svc_b:
            svc_b.pull_sync_v2()
            st_b = svc_b.sync_state()
            assert st_b.fence_message_id == state.fence_message_id
            assert st_b.genesis_hash == state.genesis_hash
            assert st_b.mode == "single"
            assert st_b.writer_device == state.device_id
            assert svc_b.get(folder).name == "Projetos"
            assert svc_b.get(file_id).name == "doc.bin"


def test_repeated_pull_reconciles_within_same_session_fixes_a2(tmp_path):
    transport = FakeSyncTransport()
    clock = FakeClock()
    with (
        _service(tmp_path / "a.db", transport, clock) as svc_a,
        _service(tmp_path / "b.db", transport, clock) as svc_b,
    ):
        st_a = svc_a.migrate_to_sync_v2(label="A")
        svc_b.pull_sync_v2()
        dev_b = svc_b.sync_state().device_id

        # Libera multi explicitamente em eventos separados para ambos escreverem na mesma sessão.
        svc_a.enqueue_sync_event([{"op": "mode", "value": "multi"}])
        svc_a.publish_outbox()
        svc_a.pull_sync_v2()
        svc_b.pull_sync_v2()
        svc_b.enqueue_sync_event([{"op": "hello", "label": "B"}])
        svc_b.publish_outbox()
        svc_b.pull_sync_v2()

        # Primeira reconciliação na sessão de A.
        svc_a.sync()
        assert svc_a.sync_state().mode == "multi"
        assert st_a.device_id != dev_b

        # B cria uma pasta e publica; A continua na MESMA sessão e deve enxergar imediatamente.
        new_folder = _id(42)
        svc_b.enqueue_sync_event(
            [{"op": "mkdir", "node": new_folder, "parent": None, "name": "Nova"}]
        )
        svc_b.publish_outbox()
        svc_b.pull_sync_v2()

        svc_a.sync()
        assert svc_a.get(new_folder).name == "Nova"

        # B renomeia a pasta; A puxa de novo na mesma sessão (sem ficar preso em _checked=True).
        svc_b.enqueue_sync_event([{"op": "rename", "node": new_folder, "name": "Renomeada"}])
        svc_b.publish_outbox()
        svc_b.pull_sync_v2()

        svc_a.sync()
        assert svc_a.get(new_folder).name == "Renomeada"


def test_outbox_send_flight_find_lost_response_blocks_following_dseq(tmp_path):
    transport = FakeSyncTransport()
    clock = FakeClock()
    with _service(tmp_path / "a.db", transport, clock) as svc:
        svc.migrate_to_sync_v2(label="A")
        f1, f2 = _id(1), _id(2)
        e1 = svc.enqueue_sync_event([{"op": "mkdir", "node": f1, "parent": None, "name": "Um"}])
        e2 = svc.enqueue_sync_event([{"op": "mkdir", "node": f2, "parent": None, "name": "Dois"}])

        # Envio de e1 é efetivado mas resposta se perde e find() ainda não vê a mensagem.
        transport.accept_then_fail = True
        transport.hide_last_sent = True
        with pytest.raises(VaultError) as exc1:
            svc.publish_outbox()
        assert exc1.value.code == "send_unconfirmed"
        assert transport.send_counts[e1.caption] == 1
        assert transport.send_counts[e2.caption] == 0

        entries = {e.dseq: e.state for e in svc._catalog.outbox_entries()}
        assert entries[e1.dseq] == "uncertain"
        assert entries[e2.dseq] == "pending"

        # Nova tentativa enquanto find(VG1) ainda não localiza e1 NÃO deve reenviar.
        with pytest.raises(VaultError) as exc2:
            svc.publish_outbox()
        assert exc2.value.code == "send_unconfirmed"
        assert transport.send_counts[e1.caption] == 1
        assert transport.send_counts[e2.caption] == 0

        # Quando find(VG1) passa a localizar e1, confirma sem reenviar e publica e2.
        transport.hidden_captions.clear()
        published = svc.publish_outbox()
        assert published == 2
        assert transport.send_counts[e1.caption] == 1
        assert transport.send_counts[e2.caption] == 1
        assert all(e.state == "confirmed" for e in svc._catalog.outbox_entries())


def test_checkpoint_v2_settle_horizon_and_recovery_with_newer_events(tmp_path):
    transport = FakeSyncTransport()
    clock = FakeClock()
    with _service(tmp_path / "a.db", transport, clock) as svc_a:
        svc_a.migrate_to_sync_v2(label="A")
        f1 = _id(10)
        svc_a.enqueue_sync_event([{"op": "mkdir", "node": f1, "parent": None, "name": "Base"}])
        svc_a.publish_outbox()
        svc_a.pull_sync_v2()

        # Antes de T_settle (120s), publicar checkpoint deve falhar.
        with pytest.raises(VaultError) as exc:
            svc_a.publish_checkpoint_v2()
        assert exc.value.code == "unstable_horizon"

        # Segundo scan limpo após 125s estabiliza o horizonte H.
        clock.advance_seconds(125)
        svc_a.pull_sync_v2()
        h_msg = svc_a.sync_state().stable_horizon_message_id
        assert h_msg > 0
        ckpt_ref = svc_a.publish_checkpoint_v2()
        assert ckpt_ref.message_id > h_msg

        # Injeta checkpoint adulterado com upto ainda maior (deve ser ignorado com mismatch).
        tampered_ckpt = SyncCheckpoint(
            v=2,
            t="ckpt",
            ns=NS,
            op_id=_id(999),
            device=svc_a.sync_state().device_id,
            upto=h_msg + 1,
            fence=svc_a.sync_state().fence_message_id,
            state={
                "conflicts": [],
                "devices": {},
                "mode": "single",
                "nodes": [],
                "tombstones": {},
                "writer": None,
            },
            state_hash=HASH_B,
        )
        bad_raw = encode_canonical(
            {
                "v": 2,
                "t": "ckpt",
                "ns": NS,
                "op_id": tampered_ckpt.op_id,
                "device": tampered_ckpt.device,
                "upto": tampered_ckpt.upto,
                "fence": tampered_ckpt.fence,
                "state": tampered_ckpt.state,
                "state_hash": tampered_ckpt.state_hash,
            }
        ).encode("utf-8")
        transport.inject_raw(
            checkpoint_caption(NS, tampered_ckpt.upto, tampered_ckpt.op_id, sha256_hex(bad_raw)),
            bad_raw,
        )

        # Publica novo evento após o checkpoint (message_id > H).
        f2 = _id(11)
        svc_a.enqueue_sync_event([{"op": "mkdir", "node": f2, "parent": None, "name": "Depois"}])
        svc_a.publish_outbox()
        svc_a.pull_sync_v2()
        expected_hash = json.loads(
            svc_a._catalog._db.execute(
                "SELECT value FROM meta WHERE key='sync_v2_canonical'"
            ).fetchone()[0]
        )

        # Novo cliente recupera via checkpoint válido H + eventos > H e ignora o adulterado.
        with _service(tmp_path / "b.db", transport, clock) as svc_b:
            svc_b.pull_sync_v2()
            assert svc_b.get(f1).name == "Base"
            assert svc_b.get(f2).name == "Depois"
            actual_hash = json.loads(
                svc_b._catalog._db.execute(
                    "SELECT value FROM meta WHERE key='sync_v2_canonical'"
                ).fetchone()[0]
            )
            assert actual_hash == expected_hash


def test_fork_on_earlier_dseq_detected_after_sqlite_reload(tmp_path):
    transport = FakeSyncTransport()
    clock = FakeClock()
    db_path = tmp_path / "fork.db"
    with _service(db_path, transport, clock) as svc:
        st = svc.migrate_to_sync_v2(label="A")
        dev_a = st.device_id
        fence_msg = st.fence_message_id
        # Aplica dseq=3 (dseq=1 hello, dseq=2 writer já foram aplicados na migração).
        svc.enqueue_sync_event([{"op": "mkdir", "node": _id(1), "parent": None, "name": "Pasta3"}])
        svc.publish_outbox()
        svc.pull_sync_v2()
        with svc._catalog.transaction() as db:
            row_d1 = db.execute(
                "SELECT op_id FROM sync_event WHERE device=? AND dseq=1", (dev_a,)
            ).fetchone()
            assert row_d1 is not None
            d1_op = row_d1["op_id"]

    # Injeta evento clonado/forkado com dseq=2 e op_id distinto após fechar o SQLite.
    fork_raw, fork_cap = encode_event(
        {
            "v": 2,
            "t": "ev",
            "ns": NS,
            "op_id": _id(7777),
            "device": dev_a,
            "dseq": 2,
            "dprev": d1_op,
            "base": fence_msg,
            "at": BASE_AT + 999,
            "ops": [{"op": "writer", "device": dev_a}],
        },
        chat_id=CHAT_ID,
    )
    fork_doc = transport.inject_raw(fork_cap, fork_raw)

    # Reabre o SQLite e executa pull: genesis_from_db deve detectar fork em dseq=2 < last_dseq=3.
    with _service(db_path, transport, clock) as svc:
        svc.pull_sync_v2()
        with svc._catalog.transaction() as db:
            q_row = db.execute(
                "SELECT reason FROM sync_quarantine WHERE message_id=?",
                (fork_doc.ref.message_id,),
            ).fetchone()
            assert q_row is not None
            assert q_row["reason"] == "device_fork"
            dev_row = db.execute(
                "SELECT status FROM sync_device WHERE device=?", (dev_a,)
            ).fetchone()
            assert dev_row["status"] == "forked"
        assert svc.get(_id(1)).name == "Pasta3"


def test_remote_removed_pauses_transfer_without_fk_loss_and_allows_cancel(tmp_path):
    transport = FakeSyncTransport()
    clock = FakeClock()
    with _service(tmp_path / "a.db", transport, clock) as svc:
        file_id = _upload_v1_file(svc, tmp_path, "remover.bin", b"0123456789abcdef")
        svc.sync()
        svc.migrate_to_sync_v2(label="A")

        dest = tmp_path / "down.bin"
        tid = svc.enqueue_download(file_id, dest)
        assert svc.transfer(tid).state == "queued"

        # Simula trash + purge remoto do arquivo enquanto o download está pendente.
        rev_trash = svc.enqueue_sync_event([{"op": "trash", "node": file_id}]).op_id
        svc.enqueue_sync_event(
            [{"op": "purge", "nodes": [file_id], "expect": {file_id: rev_trash}}]
        )
        svc.publish_outbox()
        svc.pull_sync_v2()

        status = svc.transfer(tid)
        assert status.state == "paused"
        assert status.pause_reason == "remote_removed"
        assert status.error == "remote_removed"
        assert status.stage == "remote_removed"

        # Retomar deve falhar com remote_removed; cancelar deve funcionar sem erro de FK.
        with pytest.raises(VaultError) as exc:
            svc.resume(tid)
        assert exc.value.code == "remote_removed"

        with svc._catalog.transaction() as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("SELECT COUNT(*) FROM transfer WHERE id=?", (tid,)).fetchone()[0] == 1
            assert (
                db.execute("SELECT COUNT(*) FROM volume WHERE node_id=?", (file_id,)).fetchone()[0]
                == 1
            )

        svc.cancel(tid)
        assert svc.transfer(tid).state == "cancelled"
        with svc._catalog.transaction() as db:
            assert db.execute("SELECT COUNT(*) FROM transfer WHERE id=?", (tid,)).fetchone()[0] == 1
            assert (
                db.execute("SELECT COUNT(*) FROM volume WHERE node_id=?", (file_id,)).fetchone()[0]
                == 1
            )


def test_orphans_recognizes_v2_captions_protects_refs_and_enforces_d1_d5(tmp_path):
    transport = FakeSyncTransport()
    clock = FakeClock()
    with _service(tmp_path / "a.db", transport, clock) as svc:
        file_id = _upload_v1_file(svc, tmp_path, "orig.bin", b"0123456789abcdef")
        svc.sync()
        st = svc.migrate_to_sync_v2(label="A")

        # Cria volume compartilhado em outbox, quarentena (legacy_after_fence) e checkpoint.
        outbox_node = _id(30)
        svc.enqueue_sync_event(
            [
                {
                    "op": "put_file",
                    "node": outbox_node,
                    "parent": None,
                    "name": "outbox.bin",
                    "mime": None,
                    "manifest": _manifest(outbox_node, vol_msg=888, size=64),
                    "integrity": "known",
                    "telegram_message_at": None,
                }
            ]
        )
        legacy_node = _id(31)
        legacy_body = encode(
            {
                "v": 1,
                "nodes": [
                    {
                        "id": legacy_node,
                        "kind": "file",
                        "state": "ready",
                        "manifest": encode(_manifest(legacy_node, vol_msg=889, size=64)),
                    }
                ],
            }
        )
        ckpt_node = _id(32)
        ckpt_state = encode(
            {
                "nodes": [
                    {
                        "id": ckpt_node,
                        "kind": "file",
                        "manifest": _manifest(ckpt_node, vol_msg=890, size=64),
                    }
                ]
            }
        )
        raw_out_only, cap_out_only = encode_event(
            {
                "v": 2,
                "t": "ev",
                "ns": NS,
                "op_id": _id(330),
                "device": st.device_id,
                "dseq": 99,
                "dprev": "",
                "base": st.fence_message_id,
                "at": BASE_AT + 100,
                "ops": [
                    {
                        "op": "put_file",
                        "node": _id(33),
                        "parent": None,
                        "name": "outbox_only.bin",
                        "mime": None,
                        "manifest": _manifest(_id(33), vol_msg=887, size=64),
                        "integrity": "known",
                        "telegram_message_at": None,
                    }
                ],
            },
            chat_id=CHAT_ID,
        )
        with svc._catalog.transaction() as db:
            db.execute(
                "INSERT INTO sync_outbox(dseq, op_id, body, caption, state, message_id, created_at_ns) "
                "VALUES(99, ?, ?, ?, 'pending', NULL, ?)",
                (_id(330), raw_out_only.decode("utf-8"), cap_out_only, BASE_AT + 100),
            )
            db.execute(
                "INSERT INTO sync_quarantine("
                "message_id, device, dseq, op_id, reason, detail, body, caption, recorded_at_ns"
                ") VALUES(99, NULL, NULL, NULL, 'legacy_after_fence', 'seq=9', ?, 'VG1 {}', 0)",
                (legacy_body,),
            )
            db.execute(
                "INSERT INTO sync_checkpoint("
                "upto, op_id, device, fence, state_hash, state_json, remote_message_id"
                ") VALUES(50, ?, ?, ?, ?, ?, NULL)",
                (_id(50), st.device_id, st.fence_message_id, HASH_A, ckpt_state),
            )
            plan = plan_orphans(db, svc.config)

        issue_codes = {issue.code for issue in plan.issues}
        # Ponto A11: marcadores send: de ev não podem gerar invalid_publication_reference.
        assert "invalid_publication_reference" not in issue_codes
        assert "sync_v2_gc_disabled" in issue_codes
        assert "sync_v2_uncertain" in issue_codes
        assert not plan.discardable.volumes

        used_msgs = {v.message_id for v in plan.used.volumes}
        recoverable_msgs = {v.message_id for v in plan.recoverable.volumes}
        assert 888 in used_msgs
        assert {887, 889, 890}.issubset(recoverable_msgs)

        # Travas D1, D4 e D5.
        assert svc.prepare_retention() is None
        with pytest.raises(VaultError) as exc_orphan:
            svc.start_orphan_cleanup(plan, confirm=True)
        assert exc_orphan.value.code == "purge_unsupported"

        purge_plan = svc.plan_purge([file_id])
        assert "sync_v2_purge_disabled" in {b.code for b in purge_plan.blockers}
        with pytest.raises(VaultError) as exc_purge:
            svc.start_purge(purge_plan, confirm=True)
        assert exc_purge.value.code == "purge_unsupported"

        # require_no_remote_claim recusa limpeza de órfãos quando há metadado v2 no canal.
        dummy_vol = PurgeVolume(MessageRef(CHAT_ID, 777, "u777"), "VG1 {}", 10, HASH_A)
        with pytest.raises(VaultError) as exc_remote:
            require_no_remote_claim(svc._remote, dummy_vol)
        assert exc_remote.value.code == "purge_unsupported"
