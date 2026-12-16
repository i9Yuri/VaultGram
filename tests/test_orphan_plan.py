import json

import pytest

from test_core_storage import MemoryTransport, vault, write_source
from test_purge_execution import PurgeTransportFake
from vaultgram.core.catalog import encode
from vaultgram.core.contracts import Change, VaultError
from vaultgram.poc.events import build_caption


@pytest.fixture
def storage(tmp_path):
    remote = MemoryTransport()
    with vault(tmp_path / "catalog.db", remote) as svc:
        yield svc, remote


def stopped_upload(svc, remote, tmp_path, *, cancel=True):
    tid = svc.enqueue_upload(write_source(tmp_path))

    def pause(doc):
        if '"i":0' in doc.caption:
            svc.pause(tid)

    remote.on_send = pause
    svc.run_ready()
    remote.on_send = None
    assert svc.transfer(tid).state == "paused"
    if cancel:
        svc.cancel(tid)
    return svc.transfer(tid)


def test_confirmed_cancelled_volume_has_canonical_proof_and_read_only_plan(
    storage, tmp_path, monkeypatch
):
    svc, remote = storage
    item = stopped_upload(svc, remote, tmp_path)
    with svc._catalog.transaction() as db:
        before = list(db.iterdump())

    def forbidden(*args):
        pytest.fail("O planejador acionou o transporte")

    for name in ("documents", "find", "send", "download"):
        monkeypatch.setattr(remote, name, forbidden)
    plan = svc.plan_orphans()
    assert plan == svc.plan_orphans()
    assert (plan.chat_id, plan.namespace) == (svc.config.chat_id, svc.config.namespace)
    assert plan.discardable.logical_size == 7
    assert len(plan.discardable.volumes) == 1
    volume = plan.discardable.volumes[0]
    assert volume.node_ids == (item.node_id,)
    assert volume.proof.caption == build_caption(item.node_id, 0, 4, volume.proof.sha256)
    assert volume.proof.ref == volume.ref
    assert not plan.uncertain.volumes
    with svc._catalog.transaction() as db:
        assert list(db.iterdump()) == before


@pytest.mark.parametrize("state", ["queued", "running", "paused", "retry", "failed"])
def test_retryable_uploads_are_recoverable(storage, tmp_path, state):
    svc, remote = storage
    item = stopped_upload(svc, remote, tmp_path, cancel=False)
    with svc._catalog.transaction() as db:
        db.execute("UPDATE transfer SET state=? WHERE id=?", (state, item.id))
    plan = svc.plan_orphans()
    assert plan.recoverable.logical_size == 7
    assert not plan.discardable.volumes


def test_shared_reference_counts_once_and_trashed_manifest_is_in_use(storage, tmp_path):
    svc, remote = storage
    item = stopped_upload(svc, remote, tmp_path)
    source = tmp_path / "alias"
    source.write_bytes(b"0123456")
    tid = svc.enqueue_upload(source)
    svc.run_ready()
    alias = svc.transfer(tid).node_id
    svc.change([Change(alias, "trash")])
    with svc._catalog.transaction() as db:
        raw, ref = db.execute(
            "SELECT n.manifest,v.ref FROM node n JOIN volume v ON v.node_id=? WHERE n.id=?",
            (item.node_id, alias),
        ).fetchone()
        manifest = json.loads(raw)
        confirmed = json.loads(ref)
        manifest["volumes"][0].update(msg=confirmed["message_id"], uid=confirmed["unique_id"])
        db.execute("UPDATE node SET manifest=? WHERE id=?", (encode(manifest), alias))
        db.execute("DELETE FROM volume WHERE node_id=?", (alias,))
        svc._catalog.record(db, "batch", [alias])
    plan = svc.plan_orphans()
    assert plan.used.logical_size == 7
    assert plan.used.volumes[0].node_ids == tuple(sorted((alias, item.node_id)))
    assert not plan.discardable.volumes


@pytest.mark.parametrize("publication", ["flight", "send_pending", "send_confirmed"])
def test_publication_protects_even_cancelled_upload(storage, tmp_path, publication):
    svc, remote = storage
    item = stopped_upload(svc, remote, tmp_path)
    caption = svc._remote.caption("manifest", item.node_id, "f" * 64)
    metadata = encode({"chat_id": svc.config.chat_id, "message_id": 999, "unique_id": "meta"})
    marker, value = {
        "flight": ("flight:", item.node_id),
        "send_pending": ("send:", ""),
        "send_confirmed": ("send:", metadata),
    }[publication]
    with svc._catalog.transaction() as db:
        db.execute("INSERT INTO meta VALUES(?,?)", (marker + caption, value))
    plan = svc.plan_orphans()
    assert not plan.discardable.volumes
    bucket = plan.recoverable if publication == "send_confirmed" else plan.uncertain
    assert bucket.logical_size == 7


@pytest.mark.parametrize("unknown", ["foreign", "missing_id", "missing_transfer", "bad_checkpoint"])
def test_unknown_evidence_cannot_be_discarded(storage, tmp_path, unknown):
    svc, remote = storage
    item = stopped_upload(svc, remote, tmp_path)
    with svc._catalog.transaction() as db:
        if unknown == "foreign":
            db.execute(
                "UPDATE volume SET ref=? WHERE node_id=?",
                (encode({"chat_id": -42, "message_id": 123, "unique_id": "alien"}), item.node_id),
            )
        elif unknown == "missing_id":
            db.execute("UPDATE volume SET ref=NULL WHERE node_id=?", (item.node_id,))
        elif unknown == "missing_transfer":
            db.execute("DELETE FROM transfer WHERE id=?", (item.id,))
        else:
            db.execute("UPDATE transfer SET checkpoint=0 WHERE id=?", (item.id,))
    plan = svc.plan_orphans()
    assert not plan.discardable.volumes
    (volume,) = plan.uncertain.volumes
    assert volume.proof is None
    if unknown in {"foreign", "missing_id"}:
        assert volume.ref is None
        assert plan.uncertain.logical_size == 0


def test_history_only_is_recoverable(storage, tmp_path):
    svc, _ = storage
    tid = svc.enqueue_upload(write_source(tmp_path))
    svc.run_ready()
    item = svc.transfer(tid)
    svc.change([Change(item.node_id, "trash")])
    svc.purge(item.node_id, confirm=True)
    plan = svc.plan_orphans()
    assert plan.recoverable.logical_size == 24
    assert not plan.discardable.volumes


def test_pending_and_completed_purge_checkpoints_are_respected(tmp_path):
    remote = PurgeTransportFake()
    with vault(tmp_path / "catalog.db", remote) as svc:
        tid = svc.enqueue_upload(write_source(tmp_path))
        svc.run_ready()
        svc.change([Change(svc.transfer(tid).node_id, "trash")])
        job = svc.start_purge(svc.plan_purge(), confirm=True)

        def response_lost():
            raise VaultError("network", "Resposta perdida.")

        remote.after_delete = response_lost
        assert svc.run_purge(job.id).state == "deleting"
        pending = svc.plan_orphans()
        assert pending.recoverable.logical_size == 24
        assert not pending.discardable.volumes

        remote.after_delete = lambda: None
        assert svc.run_purge(job.id).state == "done"
        complete = svc.plan_orphans()
        assert not complete.recoverable.volumes
        assert not complete.discardable.volumes


def test_unknown_publication_hides_no_discardable_volume(storage, tmp_path):
    svc, remote = storage
    stopped_upload(svc, remote, tmp_path)
    with svc._catalog.transaction() as db:
        db.execute("INSERT INTO meta VALUES('flight:malformed','missing')")
    plan = svc.plan_orphans()
    assert not plan.discardable.volumes
    assert plan.uncertain.logical_size == 7
    assert "publication_uncertain" in {issue.code for issue in plan.issues}


def test_conflicting_uid_keeps_known_message_and_counts_size_once(storage, tmp_path):
    svc, remote = storage
    item = stopped_upload(svc, remote, tmp_path)
    source = tmp_path / "alias"
    source.write_bytes(b"0123456")
    tid = svc.enqueue_upload(source)
    svc.run_ready()
    alias = svc.transfer(tid).node_id
    with svc._catalog.transaction() as db:
        target = json.loads(
            db.execute("SELECT ref FROM volume WHERE node_id=?", (item.node_id,)).fetchone()[0]
        )
        raw = json.loads(db.execute("SELECT manifest FROM node WHERE id=?", (alias,)).fetchone()[0])
        raw["volumes"][0].update(msg=target["message_id"], uid="contradiction")
        db.execute("UPDATE node SET manifest=? WHERE id=?", (encode(raw), alias))
    plan = svc.plan_orphans()
    (conflict,) = plan.uncertain.volumes
    assert conflict.ref is None
    assert conflict.message_id == target["message_id"]
    assert plan.uncertain.logical_size == 7
    assert not plan.discardable.volumes


def test_storage_identity_must_match_namespace_and_channel(storage):
    from dataclasses import replace

    from vaultgram.core.orphans import plan_orphans

    svc, _ = storage
    with svc._catalog.transaction() as db:
        for config in (replace(svc.config, namespace="foreign"), replace(svc.config, chat_id=-42)):
            with pytest.raises(VaultError) as error:
                plan_orphans(db, config)
            assert error.value.code == "config"
