"""Testes de paridade dos vetores dourados Desktop ↔ Android (Etapa 32.1)."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from vaultgram.core.catalog import encode
from vaultgram.core.contracts import MAX_VOLUME, VaultError
from vaultgram.core.remote import copy_caption, validate_manifest, volume_caption
from vaultgram.core.sync_engine import RawConfirmedEvent, fold_events
from vaultgram.core.sync_v2 import (
    collision_candidate_name,
    conflict_copy_name,
    decode_canonical_json,
    decode_checkpoint,
    decode_event,
    decode_fence,
    derive,
    encode_canonical,
    name_key,
    sha256_hex,
    split_name,
    verify_caption,
)
from vaultgram.poc.events import build_caption
from vaultgram.poc.volumes import Volume, reassemble, split_file

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "interop_core_golden_vectors.json"


def _load_vectors() -> dict:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["unicode_version"] == "16.0.0"
    return data


def _caption_v1(kind: str, ns: str, key: str, digest: str) -> str:
    return "VG1 " + encode({"v": 1, "t": kind, "ns": ns, "u": key, "h": digest})


def test_interop_name_keys_and_unicode_rules():
    nk = _load_vectors()["name_keys"]
    for item in nk["valid"]:
        got = name_key(item["input"])
        assert got == item["expected"], f"name_key mismatch for {item['input']!r}"
        assert len(item["input"]) == item["expected_codepoints"]

    for bad in nk["invalid"]:
        with pytest.raises(VaultError) as exc:
            name_key(bad)
        assert exc.value.code == "invalid_name"

    for cp in nk["invalid_surrogate_codepoints"]:
        with pytest.raises(VaultError) as exc:
            name_key("a" + chr(cp) + "b")
        assert exc.value.code == "invalid_name"


def test_interop_split_collision_and_conflict_names():
    vectors = _load_vectors()
    for item in vectors["split_name"]:
        assert list(split_name(item["input"])) == item["expected"]

    for item in vectors["collision_names"]:
        got = collision_candidate_name(item["name"], item["k"])
        assert got == item["expected"]
        assert len(got) <= 255

    for item in vectors["conflict_copy_names"]:
        got = conflict_copy_name(item["name"], item["device"])
        assert got == item["expected"]
        assert len(got) <= 255


def test_interop_canonical_json_and_derived_ids():
    vectors = _load_vectors()
    cj = vectors["canonical_json"]
    for item in cj["valid"]:
        encoded = encode_canonical(item["input"])
        assert encoded == item["encoded"]
        assert sha256_hex(encoded.encode("utf-8")) == item["sha256"]
        assert decode_canonical_json(encoded.encode("utf-8")) == item["input"]

    for bad_raw in cj["invalid_raw"]:
        with pytest.raises(VaultError) as exc:
            decode_canonical_json(bad_raw)
        assert exc.value.code == "integrity"

    for item in vectors["derived_ids"]:
        assert derive(item["tag"], item["op_id"], item["k"]) == item["expected"]


def test_interop_vg1_captions():
    caps = _load_vectors()["captions"]

    vol = caps["volume"]
    assert (
        build_caption(vol["upload_uuid"], vol["index"], vol["total"], vol["sha256"])
        == vol["caption"]
    )
    # Verifica ordem de inserção não ordenada para legendas de volume
    assert list(json.loads(vol["caption"][4:]).keys()) == ["v", "u", "i", "n", "h"]

    cp = caps["copy"]
    derived_key = hashlib.sha256(encode(cp["source_ref"]).encode("utf-8")).hexdigest()
    assert derived_key == cp["import_key"]
    assert copy_caption(cp["namespace"], cp["node_id"], cp["index"], derived_key) == cp["caption"]

    man = caps["manifest"]
    man_sha = sha256_hex(man["body"].encode("utf-8"))
    assert man_sha == man["sha256"]
    assert _caption_v1("manifest", man["namespace"], man["node_id"], man_sha) == man["caption"]

    for field, kind in (
        ("ops_v1", "ops"),
        ("snapshot_v1", "snapshot"),
        ("storage_marker", "storage"),
    ):
        entry = caps[field]
        digest = sha256_hex(entry["body"].encode("utf-8"))
        assert digest == entry["sha256"]
        assert _caption_v1(kind, entry["namespace"], entry["key"], digest) == entry["caption"]

    ev = caps["event_v2"]
    decoded_ev = decode_event(
        ev["body"].encode("utf-8"), caption=ev["caption"], expected_ns=ev["namespace"]
    )
    assert decoded_ev.v == 2
    assert verify_caption(
        ev["caption"], ev["body"].encode("utf-8"), expected_kind="ev", expected_ns=ev["namespace"]
    )

    ckpt = caps["checkpoint_v2"]
    decoded_ckpt = decode_checkpoint(
        ckpt["body"].encode("utf-8"), caption=ckpt["caption"], expected_ns=ckpt["namespace"]
    )
    assert decoded_ckpt.v == 2

    fence = caps["fence_v2"]
    decoded_fence = decode_fence(
        fence["body"].encode("utf-8"), caption=fence["caption"], expected_ns=fence["namespace"]
    )
    assert decoded_fence.v == 2


def test_interop_manifest_v1_and_volume_partitioning(tmp_path: Path):
    vectors = _load_vectors()
    mv1 = vectors["manifest_v1"]

    for item in mv1["valid"]:
        doc = item["manifest"]
        validate_manifest(doc, item["chat_id"])
        canon = encode(doc)
        assert canon == item["canonical_json"]
        digest = sha256_hex(canon.encode("utf-8"))
        assert digest == item["sha256"]
        ns = doc.get("import_ns", "desktop-v1")
        assert _caption_v1("manifest", ns, doc["id"], digest) == item["manifest_caption"]
        assert [volume_caption(doc, i) for i in range(len(doc["volumes"]))] == item[
            "volume_captions"
        ]

    for bad in mv1["invalid"]:
        with pytest.raises(VaultError) as exc:
            validate_manifest(bad["manifest"], bad["chat_id"])
        assert exc.value.code == "integrity", f"Expected integrity error for {bad['reason']}"

    vp = vectors["volume_partitioning"]
    for b in vp["boundaries"]:
        sz, lim = b["size"], b["volume_size"]
        assert 0 < lim <= MAX_VOLUME
        cnt = (sz + lim - 1) // lim if sz > 0 else 0
        sizes = [min(lim, sz - i * lim) for i in range(cnt)]
        assert cnt == b["count"]
        assert sizes == b["sizes"]

    for case in vp["split_and_hash"]:
        payload = base64.b64decode(case["data_base64"])
        assert len(payload) == case["size"]
        src = tmp_path / f"{case['label']}.bin"
        vol_dir = tmp_path / f"{case['label']}_vols"
        dest = tmp_path / f"{case['label']}_out.bin"
        src.write_bytes(payload)
        total_sha, vols = split_file(src, case["volume_size"], vol_dir)
        assert total_sha == case["sha256"]
        assert [{"i": v.index, "size": v.size, "sha256": v.sha256} for v in vols] == case["volumes"]
        parts = [(Volume(v.index, v.size, v.sha256), vol_dir / f"{v.index:03d}.vol") for v in vols]
        assert reassemble(parts, dest, total_sha) == total_sha
        assert dest.read_bytes() == payload


def test_interop_sync_v2_fold_scenarios():
    scenarios = _load_vectors()["sync_v2_fold_scenarios"]
    assert len(scenarios) == 4

    for sc in scenarios:
        events = [
            RawConfirmedEvent(
                message_id=ev["message_id"],
                caption=ev["caption"],
                body=ev["body"].encode("utf-8"),
            )
            for ev in sc["events"]
        ]
        for ordered_events in (events, list(reversed(events))):
            state = fold_events(
                ordered_events,
                namespace=sc["namespace"],
                chat_id=sc["chat_id"],
                fence_message_id=sc["fence_message_id"],
            )
            assert state.state_hash() == sc["expected_state_hash"], sc["name"]
            assert state.mode == sc["expected_mode"], sc["name"]
            assert state.writer == sc["expected_writer"], sc["name"]
            node_summary = {
                nid: {
                    "parent_id": node["parent_id"],
                    "name": node["name"],
                    "trashed_at": node["trashed_at"],
                    "rev": node["rev"],
                    "content_rev": node["content_rev"],
                }
                for nid, node in sorted(state.nodes.items())
            }
            assert node_summary == sc["expected_nodes"], sc["name"]
            assert sorted(state.tombstones.keys()) == sc["expected_tombstones"], sc["name"]
            assert [c["code"] for c in state.conflicts] == sc["expected_conflict_codes"], sc["name"]
            assert [q.reason for q in state.quarantine] == sc["expected_quarantine_reasons"], sc[
                "name"
            ]
