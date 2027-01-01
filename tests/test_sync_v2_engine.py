from __future__ import annotations

import json
import random

import pytest

from vaultgram.core.catalog import Catalog
from vaultgram.core.contracts import VaultError
from vaultgram.core.sync_engine import (
    RawConfirmedEvent,
    fold_events,
    genesis_from_db,
)
from vaultgram.core.sync_v2 import (
    collision_candidate_name,
    conflict_copy_name,
    derive_conflict_id,
    encode_canonical,
    encode_event,
    event_caption,
    sha256_hex,
)

NS = "desktop-v1"
CHAT_ID = -100123456
FENCE_MSG = 10
DEV_A = "a" * 32
DEV_B = "b" * 32
DEV_C = "c" * 32
HASH_1 = "1" * 64
HASH_2 = "2" * 64
HASH_3 = "3" * 64
BASE_AT = 1_767_225_600_000_000_000


def _id(seed: int) -> str:
    return f"{seed:032x}"


def _manifest(
    node_id: str,
    *,
    sha256: str | None = HASH_1,
    size: int = 1024,
    chat_id: int = CHAT_ID,
    vol_msg: int = 500,
    storage: str | None = None,
    import_ns: str = NS,
    name: str | None = None,
) -> dict:
    doc: dict = {
        "v": 1,
        "type": "file",
        "id": node_id,
        "size": size,
        "sha256": sha256,
        "volume_size": 2_000_000_000,
        "volumes": [
            {
                "i": 0,
                "size": size,
                "sha256": sha256,
                "chat": chat_id,
                "msg": vol_msg,
                "uid": f"uid-{vol_msg}",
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


def _make_event(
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
    chat_id: int | None = CHAT_ID,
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
        chat_id=chat_id,
    )
    return RawConfirmedEvent(message_id=msg_id, caption=cap, body=raw)


class _Device:
    def __init__(self, device_id: str, op_seed: int):
        self.id = device_id
        self.dseq = 0
        self.last_op = ""
        self._op_seed = op_seed

    def next_event(
        self,
        *,
        msg_id: int,
        base: int,
        at: int,
        ops: list[dict],
        op_id: str | None = None,
        dseq: int | None = None,
        dprev: str | None = None,
        ns: str = NS,
        chat_id: int | None = CHAT_ID,
    ) -> RawConfirmedEvent:
        if op_id is None:
            self._op_seed += 1
            op_id = _id(self._op_seed)
        if dseq is None:
            self.dseq += 1
            use_dseq = self.dseq
        else:
            use_dseq = dseq
        use_dprev = self.last_op if dprev is None else dprev
        ev = _make_event(
            msg_id=msg_id,
            op_id=op_id,
            device=self.id,
            dseq=use_dseq,
            dprev=use_dprev,
            base=base,
            at=at,
            ops=ops,
            ns=ns,
            chat_id=chat_id,
        )
        if dseq is None and dprev is None:
            self.last_op = op_id
        return ev


def _bootstrap_multi() -> tuple[_Device, _Device, list[RawConfirmedEvent]]:
    a = _Device(DEV_A, 1000)
    b = _Device(DEV_B, 2000)
    events = [
        a.next_event(
            msg_id=11,
            base=FENCE_MSG,
            at=BASE_AT + 1,
            ops=[{"op": "hello", "label": "Notebook A"}],
        ),
        a.next_event(
            msg_id=12,
            base=11,
            at=BASE_AT + 2,
            ops=[{"op": "writer", "device": DEV_A}],
        ),
        a.next_event(
            msg_id=13,
            base=12,
            at=BASE_AT + 3,
            ops=[{"op": "mode", "value": "multi"}],
        ),
        b.next_event(
            msg_id=14,
            base=13,
            at=BASE_AT + 4,
            ops=[{"op": "hello", "label": "Android B"}],
        ),
    ]
    return a, b, events


def test_deterministic_convergence_out_of_order_duplicates_and_timestamps(tmp_path):
    a, b, events = _bootstrap_multi()
    folder_a = _id(1)
    file_b = _id(2)
    e1 = a.next_event(
        msg_id=20,
        base=13,
        at=BASE_AT + 100,
        ops=[{"op": "mkdir", "node": folder_a, "parent": None, "name": "Docs"}],
    )
    e2 = b.next_event(
        msg_id=21,
        base=13,
        at=BASE_AT + 50,  # Relógio de B está atrasado em relação a A (ponto A3).
        ops=[
            {
                "op": "put_file",
                "node": file_b,
                "parent": None,
                "name": "Nota.txt",
                "mime": "text/plain",
                "manifest": _manifest(file_b, vol_msg=901),
                "integrity": "known",
                "telegram_message_at": 1_767_225_610,
            }
        ],
    )
    # Duplicata com mesmo op_id em message_id maior deve ser ignorada.
    dup_e1 = RawConfirmedEvent(message_id=25, caption=e1.caption, body=e1.body)
    # Evento de outro namespace deve ser ignorado (I16).
    other_ns_ev = _make_event(
        msg_id=26,
        op_id=_id(9999),
        device=DEV_C,
        dseq=1,
        dprev="",
        base=FENCE_MSG,
        at=BASE_AT + 200,
        ops=[{"op": "hello", "label": "Outro"}],
        ns="other-ns",
    )

    log_ordered = [*events, e1, e2, dup_e1, other_ns_ev]
    log_shuffled = list(log_ordered)
    log_shuffled.append(e2)  # Duplicata exata do mesmo message_id.
    random.Random(42).shuffle(log_shuffled)

    with Catalog(tmp_path / "cat1.db") as cat1, Catalog(tmp_path / "cat2.db") as cat2:
        c1, _ = cat1.fold_and_materialize(
            log_ordered, namespace=NS, chat_id=CHAT_ID, fence_message_id=FENCE_MSG
        )
        c2, _ = cat2.fold_and_materialize(
            log_shuffled, namespace=NS, chat_id=CHAT_ID, fence_message_id=FENCE_MSG
        )

        assert c1.state_hash() == c2.state_hash()
        assert c1.dispositions[25].status == "duplicate"
        assert 26 not in c1.dispositions
        assert c1.nodes[folder_a]["created_at"] == BASE_AT + 100
        assert c1.nodes[file_b]["created_at"] == BASE_AT + 50
        assert cat1.get(folder_a).created_at == BASE_AT + 100
        assert cat2.get(file_b).created_at == BASE_AT + 50
        assert cat1.sync_state().mode == "multi"
        assert DEV_C not in c1.devices

    # Mesmo message_id com payload diferente é erro de integridade.
    corrupt = RawConfirmedEvent(message_id=20, caption=e2.caption, body=e2.body)
    with pytest.raises(VaultError) as exc:
        fold_events(
            [*events, e1, corrupt], namespace=NS, chat_id=CHAT_ID, fence_message_id=FENCE_MSG
        )
    assert exc.value.code == "integrity"


def test_validation_chat_id_base_bounds_and_unsupported_op():
    a, _, events = _bootstrap_multi()
    bad_file = _id(10)
    # Manifesto com chat_id diferente do perfil deve ser rejeitado como invalid_event.
    wrong_chat = a.next_event(
        msg_id=20,
        base=13,
        at=BASE_AT + 20,
        ops=[
            {
                "op": "put_file",
                "node": bad_file,
                "parent": None,
                "name": "Errado.bin",
                "mime": None,
                "manifest": _manifest(bad_file, chat_id=-100999999, vol_msg=700),
                "integrity": "known",
                "telegram_message_at": None,
            }
        ],
        chat_id=None,
    )
    # base < fence_message_id e base >= message_id devem ser invalid_event.
    bad_base_low = a.next_event(
        msg_id=21,
        base=FENCE_MSG - 1,
        at=BASE_AT + 21,
        ops=[{"op": "ack"}],
    )
    bad_base_high = a.next_event(
        msg_id=22,
        base=22,
        at=BASE_AT + 22,
        ops=[{"op": "ack"}],
    )
    # unsupported_op vai para quarentena e marca read_only_reason.
    future_body = encode_canonical(
        {
            "v": 2,
            "t": "ev",
            "ns": NS,
            "op_id": _id(8888),
            "device": DEV_A,
            "dseq": 99,
            "dprev": "",
            "base": 13,
            "at": BASE_AT + 23,
            "ops": [{"op": "future_magic"}],
        }
    ).encode("utf-8")
    future_ev = RawConfirmedEvent(
        message_id=23,
        caption=event_caption(NS, _id(8888), sha256_hex(future_body)),
        body=future_body,
    )

    state = fold_events(
        [*events, wrong_chat, bad_base_low, bad_base_high, future_ev],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    assert bad_file not in state.nodes
    assert state.dispositions[20].status == "invalid"
    assert state.dispositions[21].status == "invalid"
    assert state.dispositions[22].status == "invalid"
    assert state.dispositions[23].status == "quarantined"
    assert state.dispositions[23].reason == "unsupported_op"
    assert state.read_only_reason == "unsupported_op"


def test_single_writer_mode_quarantines_non_writer_and_allows_handoff():
    a = _Device(DEV_A, 100)
    b = _Device(DEV_B, 200)
    f1 = _id(1)
    f2 = _id(2)
    f3 = _id(3)
    events = [
        a.next_event(
            msg_id=11, base=FENCE_MSG, at=BASE_AT + 1, ops=[{"op": "hello", "label": "A"}]
        ),
        a.next_event(msg_id=12, base=11, at=BASE_AT + 2, ops=[{"op": "writer", "device": DEV_A}]),
        b.next_event(msg_id=13, base=12, at=BASE_AT + 3, ops=[{"op": "hello", "label": "B"}]),
        b.next_event(
            msg_id=14,
            base=13,
            at=BASE_AT + 4,
            ops=[{"op": "mkdir", "node": f1, "parent": None, "name": "Bloqueada"}],
        ),
    ]
    state = fold_events(events, namespace=NS, chat_id=CHAT_ID, fence_message_id=FENCE_MSG)
    assert state.mode == "single"
    assert state.writer == DEV_A
    assert f1 not in state.nodes
    assert state.dispositions[14].reason == "not_writer"
    # Como o evento 14 foi rejeitado antes de avançar dseq de B, o próximo evento válido usa dseq=2.
    handoff = _make_event(
        msg_id=15,
        op_id=_id(205),
        device=DEV_B,
        dseq=2,
        dprev=_id(201),
        base=13,
        at=BASE_AT + 5,
        ops=[{"op": "writer", "device": DEV_B}],
    )
    b_write = _make_event(
        msg_id=16,
        op_id=_id(206),
        device=DEV_B,
        dseq=3,
        dprev=_id(205),
        base=15,
        at=BASE_AT + 6,
        ops=[{"op": "mkdir", "node": f2, "parent": None, "name": "Liberada"}],
    )
    a_blocked = a.next_event(
        msg_id=17,
        base=16,
        at=BASE_AT + 7,
        ops=[{"op": "mkdir", "node": f3, "parent": None, "name": "AntigoEscritor"}],
    )
    state2 = fold_events(
        [*events, handoff, b_write, a_blocked],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    assert state2.writer == DEV_B
    assert f2 in state2.nodes
    assert f3 not in state2.nodes
    assert state2.dispositions[17].reason == "not_writer"


def test_set_content_matching_concurrent_and_tombstone():
    a, b, events = _bootstrap_multi()
    folder = _id(10)
    doc = _id(11)
    put_ev = a.next_event(
        msg_id=20,
        base=13,
        at=BASE_AT + 10,
        ops=[
            {"op": "mkdir", "node": folder, "parent": None, "name": "Pasta"},
            {
                "op": "put_file",
                "node": doc,
                "parent": folder,
                "name": "Relatório.pdf",
                "mime": "application/pdf",
                "manifest": _manifest(doc, sha256=HASH_1, vol_msg=101),
                "integrity": "known",
                "telegram_message_at": 1_767_225_601,
            },
        ],
    )
    initial_rev = a.last_op
    # set_content compatível com expect atualiza in-place.
    update_ok = a.next_event(
        msg_id=21,
        base=20,
        at=BASE_AT + 20,
        ops=[
            {
                "op": "set_content",
                "node": doc,
                "expect": initial_rev,
                "manifest": _manifest(doc, sha256=HASH_2, size=2048, vol_msg=102),
            }
        ],
    )
    # set_content concorrente de B com expect antigo cria cópia de conflito com ID derivado.
    concurrent_op_id = _id(2500)
    update_conflict = b.next_event(
        msg_id=22,
        base=20,
        at=BASE_AT + 25,
        op_id=concurrent_op_id,
        ops=[
            {
                "op": "set_content",
                "node": doc,
                "expect": initial_rev,
                "manifest": _manifest(doc, sha256=HASH_3, size=3072, vol_msg=103),
            }
        ],
    )
    # Trash + purge do nó original + set_content tardio sobre tombstone.
    trash_ev = a.next_event(
        msg_id=23,
        base=22,
        at=BASE_AT + 30,
        ops=[{"op": "trash", "node": doc}],
    )
    purge_ev = a.next_event(
        msg_id=24,
        base=23,
        at=BASE_AT + 35,
        ops=[{"op": "purge", "nodes": [doc], "expect": {doc: a.last_op}}],
    )
    tomb_op_id = _id(2501)
    after_tomb_ev = b.next_event(
        msg_id=25,
        base=22,
        at=BASE_AT + 40,
        op_id=tomb_op_id,
        ops=[
            {
                "op": "set_content",
                "node": doc,
                "expect": initial_rev,
                "manifest": _manifest(doc, sha256=HASH_1, size=512, vol_msg=104, name="Final.pdf"),
            }
        ],
    )

    state = fold_events(
        [*events, put_ev, update_ok, update_conflict, trash_ev, purge_ev, after_tomb_ev],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    conflict_copy_id = derive_conflict_id(concurrent_op_id, 0)
    tomb_copy_id = derive_conflict_id(tomb_op_id, 0)

    assert doc not in state.nodes
    assert doc in state.tombstones
    assert conflict_copy_id in state.nodes
    assert state.nodes[conflict_copy_id]["parent_id"] == folder
    assert state.nodes[conflict_copy_id]["name"] == conflict_copy_name("Relatório.pdf", DEV_B)
    assert state.nodes[conflict_copy_id]["sha256"] == HASH_3

    assert tomb_copy_id in state.nodes
    assert state.nodes[tomb_copy_id]["parent_id"] == folder
    assert state.nodes[tomb_copy_id]["name"] == conflict_copy_name("Final.pdf", DEV_B)
    assert state.nodes[tomb_copy_id]["sha256"] == HASH_1

    codes = [c["code"] for c in state.conflicts]
    assert codes.count("content_conflict") == 2


def test_rename_last_wins_and_name_collisions_without_folder_merge():
    a, b, events = _bootstrap_multi()
    f1, f2, x1, x2, x3 = _id(1), _id(2), _id(3), _id(4), _id(5)
    e1 = a.next_event(
        msg_id=20,
        base=13,
        at=BASE_AT + 1,
        ops=[
            {"op": "mkdir", "node": f1, "parent": None, "name": "Projetos"},
            {"op": "mkdir", "node": f2, "parent": None, "name": "projetos"},  # colisão casefold
            {
                "op": "put_file",
                "node": x1,
                "parent": None,
                "name": "Café.pdf",
                "mime": "application/pdf",
                "manifest": _manifest(x1, vol_msg=201),
                "integrity": "known",
                "telegram_message_at": None,
            },
            {
                "op": "put_file",
                "node": x2,
                "parent": None,
                "name": "Cafe\u0301.pdf",  # NFD equivalente a Café.pdf
                "mime": "application/pdf",
                "manifest": _manifest(x2, vol_msg=202),
                "integrity": "known",
                "telegram_message_at": None,
            },
            {
                "op": "put_file",
                "node": x3,
                "parent": None,
                "name": "CAFÉ.pdf",
                "mime": "application/pdf",
                "manifest": _manifest(x3, vol_msg=203),
                "integrity": "known",
                "telegram_message_at": None,
            },
        ],
    )
    # Renomear próprio nó mudando apenas caixa não deve colidir consigo mesmo.
    e_case = a.next_event(
        msg_id=21,
        base=20,
        at=BASE_AT + 2,
        ops=[{"op": "rename", "node": f1, "name": "PROJETOS"}],
    )
    # Renomeações concorrentes: última na ordem canônica vence.
    e_ren_a = a.next_event(
        msg_id=22,
        base=21,
        at=BASE_AT + 100,
        ops=[{"op": "rename", "node": x1, "name": "Straße.pdf"}],
    )
    e_ren_b = b.next_event(
        msg_id=23,
        base=21,
        at=BASE_AT + 10,  # Timestamp menor, message_id maior -> vence.
        ops=[{"op": "rename", "node": x1, "name": "STRASSE.pdf"}],
    )

    state = fold_events(
        [*events, e1, e_case, e_ren_a, e_ren_b],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    # Pastas NÃO são fundidas.
    assert f1 in state.nodes and f2 in state.nodes
    assert state.nodes[f1]["name"] == "PROJETOS"
    assert state.nodes[f2]["name"] == collision_candidate_name("projetos", 2)
    assert state.nodes[x1]["name"] == "STRASSE.pdf"
    assert state.nodes[x2]["name"] == collision_candidate_name("Cafe\u0301.pdf", 2)
    assert state.nodes[x3]["name"] == collision_candidate_name("CAFÉ.pdf", 3)
    assert any(c["code"] == "name_conflict" for c in state.conflicts)


def test_move_cycle_prevention_and_rejection_reasons():
    a, b, events = _bootstrap_multi()
    fa, fb, file_n, trashed_f, purged_f = _id(1), _id(2), _id(3), _id(4), _id(5)
    setup = a.next_event(
        msg_id=20,
        base=13,
        at=BASE_AT + 1,
        ops=[
            {"op": "mkdir", "node": fa, "parent": None, "name": "A"},
            {"op": "mkdir", "node": fb, "parent": None, "name": "B"},
            {
                "op": "put_file",
                "node": file_n,
                "parent": None,
                "name": "Arquivo.bin",
                "mime": None,
                "manifest": _manifest(file_n, vol_msg=301),
                "integrity": "known",
                "telegram_message_at": None,
            },
            {"op": "mkdir", "node": trashed_f, "parent": None, "name": "Lixeira"},
            {"op": "trash", "node": trashed_f},
            {"op": "mkdir", "node": purged_f, "parent": None, "name": "Removida"},
            {"op": "trash", "node": purged_f},
        ],
    )
    purge_ev = a.next_event(
        msg_id=21,
        base=20,
        at=BASE_AT + 2,
        ops=[{"op": "purge", "nodes": [purged_f], "expect": {purged_f: a.last_op}}],
    )
    # Movimentos cruzados: A -> B vence, B -> A gera cycle.
    move_ab = a.next_event(
        msg_id=22,
        base=21,
        at=BASE_AT + 3,
        ops=[{"op": "move", "node": fa, "parent": fb}],
    )
    move_ba = b.next_event(
        msg_id=23,
        base=21,
        at=BASE_AT + 4,
        ops=[
            {"op": "move", "node": fb, "parent": fa},
            {"op": "move", "node": fa, "parent": fa},
            {"op": "move", "node": fa, "parent": trashed_f},
            {"op": "move", "node": fa, "parent": purged_f},
            {"op": "move", "node": fa, "parent": _id(999)},
            {"op": "move", "node": fa, "parent": file_n},
        ],
    )
    state = fold_events(
        [*events, setup, purge_ev, move_ab, move_ba],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    assert state.nodes[fa]["parent_id"] == fb
    assert state.nodes[fb]["parent_id"] is None
    reasons = [c["detail"] for c in state.conflicts if c["code"] == "move_rejected"]
    assert reasons == [
        "cycle",
        "cycle",
        "dest_trashed",
        "dest_removed",
        "dest_missing",
        "dest_not_folder",
    ]


def test_rescue_parent_trash_idempotency_access_ops_and_record_hash():
    a, b, events = _bootstrap_multi()
    root_f, mid_f, child_f, item_f = _id(1), _id(2), _id(3), _id(4)
    setup = a.next_event(
        msg_id=20,
        base=13,
        at=BASE_AT + 10,
        ops=[
            {"op": "mkdir", "node": root_f, "parent": None, "name": "Raiz"},
            {"op": "mkdir", "node": mid_f, "parent": root_f, "name": "Meio"},
            {"op": "mkdir", "node": child_f, "parent": mid_f, "name": "Filho"},
            {
                "op": "put_file",
                "node": item_f,
                "parent": mid_f,
                "name": "Importado.bin",
                "mime": None,
                "manifest": _manifest(item_f, sha256=None, vol_msg=401, storage="telegram"),
                "integrity": "unknown",
                "telegram_message_at": None,
            },
        ],
    )
    item_content_rev = a.last_op
    # Envia mid_f para lixeira duas vezes: primeiro trashed_at deve prevalecer.
    trash_1 = a.next_event(
        msg_id=21,
        base=20,
        at=BASE_AT + 20,
        ops=[{"op": "trash", "node": mid_f}, {"op": "trash", "node": item_f}],
    )
    trash_2 = a.next_event(
        msg_id=22,
        base=21,
        at=BASE_AT + 99,
        ops=[{"op": "trash", "node": mid_f}],
    )
    # Cria nova pasta dentro de child_f (ancestral mid_f na lixeira) -> rescued para root_f.
    reloc_mkdir = _id(50)
    create_in_trashed = b.next_event(
        msg_id=23,
        base=20,
        at=BASE_AT + 30,
        ops=[{"op": "mkdir", "node": reloc_mkdir, "parent": child_f, "name": "Nova"}],
    )
    # Restaura item_f cujo pai mid_f está na lixeira -> rescued para root_f.
    restore_ev = b.next_event(
        msg_id=24,
        base=20,
        at=BASE_AT + 40,
        ops=[{"op": "restore", "node": item_f}],
    )
    # favorite e open NÃO alteram modified_at.
    access_ev = a.next_event(
        msg_id=25,
        base=24,
        at=BASE_AT + 50,
        ops=[{"op": "favorite", "node": item_f, "value": True}, {"op": "open", "node": item_f}],
    )
    # record_hash grava HASH_2; segundo diferente gera hash_conflict mantendo HASH_2.
    hash_1 = a.next_event(
        msg_id=26,
        base=25,
        at=BASE_AT + 60,
        ops=[{"op": "record_hash", "node": item_f, "expect": item_content_rev, "sha256": HASH_2}],
    )
    hash_2 = b.next_event(
        msg_id=27,
        base=26,
        at=BASE_AT + 70,
        ops=[{"op": "record_hash", "node": item_f, "expect": item_content_rev, "sha256": HASH_3}],
    )

    state = fold_events(
        [
            *events,
            setup,
            trash_1,
            trash_2,
            create_in_trashed,
            restore_ev,
            access_ev,
            hash_1,
            hash_2,
        ],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    assert state.nodes[mid_f]["trashed_at"] == BASE_AT + 20
    assert state.nodes[reloc_mkdir]["parent_id"] == root_f
    assert state.nodes[item_f]["parent_id"] == root_f
    assert state.nodes[item_f]["trashed_at"] is None
    assert state.nodes[item_f]["favorite"] is True
    assert state.nodes[item_f]["opened_at"] == BASE_AT + 50
    assert state.nodes[item_f]["sha256"] == HASH_2
    assert state.nodes[item_f]["integrity"] == "recorded"
    assert state.nodes[item_f]["modified_at"] == BASE_AT + 60
    # Verifica que apenas favorite+open não mudam modified_at.
    no_hash_state = fold_events(
        [*events, setup, trash_1, trash_2, create_in_trashed, restore_ev, access_ev],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    assert no_hash_state.nodes[item_f]["modified_at"] == BASE_AT + 40

    codes = [c["code"] for c in state.conflicts]
    assert "created_relocated" in codes
    assert "restored_relocated" in codes
    assert "hash_conflict" in codes


def test_atomic_purge_stale_and_preserves_transfer_volume(tmp_path):
    a, b, events = _bootstrap_multi()
    folder, child = _id(1), _id(2)
    setup = a.next_event(
        msg_id=20,
        base=13,
        at=BASE_AT + 1,
        ops=[
            {"op": "mkdir", "node": folder, "parent": None, "name": "Lote"},
            {
                "op": "put_file",
                "node": child,
                "parent": folder,
                "name": "Doc.pdf",
                "mime": "application/pdf",
                "manifest": _manifest(child, vol_msg=777),
                "integrity": "known",
                "telegram_message_at": None,
            },
        ],
    )
    rev_before_trash = a.last_op
    dseq_after_setup = a.dseq
    trash_ev = a.next_event(
        msg_id=21,
        base=20,
        at=BASE_AT + 2,
        ops=[{"op": "trash", "node": folder}],
    )
    rev_folder = a.last_op

    # Purge com nó fora da lixeira -> purge_stale.
    not_trashed = fold_events(
        [
            *events,
            setup,
            a.next_event(
                msg_id=22,
                base=20,
                at=BASE_AT + 3,
                dseq=dseq_after_setup + 1,
                dprev=rev_before_trash,
                ops=[
                    {
                        "op": "purge",
                        "nodes": sorted([folder, child]),
                        "expect": {folder: rev_before_trash, child: rev_before_trash},
                    }
                ],
            ),
        ],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    assert folder in not_trashed.nodes
    assert any(c["code"] == "purge_stale" for c in not_trashed.conflicts)

    # Purge sem descendente (conjunto aberto) -> purge_stale.
    open_set = fold_events(
        [
            *events,
            setup,
            trash_ev,
            b.next_event(
                msg_id=22,
                base=21,
                at=BASE_AT + 3,
                dseq=2,
                dprev=b.last_op,
                ops=[{"op": "purge", "nodes": [folder], "expect": {folder: rev_folder}}],
            ),
        ],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    assert folder in open_set.nodes
    assert child in open_set.nodes
    assert any(
        c["code"] == "purge_stale" and c["detail"] == "open_descendant" for c in open_set.conflicts
    )

    # Purge com rev divergente -> purge_stale.
    stale_rev = fold_events(
        [
            *events,
            setup,
            trash_ev,
            b.next_event(
                msg_id=22,
                base=21,
                at=BASE_AT + 3,
                dseq=2,
                dprev=b.last_op,
                ops=[
                    {
                        "op": "purge",
                        "nodes": sorted([folder, child]),
                        "expect": {folder: rev_before_trash, child: rev_before_trash},
                    }
                ],
            ),
        ],
        namespace=NS,
        chat_id=CHAT_ID,
        fence_message_id=FENCE_MSG,
    )
    assert folder in stale_rev.nodes
    assert any(
        c["code"] == "purge_stale" and c["detail"] == "rev_mismatch" for c in stale_rev.conflicts
    )

    # Purge válido materializado no SQLite preserva transfer e volume sem erro de FK.
    with Catalog(tmp_path / "purge.db") as catalog:
        catalog.fold_and_materialize(
            [*events, setup, trash_ev],
            namespace=NS,
            chat_id=CHAT_ID,
            fence_message_id=FENCE_MSG,
        )
        with catalog.transaction() as db:
            db.execute(
                "INSERT INTO transfer(node_id, direction, state, path, volume_size, bytes_done) "
                "VALUES(?, 'down', 'running', 'C:\\tmp\\doc.pdf', 1024, 512)",
                (child,),
            )
            db.execute(
                "INSERT INTO volume(node_id, idx, size, sha256, ref) VALUES(?, 0, 1024, ?, 'ref-777')",
                (child, HASH_1),
            )

        purge_ok = a.next_event(
            msg_id=23,
            base=21,
            at=BASE_AT + 4,
            ops=[
                {
                    "op": "purge",
                    "nodes": sorted([folder, child]),
                    "expect": {folder: rev_folder, child: rev_before_trash},
                }
            ],
        )
        canonical, _ = catalog.fold_and_materialize(
            [*events, setup, trash_ev, purge_ok],
            namespace=NS,
            chat_id=CHAT_ID,
            fence_message_id=FENCE_MSG,
        )
        assert folder not in canonical.nodes
        assert child not in canonical.nodes
        assert canonical.tombstones[child]["volumes"] == [777]

        with catalog.transaction() as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("SELECT COUNT(*) FROM node WHERE state='ready'").fetchone()[0] == 0
            assert (
                db.execute("SELECT COUNT(*) FROM transfer WHERE node_id=?", (child,)).fetchone()[0]
                == 1
            )
            assert (
                db.execute("SELECT COUNT(*) FROM volume WHERE node_id=?", (child,)).fetchone()[0]
                == 1
            )
            tomb_row = db.execute(
                "SELECT message_id, parent_id, volumes FROM sync_tombstone WHERE node_id=?",
                (child,),
            ).fetchone()
            assert tomb_row["message_id"] == 23
            assert tomb_row["parent_id"] == folder
            assert json.loads(tomb_row["volumes"]) == [777]


def test_device_fork_and_gap_quarantine_in_sqlite(tmp_path):
    a, b, events = _bootstrap_multi()
    good_f, fork_f, after_fork_f, gap_f = _id(1), _id(2), _id(3), _id(4)
    prev_a_op = a.last_op
    prev_a_dseq = a.dseq + 1
    ev_a1 = a.next_event(
        msg_id=20,
        base=14,
        at=BASE_AT + 1,
        ops=[{"op": "mkdir", "node": good_f, "parent": None, "name": "Ok"}],
    )
    # Mesmo (DEV_A, dseq) com op_id diferente -> device_fork.
    ev_a_fork = _make_event(
        msg_id=21,
        op_id=_id(5555),
        device=DEV_A,
        dseq=prev_a_dseq,
        dprev=prev_a_op,
        base=14,
        at=BASE_AT + 2,
        ops=[{"op": "mkdir", "node": fork_f, "parent": None, "name": "Fork"}],
    )
    assert ev_a1.message_id == 20
    ev_a_after = a.next_event(
        msg_id=22,
        base=21,
        at=BASE_AT + 3,
        ops=[{"op": "mkdir", "node": after_fork_f, "parent": None, "name": "DepoisFork"}],
    )
    # Salto de sequência em B (esperado dseq=2, recebido dseq=4) -> device_gap.
    ev_b_gap = b.next_event(
        msg_id=23,
        base=14,
        at=BASE_AT + 4,
        dseq=4,
        dprev="0" * 32,
        ops=[{"op": "mkdir", "node": gap_f, "parent": None, "name": "Gap"}],
    )

    with Catalog(tmp_path / "quarantine.db") as catalog:
        canonical, _ = catalog.fold_and_materialize(
            [*events, ev_a1, ev_a_fork, ev_a_after, ev_b_gap],
            namespace=NS,
            chat_id=CHAT_ID,
            fence_message_id=FENCE_MSG,
        )
        assert good_f in canonical.nodes
        assert fork_f not in canonical.nodes
        assert after_fork_f not in canonical.nodes
        assert gap_f not in canonical.nodes
        assert canonical.devices[DEV_A]["status"] == "forked"
        assert canonical.devices[DEV_B]["status"] == "quarantined"

        with catalog.transaction() as db:
            q_reasons = {
                row["message_id"]: row["reason"]
                for row in db.execute("SELECT message_id, reason FROM sync_quarantine")
            }
            assert q_reasons == {21: "device_fork", 22: "device_fork", 23: "device_gap"}
            conflicts = [row["code"] for row in db.execute("SELECT code FROM sync_conflict")]
            assert "device_fork" in conflicts


def test_speculative_projection_with_outbox_fts5_and_reconcile(tmp_path):
    a, b, events = _bootstrap_multi()
    parent_f = _id(1)
    setup = a.next_event(
        msg_id=20,
        base=13,
        at=BASE_AT + 1,
        ops=[{"op": "mkdir", "node": parent_f, "parent": None, "name": "Trabalho"}],
    )

    with Catalog(tmp_path / "speculative.db") as catalog:
        # Grava outbox pendente para DEV_A (dseq local 1 e 2) com mkdir de arquivo local.
        local_f = _id(50)
        local_child = _id(51)
        out_raw_1, out_cap_1 = encode_event(
            {
                "v": 2,
                "t": "ev",
                "ns": NS,
                "op_id": _id(1091),
                "device": DEV_A,
                "dseq": a.dseq + 1,
                "dprev": a.last_op,
                "base": 20,
                "at": BASE_AT + 10,
                "ops": [{"op": "mkdir", "node": local_f, "parent": None, "name": "Relatório"}],
            },
            chat_id=CHAT_ID,
        )
        out_raw_2, out_cap_2 = encode_event(
            {
                "v": 2,
                "t": "ev",
                "ns": NS,
                "op_id": _id(1092),
                "device": DEV_A,
                "dseq": a.dseq + 2,
                "dprev": _id(1091),
                "base": 20,
                "at": BASE_AT + 11,
                "ops": [
                    {
                        "op": "put_file",
                        "node": local_child,
                        "parent": parent_f,
                        "name": "Planilha.xlsx",
                        "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        "manifest": _manifest(local_child, vol_msg=801),
                        "integrity": "known",
                        "telegram_message_at": None,
                    }
                ],
            },
            chat_id=CHAT_ID,
        )
        with catalog.transaction() as db:
            catalog.enqueue_outbox(
                db,
                op_id=_id(1091),
                body=out_raw_1.decode("utf-8"),
                caption=out_cap_1,
                expected_dseq=1,
                created_at_ns=BASE_AT + 10,
            )
            catalog.enqueue_outbox(
                db,
                op_id=_id(1092),
                body=out_raw_2.decode("utf-8"),
                caption=out_cap_2,
                expected_dseq=2,
                created_at_ns=BASE_AT + 11,
            )

        canonical_1, spec_1 = catalog.fold_and_materialize(
            [*events, setup],
            namespace=NS,
            chat_id=CHAT_ID,
            fence_message_id=FENCE_MSG,
        )
        assert local_f not in canonical_1.nodes
        assert local_f in spec_1.nodes
        assert local_child in spec_1.nodes
        assert [n.id for n in catalog.search("Planilha")] == [local_child]
        assert catalog.sync_state().last_folded_message_id == 20
        assert catalog.sync_state().dseq == 2

        # Remoto confirma irmão homônimo e envia parent_f para a lixeira.
        remote_ev = b.next_event(
            msg_id=21,
            base=20,
            at=BASE_AT + 15,
            ops=[
                {"op": "mkdir", "node": _id(60), "parent": None, "name": "Relatório"},
                {"op": "trash", "node": parent_f},
            ],
        )
        canonical_2, spec_2 = catalog.fold_and_materialize(
            [*events, setup, remote_ev],
            namespace=NS,
            chat_id=CHAT_ID,
            fence_message_id=FENCE_MSG,
        )
        assert canonical_2.last_folded_message_id == 21
        assert spec_2.nodes[local_f]["name"] == collision_candidate_name("Relatório", 2)
        assert spec_2.nodes[local_child]["parent_id"] is None
        conflict_codes = {c["code"] for c in spec_2.conflicts}
        assert {"name_conflict", "created_relocated"}.issubset(conflict_codes)
        assert catalog.sync_state().last_folded_message_id == 21
        assert catalog.sync_state().dseq == 2

        # Verifica reconstrução via genesis_from_db e nó uploading sobrevivendo à projeção.
        with catalog.transaction() as db:
            loaded = genesis_from_db(db)
            assert loaded.nodes[local_f]["name"] == collision_candidate_name("Relatório", 2)
            assert loaded.last_folded_message_id == 21
            db.execute(
                "INSERT INTO node(id, parent_id, kind, name, name_key, size, sha256, mime, "
                "state, manifest, favorite, trashed_at, created_at, modified_at, opened_at) "
                "VALUES(?, NULL, 'file', 'Relatório.pdf', 'relatório.pdf', 10, NULL, NULL, "
                "'uploading', NULL, 0, NULL, ?, ?, NULL)",
                (_id(77), BASE_AT + 20, BASE_AT + 20),
            )
        remote_collide_upload = b.next_event(
            msg_id=22,
            base=21,
            at=BASE_AT + 25,
            ops=[
                {
                    "op": "put_file",
                    "node": _id(78),
                    "parent": None,
                    "name": "Relatório.pdf",
                    "mime": "application/pdf",
                    "manifest": _manifest(_id(78), vol_msg=802),
                    "integrity": "known",
                    "telegram_message_at": None,
                }
            ],
        )
        catalog.fold_and_materialize(
            [*events, setup, remote_ev, remote_collide_upload],
            namespace=NS,
            chat_id=CHAT_ID,
            fence_message_id=FENCE_MSG,
        )
        up_node = catalog.get(_id(77))
        assert up_node.state == "uploading"
        assert up_node.name == collision_candidate_name("Relatório.pdf", 2)
