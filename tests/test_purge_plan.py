import json

import pytest

from test_core_storage import MemoryTransport, vault
from vaultgram.core.catalog import encode
from vaultgram.core.contracts import Change
from vaultgram.poc.events import build_caption


@pytest.fixture
def storage(tmp_path, monkeypatch):
    remote = MemoryTransport()
    with vault(tmp_path / "vault.db", remote) as svc:

        def upload(name, parent=None, data=b"12345678"):
            source = tmp_path / name
            source.write_bytes(data)
            tid = svc.enqueue_upload(source, parent)
            svc.run_ready()
            assert svc.transfer(tid).state == "done"
            return svc.transfer(tid).node_id

        def plan(ids=None):
            def forbidden(*args):
                pytest.fail("O planejamento usou o transporte")

            with monkeypatch.context() as patch:
                for method in ("documents", "find", "send", "download"):
                    patch.setattr(remote, method, forbidden)
                return svc.plan_purge(ids)

        yield svc, upload, plan


def trash(svc, *ids):
    svc.change([Change(node_id, "trash") for node_id in ids])


def set_manifest(svc, node_id, mutate):
    with svc._catalog.transaction() as db:
        raw = json.loads(
            db.execute("SELECT manifest FROM node WHERE id=?", (node_id,)).fetchone()[0]
        )
        mutate(raw)
        db.execute("UPDATE node SET manifest=? WHERE id=?", (encode(raw), node_id))


def test_recursive_multiple_and_all_are_deterministic_and_read_only(storage):
    svc, upload, plan = storage
    root = svc.mkdir("root")
    child = svc.mkdir("child", root)
    first = upload("first", child)
    second = upload("second", data=b"")
    trash(svc, root, second)
    with svc._catalog.transaction() as db:
        before = list(db.iterdump())

    result = plan([second, child, first, root, root])
    assert result == plan([root, second]) == plan()
    assert (result.file_count, result.folder_count, result.volume_count, result.logical_size) == (
        2,
        2,
        2,
        8,
    )
    assert result.node_ids == tuple(sorted((root, child, first, second)))
    assert result.chat_id == svc.config.chat_id
    assert len(result.candidates) == 2
    assert not result.blockers
    assert not plan([]).node_ids
    assert plan([child]).node_ids == tuple(sorted((child, first)))
    with svc._catalog.transaction() as db:
        assert list(db.iterdump()) == before


@pytest.mark.parametrize("outside_trashed", [False, True])
def test_shared_refs_are_retained_and_deduplicated(storage, outside_trashed):
    svc, upload, plan = storage
    first, second = upload("first"), upload("second")
    with svc._catalog.transaction() as db:
        raw = json.loads(db.execute("SELECT manifest FROM node WHERE id=?", (first,)).fetchone()[0])
        # A recuperação pode trazer um manifesto cujo volume veio de outro arquivo.
        db.execute("DELETE FROM volume WHERE node_id=?", (second,))
    set_manifest(svc, second, lambda value: value.update(volumes=raw["volumes"]))
    trash(svc, first)
    if outside_trashed:
        trash(svc, second)

    result = plan([first])
    assert len(result.shared_volumes) == 2
    assert not result.candidates
    assert not result.blockers
    if outside_trashed:
        both = plan()
        assert both.volume_count == len(both.candidates) == 2
        assert both.logical_size == 16
        assert {item.caption for item in both.candidates} == {
            build_caption(first, vol["i"], 2, vol["sha256"]) for vol in raw["volumes"]
        }


@pytest.mark.parametrize("state", ["queued", "running", "paused", "retry", "failed"])
def test_pending_or_retryable_download_protects_checkpoint(storage, tmp_path, state):
    svc, upload, plan = storage
    node = upload("first")
    tid = svc.enqueue_download(node, tmp_path / "download")
    trash(svc, node)
    with svc._catalog.transaction() as db:
        db.execute("UPDATE transfer SET state=?,checkpoint=1 WHERE id=?", (state, tid))
    result = plan()
    assert not result.candidates
    assert {(b.code, b.node_id) for b in result.blockers} == {("transfer_pending", node)}


@pytest.mark.parametrize("marker", ["flight:", "send:"])
def test_uncertain_publication_protects_selected_volumes(storage, marker):
    svc, upload, plan = storage
    node = upload("first")
    trash(svc, node)
    caption = svc._remote.caption("manifest", node, "a" * 64)
    with svc._catalog.transaction() as db:
        db.execute(
            "INSERT INTO meta VALUES(?,?)", (marker + caption, node if marker == "flight:" else "")
        )
    result = plan([node])
    assert not result.candidates
    assert ("publication_uncertain", node) in {(b.code, b.node_id) for b in result.blockers}


def test_active_and_missing_selection_block_plan(storage):
    svc, upload, plan = storage
    trashed, active = upload("trashed"), svc.mkdir("active")
    trash(svc, trashed)
    result = plan([trashed, active, "missing"])
    assert result.node_ids == (trashed,)
    assert not result.candidates
    assert {(b.code, b.node_id) for b in result.blockers} == {
        ("outside_trash", active),
        ("missing", "missing"),
    }


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("no_checkpoint", "ownership_unknown"),
        ("foreign", "invalid_manifest"),
        ("unknown_message", "ownership_unknown"),
        ("journal", "recovery_metadata"),
        ("metadata_marker", "recovery_metadata"),
        ("conflict", "reference_conflict"),
    ],
)
def test_unknown_foreign_conflicting_or_metadata_refs_block_plan(storage, change, code):
    svc, upload, plan = storage
    node = upload("first")
    trash(svc, node)
    with svc._catalog.transaction() as db:
        ref = json.loads(
            db.execute("SELECT ref FROM volume WHERE node_id=? AND idx=0", (node,)).fetchone()[0]
        )
        if change == "no_checkpoint":
            db.execute("DELETE FROM volume WHERE node_id=?", (node,))
        elif change == "journal":
            db.execute("UPDATE journal SET remote_message_id=? WHERE seq=1", (ref["message_id"],))
        elif change == "metadata_marker":
            caption = svc._remote.caption("snapshot", "0-", "f" * 64)
            db.execute("INSERT INTO meta VALUES(?,?)", ("send:" + caption, encode(ref)))
        elif change == "conflict":
            ref["unique_id"] = "divergent"
            db.execute("UPDATE volume SET ref=? WHERE node_id=? AND idx=0", (encode(ref), node))
    if change == "foreign":
        set_manifest(svc, node, lambda raw: raw["volumes"][0].update(chat=-1))
    elif change == "unknown_message":
        set_manifest(svc, node, lambda raw: raw["volumes"][0].update(msg=10_000))
    result = plan()
    assert not result.candidates
    assert code in {b.code for b in result.blockers}


def test_incomplete_upload_checkpoint_is_never_a_candidate(storage, tmp_path):
    svc, _upload, plan = storage
    root = svc.mkdir("root")
    src = tmp_path / "unfinished"
    src.write_bytes(b"12345678")

    def pause_after_send(doc):
        if '"i":0' in doc.caption:
            svc.pause(tid)

    svc._remote.transport.on_send = pause_after_send
    tid = svc.enqueue_upload(src, root)
    svc.run_ready()
    status = svc.transfer(tid)
    assert status.state == "paused"
    trash(svc, root)
    result = plan()
    assert result.volume_count == 1
    assert not result.candidates
    assert ("incomplete_node", status.node_id) in {(b.code, b.node_id) for b in result.blockers}


def test_outside_upload_checkpoint_protects_shared_volume(storage, tmp_path):
    svc, upload, plan = storage
    node = upload("first")
    source = tmp_path / "pending"
    source.write_bytes(b"12345678")
    tid = svc.enqueue_upload(source)
    pending = svc.transfer(tid).node_id
    with svc._catalog.transaction() as db:
        db.execute(
            "INSERT INTO volume SELECT ?,idx,size,sha256,ref FROM volume WHERE node_id=? AND idx=0",
            (pending, node),
        )
        db.execute("UPDATE transfer SET checkpoint=1 WHERE id=?", (tid,))
    trash(svc, node)
    result = plan()
    assert not result.blockers
    assert result.volume_count == 2
    assert len(result.shared_volumes) == len(result.candidates) == 1
    assert result.shared_volumes[0].message_id < result.candidates[0].ref.message_id


def test_unattributed_catalog_publication_blocks_candidates(storage):
    svc, upload, plan = storage
    node = upload("first")
    trash(svc, node)
    caption = svc._remote.caption("snapshot", "0-", "f" * 64)
    with svc._catalog.transaction() as db:
        db.execute("INSERT INTO meta VALUES(?,?)", ("flight:" + caption, "0-"))
    result = plan()
    assert not result.candidates
    assert [(b.code, b.node_id) for b in result.blockers] == [("publication_uncertain", None)]


def test_recovered_manifest_requires_local_confirmation(storage, tmp_path):
    svc, upload, _plan = storage
    node = upload("first")
    trash(svc, node)
    svc.snapshot()
    with vault(tmp_path / "recovered.db", svc._remote.transport) as recovered:
        recovered.recover()
        result = recovered.plan_purge()
        assert result.node_ids == (node,)
        assert result.volume_count == 2
        assert not result.candidates
        assert {b.code for b in result.blockers} == {"ownership_unknown"}
