from dataclasses import replace
from threading import Event, Thread

import pytest

from test_core_storage import vault
from test_orphan_plan import stopped_upload
from test_purge_execution import Interrupted, PurgeTransportFake, assert_code
from vaultgram.core.contracts import Config, VaultError
from vaultgram.core.service import VaultService


def test_removes_only_discardable_volumes(tmp_path):
    remote = PurgeTransportFake()
    with vault(tmp_path / "db", remote) as svc:
        cancelled = stopped_upload(svc, remote, tmp_path)
        paused = stopped_upload(svc, remote, tmp_path, cancel=False)
        plan = svc.plan_orphans()
        [discardable] = plan.discardable.volumes
        [recoverable] = plan.recoverable.volumes
        assert_code("confirmation_required", svc.start_orphan_cleanup, plan)
        batch = svc.start_orphan_cleanup(plan, confirm=True)
        assert batch.orphans and batch.confirmed_volumes == 0
        done = svc.run_purge(batch.id)
        assert (done.state, done.confirmed_volumes) == ("done", 1)
        assert svc.run_purge(batch.id) == done
        assert remote.calls == [discardable.message_id]
        assert recoverable.message_id in remote.data
        assert not svc.plan_orphans().discardable.volumes
        assert not svc.plan_orphans().uncertain.volumes
        assert svc.transfer(cancelled.id).state == "cancelled"
        assert svc.transfer(paused.id).state == "paused"
        with svc._catalog.transaction() as db:
            assert not db.execute("SELECT 1 FROM journal WHERE op='purge'").fetchone()


def test_refuses_stale_preview_and_rechecks_after_remote_lookup(tmp_path):
    remote = PurgeTransportFake()
    with vault(tmp_path / "db", remote) as svc:
        item = stopped_upload(svc, remote, tmp_path)
        plan = svc.plan_orphans()
        key = "send:" + svc._remote.caption("manifest", item.node_id, "f" * 64)

        def protect():
            with svc._catalog.transaction() as db:
                db.execute("INSERT OR IGNORE INTO meta VALUES(?, '')", (key,))

        protect()
        assert_code("purge_stale", svc.start_orphan_cleanup, plan, confirm=True)
        with svc._catalog.transaction() as db:
            db.execute("DELETE FROM meta WHERE key=?", (key,))
        batch = svc.start_orphan_cleanup(plan, confirm=True)
        remote.after_lookup = protect
        status = svc.run_purge(batch.id)
        assert (status.state, status.error_code) == ("rejected", "purge_stale")
        assert not remote.calls


def test_each_volume_is_revalidated_after_previous_removal(tmp_path):
    remote = PurgeTransportFake()
    src = tmp_path / "two"
    src.write_bytes(b"0123456789abcdef")
    with vault(tmp_path / "db", remote) as svc:
        tid = svc.enqueue_upload(src)

        def pause(_):
            if len(remote.volumes()) == 2:
                svc.pause(tid)

        remote.on_send = pause
        svc.run_ready()
        remote.on_send = None
        svc.cancel(tid)
        plan = svc.plan_orphans()
        first, second = plan.discardable.volumes
        batch = svc.start_orphan_cleanup(plan, confirm=True)
        key = "flight:" + svc._remote.caption("manifest", svc.transfer(tid).node_id, "f" * 64)

        def protect():
            with svc._catalog.transaction() as db:
                db.execute("INSERT INTO meta VALUES(?,?)", (key, second.node_ids[0]))

        remote.after_delete = protect
        result = svc.run_purge(batch.id)
        assert (result.state, result.error_code, result.confirmed_volumes) == (
            "deleting",
            "purge_stale",
            1,
        )
        assert remote.calls == [first.message_id]
        assert second.message_id in remote.data
        with svc._catalog.transaction() as db:
            db.execute("DELETE FROM meta WHERE key=? AND value=?", (key, second.node_ids[0]))
        remote.after_delete = lambda: None
        assert svc.run_purge(batch.id).confirmed_volumes == 2
        assert remote.calls == [first.message_id, second.message_id]
        assert not svc.plan_orphans().discardable.volumes


def test_restart_retains_uncertainty_and_allows_independent_work(tmp_path):
    remote = PurgeTransportFake()
    path = tmp_path / "db"

    def interrupted():
        raise Interrupted

    with vault(path, remote) as svc:
        stopped_upload(svc, remote, tmp_path)
        svc.mkdir("Pasta preexistente")
        svc.sync()
        job = svc.start_orphan_cleanup(svc.plan_orphans(), confirm=True)
        remote.after_delete = interrupted
        with pytest.raises(Interrupted):
            svc.run_purge(job.id)
        checkpoint = svc.purge_status(job.id)
        assert (checkpoint.state, checkpoint.uncertain_volumes) == ("deleting", 1)

    def unseen():
        raise VaultError("delete_unconfirmed", "Consulta remota sem confirmação.")

    remote.after_delete = lambda: None
    remote.after_lookup = unseen
    with vault(path, remote) as svc:
        waiting = svc.run_purge(job.id)
        assert (waiting.error_code, waiting.uncertain_volumes) == ("delete_unconfirmed", 1)
        src = tmp_path / "independente"
        src.write_bytes(b"abc")
        tid = svc.enqueue_upload(src, svc.mkdir("Outra pasta"))
        svc.run_ready()
        assert svc.transfer(tid).state == "done"
        remote.after_lookup = lambda: None
        done = svc.run_purge(job.id)
        assert (done.state, done.confirmed_volumes) == ("done", 1)
        assert len(remote.calls) == 1


@pytest.mark.parametrize("foreign", ["namespace", "chat"])
def test_refuses_foreign_preview_or_remote_namespace(tmp_path, foreign):
    remote = PurgeTransportFake()
    with vault(tmp_path / "db", remote) as svc:
        stopped_upload(svc, remote, tmp_path)
        plan = svc.plan_orphans()
        changed = (
            replace(plan, namespace="foreign")
            if foreign == "namespace"
            else replace(plan, chat_id=plan.chat_id - 1)
        )
        assert_code("purge_stale", svc.start_orphan_cleanup, changed, confirm=True)
        batch = svc.start_orphan_cleanup(plan, confirm=True)
        with VaultService(tmp_path / "foreign", remote, Config(remote.chat_id, "foreign")) as peer:
            peer.mkdir("Outro namespace")
            peer.sync()
        result = svc.run_purge(batch.id)
        assert (result.state, result.error_code) == ("rejected", "orphan_scope")
        assert not remote.calls


@pytest.mark.parametrize("environment", ["test", "production"])
def test_real_profiles_always_deny_orphan_cleanup(tmp_path, environment):
    remote = PurgeTransportFake()
    remote.environment = environment
    config = Config(remote.chat_id, "teste", environment)
    remote.storage_identity = config.identity
    with VaultService(tmp_path / "db", remote, config) as svc:
        stopped_upload(svc, remote, tmp_path)
        assert not svc.orphan_cleanup_available
        assert_code("purge_unsupported", svc.start_orphan_cleanup, svc.plan_orphans(), confirm=True)
        assert not remote.calls
        assert not svc.purge_operations()


def test_guarded_remote_adapter_stays_disabled_even_with_simulation_identity(tmp_path):
    class GuardedTransport(PurgeTransportFake):
        purge_enabled = True

        def _authorize_purge_volume(self, *_):
            pytest.fail("O adaptador de exclusão remota foi autorizado.")

        def reconcile_document(self, *_args, **_kwargs):
            pytest.fail("O adaptador de exclusão remota foi consultado.")

    remote = GuardedTransport()
    with vault(tmp_path / "db", remote) as svc:
        stopped_upload(svc, remote, tmp_path)
        assert not svc.orphan_cleanup_available
        assert_code("purge_unsupported", svc.start_orphan_cleanup, svc.plan_orphans(), confirm=True)


def test_workers_must_release_session_before_cleanup(tmp_path):
    remote = PurgeTransportFake()
    with vault(tmp_path / "db", remote, concurrency=2) as svc:
        stopped_upload(svc, remote, tmp_path)
        plan = svc.plan_orphans()
        release, started = Event(), Event()

        def hold(_):
            started.set()
            assert release.wait(3)

        remote.on_send = hold
        source = tmp_path / "running"
        source.write_bytes(b"another")
        tid = svc.enqueue_upload(source)
        worker = Thread(target=svc.run_ready)
        worker.start()
        try:
            assert started.wait(3)
            assert_code("busy", svc.start_orphan_cleanup, plan, confirm=True)
        finally:
            release.set()
            worker.join(3)
        assert svc.transfer(tid).state == "done"
        assert not remote.calls


def test_remote_standalone_manifest_protects_shared_volume(tmp_path):
    remote = PurgeTransportFake()
    with vault(tmp_path / "db", remote) as svc:
        stopped_upload(svc, remote, tmp_path)
        plan = svc.plan_orphans()
        [candidate] = plan.discardable.volumes
        node = "a" * 32
        proof = candidate.proof
        payload = {
            "v": 1,
            "type": "file",
            "id": node,
            "size": proof.size,
            "sha256": proof.sha256,
            "volume_size": proof.size,
            "volumes": [
                {
                    "i": 0,
                    "size": proof.size,
                    "sha256": proof.sha256,
                    "chat": proof.ref.chat_id,
                    "msg": proof.ref.message_id,
                    "uid": proof.ref.unique_id,
                }
            ],
        }
        with vault(tmp_path / "remote", remote) as peer:
            peer._remote.publish("manifest", node, payload)
        batch = svc.start_orphan_cleanup(plan, confirm=True)
        status = svc.run_purge(batch.id)
        assert (status.state, status.error_code) == ("rejected", "orphan_protected")
        assert not remote.calls
