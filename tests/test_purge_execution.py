import json
from contextlib import contextmanager
from dataclasses import replace
from threading import Event, Thread

import pytest

from test_core_storage import MemoryTransport, vault, write_source
from vaultgram.core.catalog import encode
from vaultgram.core.contracts import Change, MessageRef, VaultError


class Interrupted(BaseException):
    pass


class PurgeTransportFake(MemoryTransport):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.before_delete = lambda: None
        self.after_delete = lambda: None
        self.after_lookup = lambda: None

    def get_document(self, chat_id, message_id):
        assert chat_id == self.chat_id
        self.after_lookup()
        with self.lock:
            item = self.data.get(message_id)
            return item[0] if item else None

    def delete_document(self, expected):
        assert expected.ref.chat_id == self.chat_id
        self.before_delete()
        with self.lock:
            mid = expected.ref.message_id
            assert self.data[mid][0] == expected
            self.calls.append(mid)
            del self.data[mid]
        self.after_delete()


def fail():
    raise VaultError("network", "Resposta perdida.")


@pytest.fixture
def storage(tmp_path):
    remote = PurgeTransportFake()
    path = tmp_path / "original.db"
    with vault(path, remote, concurrency=2) as svc:

        def upload(name, parent=None):
            src = tmp_path / name
            src.write_bytes(b"12345678")
            tid = svc.enqueue_upload(src, parent)
            svc.run_ready()
            assert svc.transfer(tid).state == "done"
            return svc.transfer(tid).node_id

        yield svc, remote, upload


def reserve(svc, node):
    svc.change([Change(node, "trash")])
    return svc.start_purge(svc.plan_purge([node]), confirm=True)


def assert_code(code, function, *args, **kwargs):
    with pytest.raises(VaultError) as exc:
        function(*args, **kwargs)
    assert exc.value.code == code


def test_execute_and_recover_from_older_snapshot(storage, tmp_path):
    svc, remote, upload = storage
    root = svc.mkdir("root")
    upload("first", root)
    svc.snapshot()
    unrelated = upload("unrelated")
    batch = reserve(svc, root)
    assert (batch.state, batch.total_volumes, batch.confirmed_volumes) == ("reserved", 2, 0)
    assert remote.calls == []
    metadata = {doc.ref.message_id for doc, _ in remote.data.values()} - {
        doc.ref.message_id for doc in remote.volumes()
    }

    def assert_tombstone_confirmed():
        ops = [json.loads(data) for doc, data in remote.data.values() if '"t":"ops"' in doc.caption]
        tombstone = next(op for op in ops if op["op"] == "purge")
        assert root in tombstone["deleted"]
        assert svc.purge_status(batch.id).uncertain_volumes == 1

    remote.before_delete = assert_tombstone_confirmed
    done = svc.run_purge(batch.id)
    assert (done.state, done.confirmed_volumes, done.error_code) == ("done", 2, None)
    assert svc.run_purge(batch.id) == done
    assert len(remote.calls) == len(set(remote.calls)) == 2
    assert metadata <= remote.data.keys()
    with vault(tmp_path / "restored.db", remote) as restored:
        restored.recover()
        assert [item.id for item in restored.list()] == [unrelated]
        assert not restored.trash()
        assert_code("not_found", restored.get, root)


def test_stale_preview_and_missing_confirmation(storage):
    svc, remote, upload = storage
    node = upload("first")
    svc.change([Change(node, "trash")])
    plan = svc.plan_purge([node])
    assert_code("confirmation_required", svc.start_purge, plan)
    svc.change([Change(node, "restore")])
    assert_code("purge_stale", svc.start_purge, plan, confirm=True)
    assert svc.purge_operations() == ()
    assert not remote.calls


def test_shared_volumes_survive(storage):
    svc, remote, upload = storage
    owner, other = upload("owner"), upload("other")
    exclusive = upload("exclusive")
    with svc._catalog.transaction() as db:
        values = [
            json.loads(db.execute("SELECT manifest FROM node WHERE id=?", (node,)).fetchone()[0])
            for node in (owner, other)
        ]
        values[1]["volumes"] = values[0]["volumes"]
        db.execute("UPDATE node SET manifest=? WHERE id=?", (encode(values[1]), other))
        db.execute("DELETE FROM volume WHERE node_id=?", (other,))
    shared_ids = {volume["msg"] for volume in values[0]["volumes"]}
    svc.change([Change(owner, "trash"), Change(exclusive, "trash")])
    batch = svc.start_purge(svc.plan_purge([owner, exclusive]), confirm=True)
    assert batch.total_volumes == 2
    remote.after_delete = fail
    assert svc.run_purge(batch.id).uncertain_volumes == 1
    assert shared_ids <= remote.data.keys()
    svc.change([Change(other, "rename", "preservado")])
    svc.sync()
    remote.after_delete = lambda: None
    assert svc.run_purge(batch.id).state == "done"
    assert shared_ids <= remote.data.keys()
    assert not shared_ids.intersection(remote.calls)
    assert svc.get(other).name == "preservado"


def test_reservation_excludes_running_workers_and_pending_transfers(storage, tmp_path):
    svc, remote, upload = storage
    node = upload("first")
    svc.change([Change(node, "trash")])
    plan = svc.plan_purge([node])
    source = tmp_path / "waiting"
    source.write_bytes(b"x")
    svc.enqueue_upload(source)
    running, release = Event(), Event()
    outcome = []

    def hold(doc):
        running.set()
        assert release.wait(3)

    def work():
        outcome.extend(svc.run_ready())

    remote.on_send = hold
    worker = Thread(target=work)
    worker.start()
    try:
        assert running.wait(3)
        assert_code("busy", svc.start_purge, plan, confirm=True)
    finally:
        release.set()
        worker.join(3)
    assert outcome and outcome[0].state == "done"
    batch = svc.start_purge(plan, confirm=True)
    assert_code("purge_pending", svc.change, [Change(node, "restore")])
    assert_code("purge_pending", svc.enqueue_upload, source)
    assert_code("purge_pending", svc.enqueue_download, node, tmp_path / "out")
    assert_code("purge_pending", svc.run_ready)
    assert_code("purge_pending", svc.snapshot)
    assert svc.run_purge(batch.id).state == "done"


def test_transfer_added_after_preview_blocks_reservation(storage, tmp_path):
    svc, _, upload = storage
    node = upload("first")
    svc.change([Change(node, "trash")])
    plan = svc.plan_purge([node])
    svc.change([Change(node, "restore")])
    svc.enqueue_download(node, tmp_path / "out")
    svc.change([Change(node, "trash")])
    assert_code("purge_stale", svc.start_purge, plan, confirm=True)


def test_failure_before_tombstone_confirmation_preserves_volumes(storage, monkeypatch):
    svc, remote, upload = storage
    node = upload("first")
    svc.change([Change(node, "trash")])
    svc.sync()
    batch = svc.start_purge(svc.plan_purge([node]), confirm=True)
    with monkeypatch.context() as patch:
        patch.setattr(remote, "send", lambda *args: fail())
        waiting = svc.run_purge(batch.id)
        assert (waiting.state, waiting.error_code) == ("tombstone", "network")
        assert not remote.calls
        assert_code("purge_pending", svc.mkdir, "blocked")
        assert_code("purge_pending", svc.run_ready)
        assert_code("purge_pending", svc.sync)
    assert svc.run_purge(batch.id).state == "done"


def test_accepted_tombstone_with_lost_response_is_reconciled(storage):
    svc, remote, upload = storage
    node = upload("first")
    other = upload("second")
    svc.change([Change(node, "trash")])
    svc.sync()
    batch = svc.start_purge(svc.plan_purge([node]), confirm=True)
    remote.accept_then_fail = True
    assert svc.run_purge(batch.id).state == "tombstone"
    assert not remote.calls
    assert svc.run_purge(batch.id).state == "done"
    assert sum(b'"op":"purge"' in data for _, data in remote.data.values()) == 1
    svc.change([Change(other, "trash")])
    assert not svc.plan_purge([other]).blockers


def test_restart_after_partial_deletion_recovers_uncertain_checkpoint(tmp_path):
    remote = PurgeTransportFake()
    path = tmp_path / "original.db"
    source = write_source(tmp_path)
    independent = tmp_path / "other"
    independent.write_bytes(b"independent")

    def interrupt():
        if len(remote.calls) == 2:
            raise Interrupted

    with vault(path, remote) as svc:
        tid = svc.enqueue_upload(source)
        svc.run_ready()
        deleted = svc.transfer(tid).node_id
        svc.snapshot()
        batch = reserve(svc, deleted)
        remote.after_delete = interrupt
        with pytest.raises(Interrupted):
            svc.run_purge(batch.id)
        status = svc.purge_status(batch.id)
        assert (status.state, status.confirmed_volumes, status.uncertain_volumes) == (
            "deleting",
            1,
            1,
        )
    with vault(path, remote) as reopened:
        assert reopened.purge_operations() == (status,)
        folder = reopened.mkdir("independente")
        other_upload = reopened.enqueue_upload(independent, folder)
        reopened.run_ready()
        other_id = reopened.transfer(other_upload).node_id
        download = reopened.enqueue_download(other_id, tmp_path / "out")
        reopened.run_ready()
        assert reopened.transfer(download).state == "done"
        assert (tmp_path / "out").read_bytes() == independent.read_bytes()
        reopened.snapshot()
        assert_code("not_found", reopened.get, deleted)
        assert_code("not_found", reopened.enqueue_download, deleted, tmp_path / "missing")
        reopened.change([Change(folder, "trash")])
        assert_code("purge_pending", reopened.purge, folder, confirm=True)
        assert_code("purge_pending", reopened.start_purge, reopened.plan_purge(), confirm=True)
        assert_code("purge_pending", reopened.recover)
        reopened.change([Change(folder, "restore")])
        reopened.sync()
        with vault(tmp_path / "restored.db", remote) as restored:
            assert restored.recover() > 0
            assert_code("not_found", restored.get, deleted)
            assert restored.list(folder)[0].id == other_id
        done = reopened.run_purge(batch.id)
        assert done.state == "done"
        assert reopened.run_purge(batch.id) == done
    assert len(remote.calls) == 4
    assert len(set(remote.calls)) == 4


def test_uncertain_rpc_does_not_accept_a_network_failure_as_absence(storage):
    svc, remote, upload = storage
    batch = reserve(svc, upload("first"))
    remote.after_delete = fail
    result = svc.run_purge(batch.id)
    assert (result.state, result.confirmed_volumes, result.uncertain_volumes) == ("deleting", 0, 1)
    first = remote.calls[0]
    remote.after_lookup = fail
    assert svc.run_purge(batch.id).error_code == "network"
    assert remote.calls == [first]
    remote.after_lookup = lambda: None
    remote.after_delete = lambda: None
    assert svc.run_purge(batch.id).state == "done"
    assert remote.calls.count(first) == 1


def test_pending_purge_blocks_new_remote_revisions_on_resume(tmp_path):
    remote = PurgeTransportFake()
    path = tmp_path / "original.db"
    source = write_source(tmp_path)
    with vault(path, remote) as svc:
        tid = svc.enqueue_upload(source)
        svc.run_ready()
        batch = reserve(svc, svc.transfer(tid).node_id)
        remote.before_delete = fail
        assert svc.run_purge(batch.id).state == "deleting"

    with vault(tmp_path / "another-device.db", remote) as other:
        other.recover()
        foreign = other.mkdir("Another device")
        other.sync()
    remote.before_delete = lambda: None
    with vault(path, remote) as reopened:
        assert_code("catalog_conflict", reopened.sync)
        assert_code("not_found", reopened.get, foreign)
        assert reopened.run_purge(batch.id).error_code == "catalog_conflict"
        assert remote.calls == []


@pytest.mark.parametrize("bad_ref", ["foreign", "unknown", "remote_mismatch"])
def test_blocks_unproven_or_foreign_references(storage, bad_ref):
    svc, remote, upload = storage
    node = upload("first")
    svc.change([Change(node, "trash")])
    plan = svc.plan_purge([node])
    first, *rest = plan.candidates
    if bad_ref == "remote_mismatch":
        mid = first.ref.message_id
        doc, content = remote.data[mid]
        remote.data[mid] = (replace(doc, ref=MessageRef(remote.chat_id, mid, "other")), content)
        batch = svc.start_purge(plan, confirm=True)
        assert svc.run_purge(batch.id).error_code == "remote_identity"
        assert svc.get(node).trashed_at is not None
    else:
        ref = (
            replace(first.ref, chat_id=-42)
            if bad_ref == "foreign"
            else replace(first.ref, message_id=999)
        )
        forged = replace(plan, candidates=(replace(first, ref=ref), *rest))
        assert_code("purge_stale", svc.start_purge, forged, confirm=True)
    assert not remote.calls


def test_remote_change_after_reservation_forces_new_preview(storage, tmp_path):
    svc, remote, upload = storage
    node = upload("first")
    svc.change([Change(node, "trash")])
    svc.sync()
    with vault(tmp_path / "other.db", remote) as other:
        other.recover()
        batch = svc.start_purge(svc.plan_purge([node]), confirm=True)
        other.change([Change(node, "restore")])
        other.sync()
    rejected = svc.run_purge(batch.id)
    assert (rejected.state, rejected.error_code) == ("rejected", "purge_stale")
    assert not remote.calls
    assert svc.get(node).trashed_at is None
    svc.mkdir("liberado")


def test_retry_revalidates_volume_after_delete_fails_before_applying_it(storage):
    svc, remote, upload = storage
    node = upload("first")
    svc.change([Change(node, "trash")])
    plan = svc.plan_purge([node])
    batch = svc.start_purge(plan, confirm=True)
    remote.before_delete = fail
    uncertain = svc.run_purge(batch.id)
    assert (uncertain.state, uncertain.confirmed_volumes, uncertain.uncertain_volumes) == (
        "deleting",
        0,
        1,
    )
    assert not remote.calls
    remote.before_delete = lambda: None
    mid = plan.candidates[0].ref.message_id
    original, data = remote.data[mid]
    remote.data[mid] = (replace(original, ref=replace(original.ref, unique_id="different")), data)
    assert svc.run_purge(batch.id).error_code == "remote_identity"
    assert not remote.calls
    remote.data[mid] = (original, data)
    assert svc.run_purge(batch.id).state == "done"
    assert len(remote.calls) == len(set(remote.calls)) == 2


def test_retaking_tombstone_proof_after_interruption(storage):
    svc, remote, upload = storage
    batch = reserve(svc, upload("first"))
    remote.before_delete = fail
    assert svc.run_purge(batch.id).state == "deleting"
    tombstone = next(mid for mid, (_, data) in remote.data.items() if b'"op":"purge"' in data)
    saved = remote.data.pop(tombstone)
    remote.before_delete = lambda: None
    status = svc.run_purge(batch.id)
    assert (status.state, status.error_code) == ("deleting", "tombstone_unconfirmed")
    assert not remote.calls
    remote.data[tombstone] = saved
    assert svc.run_purge(batch.id).state == "done"


def test_transport_without_purge_capability_is_never_used_for_deletion(tmp_path):
    with vault(tmp_path / "normal.db", MemoryTransport()) as svc:
        node = svc.mkdir("root")
        svc.change([Change(node, "trash")])
        assert_code("purge_unsupported", svc.start_purge, svc.plan_purge(), confirm=True)
        assert not svc.purge_operations()


def test_cancelled_upload_is_trashed_before_releasing_mutation(storage, tmp_path, monkeypatch):
    svc, _, _ = storage
    source = tmp_path / "pending"
    source.write_bytes(b"x")
    tid = svc.enqueue_upload(source)
    node = svc.transfer(tid).node_id
    original = svc._catalog.mutation

    @contextmanager
    def inspect_commit():
        with original() as db:
            yield db
        assert svc.get(node).trashed_at is not None

    monkeypatch.setattr(svc._catalog, "mutation", inspect_commit)
    svc.cancel(tid)


def test_revalidate_whole_trash_detects_new_items(storage):
    svc, _, upload = storage
    node = upload("first")
    svc.change([Change(node, "trash")])
    plan = svc.plan_purge()
    another = svc.mkdir("second")
    svc.change([Change(another, "trash")])
    assert_code("purge_stale", svc.start_purge, plan, confirm=True)


def test_revalidate_parent_scope_detects_descendant_moved_to_other_trash(storage):
    svc, _, upload = storage
    root, other = svc.mkdir("root"), svc.mkdir("other")
    node = upload("first", root)
    svc.change([Change(root, "trash")])
    plan = svc.plan_purge([root])
    svc.change(
        [
            Change(root, "restore"),
            Change(node, "move", other),
            Change(root, "trash"),
            Change(other, "trash"),
        ]
    )
    assert_code("purge_stale", svc.start_purge, plan, confirm=True)


@pytest.mark.parametrize("failure", ["acknowledged", "lost_reply", "cache_miss", "legacy_done"])
def test_adapter_tombstone_and_receipt_survive_restart(tmp_path, failure):
    from contextlib import contextmanager

    from vaultgram.core.contracts import Config
    from vaultgram.core.service import VaultService

    class GuardedTransport(PurgeTransportFake):
        environment = "test"
        purge_enabled = False
        proof = None
        fail_reconcile = True
        session_ack = False

        @contextmanager
        def _authorize_purge_volume(self, expected, on_acknowledged):
            self.proof = (expected, on_acknowledged)
            try:
                yield
            finally:
                self.proof = None

        def delete_document(self, expected):
            assert self.proof is not None and self.proof[0] == expected
            super().delete_document(expected)
            if failure == "lost_reply":
                fail()
            self.session_ack = True
            self.proof[1]()

        def reconcile_document(self, chat_id, message_id, *, acknowledged=False):
            if self.fail_reconcile and self.calls:
                fail()
            doc = self.get_document(chat_id, message_id)
            if failure in {"cache_miss", "legacy_done"} and self.fail_reconcile:
                doc = None
            if doc is None and not (acknowledged or self.session_ack):
                raise VaultError("delete_unconfirmed", "Ausência sem prova.")
            return doc

    transport = GuardedTransport()
    path = tmp_path / "guarded.db"
    config = Config(transport.chat_id, "teste", "test", volume_size=7)
    source = tmp_path / "one"
    source.write_bytes(b"123")
    with VaultService(path, transport, config) as svc:
        tid = svc.enqueue_upload(source)
        svc.run_ready()
        node = svc.transfer(tid).node_id
        svc.change([Change(node, "trash")])
        plan = svc.plan_purge()
        assert_code("purge_unsupported", svc.start_purge, plan, confirm=True)
        transport.purge_enabled = True
        batch = svc.start_purge(plan, confirm=True)
        failed = svc.run_purge(batch.id)
        assert failed.state == "deleting"
        if failure in {"cache_miss", "legacy_done"}:
            assert (failed.error_code, failed.confirmed_volumes, transport.calls) == (
                "delete_unconfirmed",
                0,
                [],
            )
            if failure == "legacy_done":
                with svc._catalog.transaction() as db:
                    db.execute("UPDATE purge_volume SET state='done' WHERE job_id=?", (batch.id,))
        else:
            assert (failed.error_code, failed.uncertain_volumes) == ("network", 1)
    transport.fail_reconcile = False
    transport.session_ack = False
    with VaultService(path, transport, config) as reopened:
        if failure == "lost_reply":
            assert reopened.run_purge(batch.id).error_code == "delete_unconfirmed"
            assert reopened.mkdir("Disponível")
        elif failure == "legacy_done":
            status = reopened.purge_status(batch.id)
            assert (status.confirmed_volumes, status.uncertain_volumes) == (0, 1)
            transport.fail_reconcile = True
            assert reopened.run_purge(batch.id).error_code == "delete_unconfirmed"
            transport.fail_reconcile = False
            assert reopened.run_purge(batch.id).state == "done"
        else:
            assert reopened.run_purge(batch.id).state == "done"
    assert len(transport.calls) == 1
