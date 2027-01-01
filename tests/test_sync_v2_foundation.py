import hashlib
import json
import sqlite3
import uuid

import pytest

from vaultgram.core.catalog import MIGRATIONS, Catalog
from vaultgram.core.contracts import (
    SYNC_PROTOCOL_VERSION,
    SyncCheckpoint,
    SyncEvent,
    SyncFence,
    VaultError,
)
from vaultgram.core.remote import RemoteStore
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
    derive_collision_id,
    derive_conflict_id,
    encode_canonical,
    encode_canonical_bytes,
    encode_checkpoint,
    encode_event,
    encode_fence,
    event_caption,
    fence_caption,
    name_key,
    sha256_hex,
    split_name,
    verify_caption,
)

DEV_A = "3b7a0c0e6f9d4a0f9d1e2c3b4a5f6e7d"
OP_1 = "9f1c0c0e6f9d4a0f9d1e2c3b4a5f6e7d"
OP_2 = "77aa0c0e6f9d4a0f9d1e2c3b4a5f6e7d"
NODE_1 = "ab120c0e6f9d4a0f9d1e2c3b4a5f6e7d"
NODE_2 = "cd340c0e6f9d4a0f9d1e2c3b4a5f6e7d"
HEX_A = "a" * 64
HEX_B = "b" * 64


def sample_manifest(node_id: str = NODE_1, *, chat_id: int = -100123456) -> dict:
    return {
        "v": 1,
        "type": "file",
        "id": node_id,
        "size": 1024,
        "sha256": HEX_A,
        "volume_size": 2_000_000_000,
        "volumes": [
            {
                "i": 0,
                "size": 1024,
                "sha256": HEX_A,
                "chat": chat_id,
                "msg": 104857600,
                "uid": "uid-vol-0",
            }
        ],
    }


def sample_state_node(node_id: str = NODE_1, *, name: str = "Relatório.pdf") -> dict:
    return {
        "id": node_id,
        "parent_id": None,
        "kind": "file",
        "name": name,
        "size": 1024,
        "sha256": HEX_A,
        "mime": "application/pdf",
        "favorite": False,
        "trashed_at": None,
        "created_at": 1767225600000000000,
        "modified_at": 1767225600000000000,
        "opened_at": None,
        "source_created_at": None,
        "source_modified_at": None,
        "telegram_message_at": None,
        "integrity": "known",
        "manifest": sample_manifest(node_id),
        "rev": OP_1,
        "content_rev": OP_1,
    }


def test_canonical_json_encoding_and_strict_decoding():
    obj = {
        "z": 1,
        "a": 'Relatório\t"ok"\\\n\x01',
        "big": (1 << 55) + 7,
        "neg": -((1 << 62) + 3),
        "flag": True,
        "empty": None,
    }
    encoded = encode_canonical(obj)
    assert encoded == (
        '{"a":"Relatório\\t\\"ok\\"\\\\\\n\\u0001","big":36028797018963975,'
        '"empty":null,"flag":true,"neg":-4611686018427387907,"z":1}'
    )
    raw = encode_canonical_bytes(obj)
    assert decode_canonical_json(raw) == obj


@pytest.mark.parametrize(
    "bad_raw",
    [
        b'\xef\xbb\xbf{"a":1}',
        b'{"a":1.5}',
        b'{"a":1e5}',
        b'{"a":-0}',
        b'{"a":NaN}',
        b'{"a":Infinity}',
        f'{{"a":{2**63}}}'.encode(),
        f'{{"a":{-(2**63)}}}'.encode(),
        b'{"a":1,"a":2}',
        '{"ç":1}'.encode(),
        b"[1,2,3]",
        b"",
    ],
)
def test_canonical_json_rejects_invalid_inputs(bad_raw):
    with pytest.raises(VaultError) as exc:
        decode_canonical_json(bad_raw)
    assert exc.value.code == "integrity"


def test_canonical_json_rejects_surrogates_and_floats_on_encode():
    with pytest.raises(VaultError):
        encode_canonical({"x": "\ud800"})
    with pytest.raises(VaultError):
        encode_canonical({"x": 3.14})
    with pytest.raises(VaultError):
        encode_canonical({"ç": 1})


def test_derive_and_conflict_naming_deterministic():
    expected = hashlib.sha256(f"vaultgram:conflict:{OP_1}:0".encode()).hexdigest()[:32]
    assert derive("conflict", OP_1, 0) == expected
    assert derive_conflict_id(OP_1, 0) == expected
    assert derive_collision_id(OP_1, 3) == derive("collision", OP_1, 3)
    assert len(expected) == 32

    with pytest.raises(VaultError):
        derive("bad:tag", OP_1, 0)
    with pytest.raises(VaultError):
        derive("conflict", "not-a-uuid", 0)
    with pytest.raises(VaultError):
        derive("conflict", OP_1, -1)

    assert split_name("foto.tar.gz") == ("foto.tar", ".gz")
    assert split_name(".env") == (".env", "")
    assert split_name("arquivo." + "x" * 16) == ("arquivo." + "x" * 16, "")
    assert conflict_copy_name("Relatório.pdf", DEV_A) == "Relatório (conflito 3b7a0c).pdf"
    assert collision_candidate_name("Relatório.pdf", 2) == "Relatório (2).pdf"

    # Contagem por pontos de código Unicode (emojis fora do BMP contam 1 ponto de código cada)
    long_emoji_name = ("😀" * 251) + ".pdf"
    assert len(long_emoji_name) == 255
    candidate = collision_candidate_name(long_emoji_name, 2)
    assert len(candidate) == 255
    assert candidate.endswith(" (2).pdf")
    conflict = conflict_copy_name(long_emoji_name, DEV_A)
    assert len(conflict) == 255
    assert conflict.endswith(" (conflito 3b7a0c).pdf")


def test_name_key_unicode_normalization_casefold_and_limits():
    composed = "Café Crème"
    decomposed = "Cafe\u0301 Cre\u0300me"
    assert name_key(composed) == name_key(decomposed)
    assert name_key("Straße") == name_key("STRASSE")
    assert name_key("  Relatório  FINAL  ") == "  relatório  final  "

    # 255 pontos de código com emojis (510 unidades UTF-16 no Android, mas 255 code points)
    assert len(name_key("🚀" * 255)) == 255

    for invalid in (
        "",
        "   ",
        ".",
        "..",
        "a/b",
        "a\\b",
        "a\x00b",
        "x" * 256,
        "😀" * 256,
        "bad\ud800name",
    ):
        with pytest.raises(VaultError) as exc:
            name_key(invalid)
        assert exc.value.code == "invalid_name"


def test_event_v2_roundtrip_all_ops_and_captions():
    hello_event = SyncEvent(
        v=SYNC_PROTOCOL_VERSION,
        t="ev",
        ns="desktop-v1",
        op_id=OP_1,
        device=DEV_A,
        dseq=1,
        dprev="",
        base=104857600,
        at=1767225600000000000,
        ops=({"op": "hello", "label": "Notebook Windows"},),
    )
    raw, caption = encode_event(hello_event)
    assert caption == event_caption("desktop-v1", OP_1, sha256_hex(raw))
    assert decode_event(raw, caption=caption, expected_ns="desktop-v1") == hello_event

    multi_ops = (
        {"op": "mkdir", "node": NODE_1, "parent": None, "name": "Projetos"},
        {
            "op": "put_file",
            "node": NODE_2,
            "parent": NODE_1,
            "name": "Orçamento.pdf",
            "mime": "application/pdf",
            "manifest": sample_manifest(NODE_2),
            "integrity": "known",
            "telegram_message_at": 1767225600,
        },
        {"op": "set_content", "node": NODE_2, "expect": OP_1, "manifest": sample_manifest(NODE_2)},
        {"op": "rename", "node": NODE_2, "name": "Orçamento Final.pdf"},
        {"op": "move", "node": NODE_2, "parent": None},
        {"op": "favorite", "node": NODE_2, "value": True},
        {"op": "open", "node": NODE_2},
        {"op": "record_hash", "node": NODE_2, "expect": OP_1, "sha256": HEX_B},
        {"op": "trash", "node": NODE_2},
        {"op": "restore", "node": NODE_2},
        {"op": "abandon_upload", "node": NODE_2},
        {"op": "ack"},
        {"op": "writer", "device": DEV_A},
        {"op": "retire", "device": DEV_A},
        {"op": "mode", "value": "single"},
    )
    batch_event = SyncEvent(
        v=2,
        t="ev",
        ns="desktop-v1",
        op_id=OP_2,
        device=DEV_A,
        dseq=2,
        dprev=OP_1,
        base=104857601,
        at=1767225601000000000,
        ops=multi_ops,
    )
    raw_batch, cap_batch = encode_event(batch_event)
    assert decode_event(raw_batch, caption=cap_batch, expected_ns="desktop-v1") == batch_event

    purge_event = SyncEvent(
        v=2,
        t="ev",
        ns="desktop-v1",
        op_id=OP_2,
        device=DEV_A,
        dseq=3,
        dprev=OP_1,
        base=104857602,
        at=1767225602000000000,
        ops=({"op": "purge", "nodes": [NODE_1, NODE_2], "expect": {NODE_1: OP_1, NODE_2: ""}},),
    )
    raw_purge, cap_purge = encode_event(purge_event)
    assert decode_event(raw_purge, caption=cap_purge, expected_ns="desktop-v1") == purge_event


def test_event_v2_schema_validation_errors():
    base_event = {
        "v": 2,
        "t": "ev",
        "ns": "desktop-v1",
        "op_id": OP_1,
        "device": DEV_A,
        "dseq": 2,
        "dprev": OP_2,
        "base": 10,
        "at": 100,
        "ops": [{"op": "ack"}],
    }

    # Campo extra no envelope
    with pytest.raises(VaultError):
        encode_event({**base_event, "extra": 1})

    # hello fora de dseq=1
    with pytest.raises(VaultError):
        encode_event({**base_event, "ops": [{"op": "hello", "label": "pc"}]})

    # purge combinado com outra op
    with pytest.raises(VaultError):
        encode_event(
            {
                **base_event,
                "ops": [
                    {"op": "purge", "nodes": [NODE_1], "expect": {NODE_1: ""}},
                    {"op": "ack"},
                ],
            }
        )

    # purge com nodes fora de ordem ou expect divergente
    with pytest.raises(VaultError):
        encode_event(
            {
                **base_event,
                "ops": [
                    {"op": "purge", "nodes": [NODE_2, NODE_1], "expect": {NODE_1: "", NODE_2: ""}}
                ],
            }
        )
    with pytest.raises(VaultError):
        encode_event(
            {**base_event, "ops": [{"op": "purge", "nodes": [NODE_1], "expect": {NODE_2: ""}}]}
        )

    # Operação desconhecida gera unsupported_op
    with pytest.raises(VaultError) as exc:
        encode_event({**base_event, "ops": [{"op": "future_op"}]})
    assert exc.value.code == "unsupported_op"

    # Legenda não canônica ou com hash/ns adulterado
    raw, valid_cap = encode_event(base_event)
    non_canonical_cap = "VG1 " + json.dumps(
        json.loads(valid_cap[4:]), sort_keys=True, separators=(", ", ": ")
    )
    with pytest.raises(VaultError):
        verify_caption(non_canonical_cap, raw, expected_kind="ev", expected_ns="desktop-v1")
    with pytest.raises(VaultError):
        decode_event(raw, caption=valid_cap, expected_ns="outro-ns")


def test_checkpoint_state_hash_and_fence_v1_incompatibility():
    state_a = {
        "nodes": [sample_state_node(NODE_2, name="B.pdf"), sample_state_node(NODE_1, name="A.pdf")],
        "tombstones": {
            NODE_2: {"msg": 50, "parent": None, "volumes": [100]},
            NODE_1: {"msg": 40, "parent": None, "volumes": [99]},
        },
        "devices": {
            DEV_A: {"hello_msg": 11, "dseq": 3, "last_op": OP_2, "ack_base": 20, "status": "active"}
        },
        "writer": DEV_A,
        "mode": "single",
        "conflicts": [
            {"msg": 25, "index": 0, "code": "name_conflict", "node": NODE_1, "detail": ""}
        ],
    }
    state_b = {
        **state_a,
        "nodes": list(reversed(state_a["nodes"])),
    }
    h1 = compute_state_hash(state_a)
    h2 = compute_state_hash(state_b)
    assert h1 == h2

    ckpt = SyncCheckpoint(
        v=2,
        t="ckpt",
        ns="desktop-v1",
        op_id=OP_1,
        device=DEV_A,
        upto=100,
        fence=10,
        state=state_a,
        state_hash=h1,
    )
    raw_ckpt, cap_ckpt = encode_checkpoint(ckpt)
    assert cap_ckpt == checkpoint_caption("desktop-v1", 100, OP_1, sha256_hex(raw_ckpt))
    decoded_ckpt = decode_checkpoint(raw_ckpt, caption=cap_ckpt, expected_ns="desktop-v1")
    assert decoded_ckpt.state_hash == h1
    assert [n["id"] for n in decoded_ckpt.state["nodes"]] == [NODE_1, NODE_2]

    # Checkpoint com state_hash adulterado gera checkpoint_mismatch
    bad_ckpt_dict = {**json.loads(raw_ckpt), "state_hash": HEX_B}
    with pytest.raises(VaultError) as exc:
        encode_checkpoint(bad_ckpt_dict)
    assert exc.value.code == "checkpoint_mismatch"

    # Barreira v1->v2
    fence = SyncFence(
        v=2,
        seq=4,
        prev=OP_1,
        token=OP_2,
        op="sync_v2_fence",
        device=DEV_A,
        genesis_hash=h1,
    )
    raw_fence, cap_fence = encode_fence(fence, "desktop-v1")
    assert cap_fence == fence_caption("desktop-v1", 4, OP_2, sha256_hex(raw_fence))
    assert decode_fence(raw_fence, caption=cap_fence, expected_ns="desktop-v1") == fence

    # Cliente v1 (_read_metadata) DEVE rejeitar a barreira v2 com integrity (§10.1)
    cap_dict = json.loads(cap_fence[4:])
    with pytest.raises(VaultError) as v1_exc:
        RemoteStore._read_metadata(
            len(raw_fence),
            cap_dict,
            lambda dest: dest.write_bytes(raw_fence),
        )
    assert v1_exc.value.code == "integrity"


def test_sqlite_migration_fixes_a4_and_preserves_existing_data(tmp_path):
    db_path = tmp_path / "legacy_v12.db"
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    for idx in range(12):
        conn.executescript(
            f"BEGIN IMMEDIATE;{MIGRATIONS[idx]} PRAGMA user_version={idx + 1};COMMIT;"
        )

    now = 1767225600000000000
    conn.execute(
        "INSERT INTO node(id, parent_id, kind, name, name_key, size, sha256, mime, state, "
        "manifest, favorite, trashed_at, created_at, modified_at, opened_at) "
        "VALUES(?, NULL, 'file', 'Dados.bin', 'dados.bin', 100, ?, 'application/octet-stream', "
        "'ready', NULL, 0, NULL, ?, ?, NULL)",
        (NODE_1, HEX_A, now, now),
    )
    conn.execute(
        "INSERT INTO transfer(node_id, direction, state, path, volume_size, checkpoint, bytes_done) "
        "VALUES(?, 'down', 'running', 'C:\\tmp\\dados.bin', 100, 0, 50)",
        (NODE_1,),
    )
    conn.execute(
        "INSERT INTO volume(node_id, idx, size, sha256, ref) VALUES(?, 0, 100, ?, 'ref-0')",
        (NODE_1, HEX_A),
    )
    conn.close()

    with Catalog(db_path) as catalog, catalog.transaction() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []

        # Colunas rev/content_rev herdadas como ''
        node_row = db.execute("SELECT rev, content_rev FROM node WHERE id=?", (NODE_1,)).fetchone()
        assert (node_row["rev"], node_row["content_rev"]) == ("", "")

        # Dados pré-existentes preservados
        assert (
            db.execute("SELECT COUNT(*) FROM transfer WHERE node_id=?", (NODE_1,)).fetchone()[0]
            == 1
        )
        assert (
            db.execute("SELECT COUNT(*) FROM volume WHERE node_id=?", (NODE_1,)).fetchone()[0] == 1
        )

        # Ponto A4: remover nó em node NÃO apaga transfer nem volume por ON DELETE CASCADE
        db.execute("DELETE FROM node WHERE id=?", (NODE_1,))
        assert (
            db.execute("SELECT COUNT(*) FROM transfer WHERE node_id=?", (NODE_1,)).fetchone()[0]
            == 1
        )
        assert (
            db.execute("SELECT COUNT(*) FROM volume WHERE node_id=?", (NODE_1,)).fetchone()[0] == 1
        )

        # Integridade referencial preservada na inserção/atualização
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO transfer(node_id, direction, state, path, volume_size) "
                "VALUES(?, 'down', 'queued', 'C:\\tmp\\x.bin', 100)",
                (NODE_2,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO volume(node_id, idx, size, sha256, ref) VALUES(?, 0, 10, ?, NULL)",
                (NODE_2, HEX_A),
            )


def test_device_id_dseq_sync_state_and_outbox_persistence(tmp_path):
    db_path = tmp_path / "sync_v2.db"
    with Catalog(db_path) as catalog:
        first_device_id = catalog.device_id
        assert len(first_device_id) == 32
        state = catalog.sync_state()
        assert state.device_id == first_device_id
        assert state.mode == "single"
        assert state.dseq == 0
        assert state.last_local_op_id == ""

        # Enfileira evento 1 com corpo congelado
        ev1 = SyncEvent(
            v=2,
            t="ev",
            ns="desktop-v1",
            op_id=OP_1,
            device=first_device_id,
            dseq=1,
            dprev="",
            base=1,
            at=1767225600000000000,
            ops=({"op": "hello", "label": "Notebook"},),
        )
        raw1, cap1 = encode_event(ev1)
        with catalog.transaction() as db:
            dseq, dprev = catalog.next_local_dseq(db)
            assert (dseq, dprev) == (1, "")
            entry1 = catalog.enqueue_outbox(
                db,
                op_id=OP_1,
                body=raw1.decode("utf-8"),
                caption=cap1,
                expected_dseq=dseq,
                created_at_ns=1767225600000000000,
            )
            assert entry1.dseq == 1
            assert entry1.state == "pending"

        # Rollback não avança dseq nem deixa lixo na outbox
        with pytest.raises(RuntimeError), catalog.transaction() as db:
            catalog.enqueue_outbox(
                db,
                op_id=OP_2,
                body='{"dummy":1}',
                caption=cap1,
                expected_dseq=2,
            )
            raise RuntimeError("abort")

        # Sequência divergente é rejeitada
        with pytest.raises(VaultError), catalog.transaction() as db:
            catalog.enqueue_outbox(
                db,
                op_id=OP_2,
                body='{"dummy":1}',
                caption=cap1,
                expected_dseq=99,
            )

    # Reabertura preserva device_id, dseq e outbox congelada
    with Catalog(db_path) as catalog:
        assert catalog.device_id == first_device_id
        state = catalog.sync_state()
        assert state.mode == "single"
        assert state.dseq == 1
        assert state.last_local_op_id == OP_1
        entries = catalog.outbox_entries(state="pending")
        assert len(entries) == 1
        assert entries[0].op_id == OP_1
        assert entries[0].body == raw1.decode("utf-8")
        assert entries[0].caption == cap1
        assert uuid.UUID(hex=catalog.device_id).hex == first_device_id
