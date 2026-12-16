from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from test_core_storage import MemoryTransport
from test_purge_execution import PurgeTransportFake
from vaultgram.core.contracts import Change, Config, VaultError
from vaultgram.core.service import VaultService

DAY = 86_400 * 10**9
TRASHED = int(datetime(2026, 11, 16, tzinfo=UTC).timestamp()) * 10**9
DEADLINE = TRASHED + 30 * DAY


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "catalog.db"
    now = [DEADLINE]
    remote = PurgeTransportFake()

    @contextmanager
    def open_store(transport=remote):
        with VaultService(
            path,
            transport,
            Config(transport.chat_id, "retencao", volume_size=7),
            clock_ns=lambda: now[0],
        ) as svc:
            yield svc

    return open_store, now, remote


def trash(svc, node, stamp=TRASHED):
    svc.change([Change(node, "trash")])
    with svc._catalog.transaction() as db:
        db.execute("UPDATE node SET trashed_at=? WHERE id=?", (stamp, node))


@pytest.mark.parametrize("offset", [-1, 0, DAY])
def test_utc_boundary_and_remaining(store, offset):
    connect, now, _ = store
    now[0] = DEADLINE + offset
    with connect() as svc:
        node = svc.mkdir("Pasta vazia")
        trash(svc, node)
        (entry,) = svc.trash_retention()
        assert (entry.node_id, entry.expires_at_ns, entry.remaining_ns, entry.eligible) == (
            node,
            DEADLINE,
            max(0, -offset),
            offset >= 0,
        )
        job = svc.prepare_retention()
        assert (job is not None) == (offset >= 0)


def test_restored_item_no_longer_expires(store):
    connect, now, _ = store
    with connect() as svc:
        node = svc.mkdir("Pasta")
        trash(svc, node)
        now[0] = DEADLINE - 1
        svc.change([Change(node, "restore")])
        now[0] = DEADLINE + DAY
        assert not svc.trash_retention()
        assert svc.prepare_retention() is None


def test_recursive_expiration_preserves_younger_descendant(store):
    connect, now, _ = store
    with connect() as svc:
        root = svc.mkdir("Pasta")
        recent = svc.mkdir("Recente", root)
        sibling = svc.mkdir("Antiga", root)
        trash(svc, recent, TRASHED + DAY)
        trash(svc, root)
        entries = {entry.node_id: entry for entry in svc.trash_retention()}
        assert entries[sibling].expires_at_ns == DEADLINE
        assert entries[recent].expires_at_ns == DEADLINE + DAY
        first = svc.prepare_retention()
        assert first.node_ids == (sibling,)
        assert svc.run_purge(first.id).state == "done"
        assert svc.get(root).id == root
        now[0] += DAY
        second = svc.prepare_retention()
        assert second.node_ids == tuple(sorted((root, recent)))


def test_restart_after_long_gap_and_no_duplicate_reservations(store):
    connect, now, _ = store
    now[0] = DEADLINE - DAY
    with connect() as svc:
        node = svc.mkdir("Antiga")
        trash(svc, node)
        assert svc.prepare_retention() is None
    now[0] += 90 * DAY
    with connect() as svc:
        job = svc.prepare_retention()
        assert job.automatic
        assert svc.prepare_retention().id == job.id
        assert len(svc.purge_operations()) == 1
        assert svc.run_purge(job.id).state == "done"
        assert svc.prepare_retention() is None


def test_blocked_child_does_not_delay_other_items(store, tmp_path):
    connect, _, _ = store
    with connect() as svc:
        root = svc.mkdir("Pasta")
        sibling = svc.mkdir("Vazia", root)
        other = svc.mkdir("Independente")
        source = tmp_path / "file"
        source.write_bytes(b"abc")
        tid = svc.enqueue_upload(source, root)
        svc.run_ready()
        node = svc.transfer(tid).node_id
        svc.enqueue_download(node, tmp_path / "dest")
        trash(svc, root)
        trash(svc, other)
        job = svc.prepare_retention()
        assert job.node_ids == tuple(sorted((sibling, other)))
        assert svc.run_purge(job.id).state == "done"
        assert svc.prepare_retention() is None
        assert svc.get(node).id == node


def test_disabled_transport_never_reserves_and_manual_jobs_stay_manual(store):
    connect, _, _ = store
    with connect(MemoryTransport()) as svc:
        node = svc.mkdir("Pasta")
        trash(svc, node)
        assert svc.trash_retention()[0].eligible
        assert svc.prepare_retention() is None
        assert not svc.purge_operations()
        svc.change([Change(node, "restore")])
        trash(svc, node)
    with connect() as svc:
        job = svc.start_purge(svc.plan_purge([node]), confirm=True)
        assert not job.automatic
        assert svc.prepare_retention() is None


def test_automatic_job_resumes_after_interrupted_removal(store, tmp_path):
    connect, _, remote = store

    def lose_reply():
        raise VaultError("network", "Resposta perdida.")

    with connect() as svc:
        source = tmp_path / "file"
        source.write_bytes(b"12345678")
        tid = svc.enqueue_upload(source)
        svc.run_ready()
        trash(svc, svc.transfer(tid).node_id)
        job = svc.prepare_retention()
        remote.after_delete = lose_reply
        interrupted = svc.run_purge(job.id)
        assert interrupted.state == "deleting"
        assert interrupted.uncertain_volumes == 1
    remote.after_delete = lambda: None
    with connect() as svc:
        resumed = svc.prepare_retention()
        assert resumed.id == job.id
        assert svc.run_purge(resumed.id).state == "done"
    assert len(remote.calls) == len(set(remote.calls)) == 2


def test_clock_regression_before_tombstone_preserves_item(store):
    connect, now, remote = store
    with connect() as svc:
        node = svc.mkdir("Pasta")
        trash(svc, node)
        job = svc.prepare_retention()
        now[0] = DEADLINE - 1
        rejected = svc.run_purge(job.id)
        assert (rejected.state, rejected.error_code) == ("rejected", "purge_stale")
        assert svc.get(node).trashed_at == TRASHED
        assert not remote.calls


def test_cancelled_unfinished_upload_is_not_orphan_cleanup(store, tmp_path):
    connect, _, remote = store
    with connect() as svc:
        source = tmp_path / "cancelled"
        source.write_bytes(b"da fila")
        tid = svc.enqueue_upload(source)
        svc.cancel(tid)
        node = svc.transfer(tid).node_id
        with svc._catalog.transaction() as db:
            db.execute("UPDATE node SET trashed_at=? WHERE id=?", (TRASHED, node))
        assert not svc.trash_retention()
        assert svc.prepare_retention() is None
        assert not svc.purge_operations()
        assert not remote.calls
