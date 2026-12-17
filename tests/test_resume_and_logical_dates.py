"""Retomada após reinício e semântica das datas lógicas."""

import json
import os
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication

from test_core_storage import MemoryTransport, vault, write_source
from test_transfers_tabs import _progress, _status
from vaultgram.core import transfers
from vaultgram.core.contracts import Change
from vaultgram.poc.volumes import sha256_file
from vaultgram.ui.pages import TransferPage


class PowerLoss(BaseException):
    pass


@pytest.fixture
def remote():
    return MemoryTransport()


def counting(remote):
    sent = []
    send = remote.send

    def wrapped(path, caption, progress):
        sent.append(caption)
        return send(path, caption, progress)

    remote.send = wrapped
    return sent


def as_legacy_signature(db, *, device=999):
    """Reescreve a assinatura no formato antigo, com outro st_dev, como após um reinício."""
    con = sqlite3.connect(db)
    for tid, sig in con.execute("SELECT id,source_signature FROM transfer").fetchall():
        ino, size, mtime = (
            json.loads(sig)[-3:] if len(json.loads(sig)) == 3 else json.loads(sig)[1:4]
        )
        legacy = json.dumps([device, ino, size, mtime, mtime + 1])
        con.execute("UPDATE transfer SET source_signature=? WHERE id=?", (legacy, tid))
    con.commit()
    con.close()


def test_multivolume_upload_interrupted_after_first_volume_resumes_without_resending(
    tmp_path, remote
):
    src = write_source(tmp_path)  # 24 bytes, volumes de 7 => 4 volumes
    db = tmp_path / "v.db"
    sent = counting(remote)
    with vault(db, remote) as svc:
        tid = svc.enqueue_upload(src)
        node_id = svc.transfer(tid).node_id

        def lose_power_on_second_volume(doc):
            if len(remote.data) == 2:
                raise PowerLoss

        remote.on_send = lose_power_on_second_volume
        with pytest.raises(PowerLoss):
            svc.run_ready()
    remote.on_send = None
    assert len(remote.volumes()) == 2  # volume 0 confirmado, volume 1 com publicação incerta
    as_legacy_signature(db)  # outro st_dev e ctime, como depois de desligar o computador

    with vault(db, remote) as svc:
        status = svc.transfer(tid)
        assert status.state in {"queued", "retry"}  # sobreviveu ao reinício
        con = svc._catalog
        with con.transaction() as c:
            assert c.execute("SELECT COUNT(*) FROM volume WHERE ref IS NOT NULL").fetchone()[0] >= 1
        svc.resume(tid) if status.state == "retry" else None
        before = len(sent)
        svc.run_ready()
        assert svc.transfer(tid).state == "done", svc.transfer(tid).error
        # Só os volumes 2 e 3 foram transmitidos. O 0 foi reutilizado; o 1, reconciliado.
        resent = sorted(json.loads(c[4:])["i"] for c in sent[before:] if "i" in json.loads(c[4:]))
        assert resent == [2, 3]
        assert len(remote.volumes()) == 4
        captions = [d.caption for d in remote.volumes()]
        assert len(captions) == len(set(captions))
        dest = tmp_path / "out.bin"
        svc.enqueue_download(node_id, dest)
        svc.run_ready()
        assert dest.read_bytes() == src.read_bytes()


def test_pending_transfer_created_before_metadata_migration_still_resumes(tmp_path, remote):
    src = write_source(tmp_path)
    db = tmp_path / "v.db"
    with vault(db, remote) as svc:
        tid = svc.enqueue_upload(src)
        node_id = svc.transfer(tid).node_id
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE node DROP COLUMN source_created_at")
    con.execute("ALTER TABLE node DROP COLUMN source_modified_at")
    con.execute("ALTER TABLE transfer DROP COLUMN dest_root")
    con.execute("ALTER TABLE transfer DROP COLUMN pause_reason")
    con.execute("ALTER TABLE transfer DROP COLUMN priority")
    con.execute("ALTER TABLE transfer DROP COLUMN defer_count")
    con.execute("ALTER TABLE transfer DROP COLUMN upload_fingerprint")
    con.execute("ALTER TABLE transfer DROP COLUMN upload_manifest")
    con.execute("ALTER TABLE transfer DROP COLUMN dest_identity")
    con.execute("ALTER TABLE transfer DROP COLUMN download_stage")
    con.execute("ALTER TABLE transfer DROP COLUMN telegram_import")
    con.execute("ALTER TABLE transfer DROP COLUMN verified_sha256")
    con.execute("ALTER TABLE node DROP COLUMN telegram_message_at")
    con.execute("ALTER TABLE node DROP COLUMN integrity")
    con.execute("DROP TABLE purge_volume")
    con.execute("DROP TABLE purge_job")
    con.execute("PRAGMA user_version=3")
    con.commit()
    con.close()
    as_legacy_signature(db)
    with vault(db, remote) as svc:  # migra ao abrir
        svc.run_ready()
        assert svc.transfer(tid).state == "done"
        node = svc.get(node_id)
        assert (node.source_created_at, node.source_modified_at) == (None, None)
        assert node.state == "ready"


def test_really_changed_source_fails_visibly_and_keeps_confirmed_volumes(tmp_path, remote):
    src = write_source(tmp_path)
    db = tmp_path / "v.db"
    original = src.stat()
    with vault(db, remote) as svc:
        tid = svc.enqueue_upload(src)
        remote.on_send = lambda doc: (
            (_ for _ in ()).throw(PowerLoss) if len(remote.data) == 2 else None
        )
        with pytest.raises(PowerLoss):
            svc.run_ready()
    remote.on_send = None
    os.utime(src, ns=(original.st_atime_ns, original.st_mtime_ns + 10**9))
    with vault(db, remote) as svc:
        svc.run_ready()
        status = svc.transfer(tid)
        assert (status.state, status.error) == ("failed", "source_changed")
        assert status.volumes_done >= 1  # checkpoint preservado
        os.utime(src, ns=(original.st_atime_ns, original.st_mtime_ns))
        svc.resume(tid)
        svc.run_ready()
        assert svc.transfer(tid).state == "done"
        assert len(remote.volumes()) == 4


@pytest.mark.parametrize("offset", [0, 14], ids=["confirmed-prefix", "unsent-suffix"])
@pytest.mark.parametrize("reopen", [False, True], ids=["same-run", "reopened"])
def test_changed_content_with_original_stat_preserves_first_volume(
    tmp_path, remote, offset, reopen
):
    src = write_source(tmp_path)
    original = src.read_bytes()
    stat = src.stat()
    db = tmp_path / "vault.db"

    def replace_content(data):
        src.write_bytes(data)
        os.utime(src, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert transfers.signature(src.stat()) == transfers.signature(stat)

    def modify_after_first(doc):
        if len(remote.volumes()) == 1:
            if reopen:
                svc.pause(tid)
            else:
                replace_content(original[:offset] + b"!" + original[offset + 1 :])

    with vault(db, remote) as svc:
        tid = svc.enqueue_upload(src)
        remote.on_send = modify_after_first
        svc.run_ready()
        if reopen:
            assert svc.transfer(tid).state == "paused"
    remote.on_send = None
    first = remote.volumes()[0]
    with vault(db, remote) as svc:
        if reopen:
            replace_content(original[:offset] + b"!" + original[offset + 1 :])
            svc.resume(tid)
            svc.run_ready()
        status = svc.transfer(tid)
        assert (status.state, status.error, status.volumes_done) == ("failed", "source_changed", 1)
        assert remote.volumes() == [first]
        replace_content(original)
        svc.resume(tid)
        svc.run_ready()
        assert svc.transfer(tid).state == "done"
        assert remote.volumes()[0] == first
        assert len(remote.volumes()) == 4
        svc.enqueue_download(status.node_id, tmp_path / "out")
        svc.run_ready()
        assert (tmp_path / "out").read_bytes() == original
        assert svc.get(status.node_id).sha256 == sha256_file(src)


def test_restart_after_manifest_dispatch_finishes_without_source(tmp_path, remote):
    src = write_source(tmp_path)
    original = src.read_bytes()
    db = tmp_path / "vault.db"
    send = remote.send

    def interrupted(path, caption, progress):
        progress.before_publish()
        doc = send(path, caption, progress)
        if json.loads(caption[4:]).get("t") == "manifest":
            raise PowerLoss
        return doc

    with vault(db, remote) as svc:
        tid = svc.enqueue_upload(src)
        node = svc.transfer(tid).node_id
        remote.send = interrupted
        with pytest.raises(PowerLoss):
            svc.run_ready()
    remote.send = send
    src.unlink()
    original_refs = remote.volumes()
    with vault(db, remote) as svc:
        svc.run_ready()
        assert svc.transfer(tid).state == "done"
        assert remote.volumes() == original_refs
        assert sum('"t":"manifest"' in doc.caption for doc in remote.documents()) == 1
    with vault(tmp_path / "recovered.db", remote) as svc:
        assert svc.recover() == 1
        svc.enqueue_download(node, tmp_path / "out")
        svc.run_ready()
        assert (tmp_path / "out").read_bytes() == original


def test_legacy_partial_upload_without_full_fingerprint_preserves_remote_refs(tmp_path, remote):
    src = write_source(tmp_path)
    db = tmp_path / "vault.db"
    with vault(db, remote) as svc:
        tid = svc.enqueue_upload(src)
        remote.on_send = lambda doc: svc.pause(tid) if len(remote.volumes()) == 1 else None
        svc.run_ready()
        assert svc.transfer(tid).state == "paused"
        with svc._catalog.transaction() as conn:
            conn.execute("UPDATE transfer SET upload_fingerprint=NULL WHERE id=?", (tid,))
    first = remote.volumes()[0]
    remote.on_send = None
    with vault(db, remote) as svc:
        svc.resume(tid)
        svc.run_ready()
        status = svc.transfer(tid)
        assert (status.state, status.error, status.volumes_done) == (
            "failed",
            "source_unverified",
            1,
        )
        assert remote.volumes() == [first]


def test_same_source_ignores_device_and_ctime_but_not_content_identity(tmp_path):
    path = tmp_path / "a"
    path.write_bytes(b"abc")
    st = path.stat()
    assert transfers.same_source(st, transfers.signature(st))
    legacy = json.dumps([1, st.st_ino, st.st_size, st.st_mtime_ns, 5])
    assert transfers.same_source(st, legacy)
    assert not transfers.same_source(
        st, json.dumps([1, st.st_ino, st.st_size + 1, st.st_mtime_ns, 5])
    )
    assert not transfers.same_source(st, None)
    assert not transfers.same_source(st, "lixo")


def test_logical_modified_at_semantics(tmp_path, remote):
    src = write_source(tmp_path)
    with vault(tmp_path / "v.db", remote) as svc:
        folder = svc.mkdir("Pasta")
        tid = svc.enqueue_upload(src)
        svc.run_ready()
        node_id = svc.transfer(tid).node_id
        base = svc.get(node_id)

        def untouched(node):
            return (node.created_at, node.source_created_at, node.source_modified_at) == (
                base.created_at,
                base.source_created_at,
                base.source_modified_at,
            )

        last = base.modified_at
        for change in (
            Change(node_id, "rename", "b.bin"),
            Change(node_id, "move", folder),
            Change(node_id, "trash"),
            Change(node_id, "restore"),
        ):
            svc.change([change])
            node = svc.get(node_id)
            assert node.modified_at > last and untouched(node)
            last = node.modified_at

        svc.change([Change(node_id, "open")])
        opened = svc.get(node_id)
        assert opened.modified_at == last and opened.opened_at and untouched(opened)
        svc.change([Change(node_id, "favorite", True)])
        svc.change([Change(node_id, "favorite", False)])
        faved = svc.get(node_id)
        assert (faved.modified_at, faved.opened_at) == (last, opened.opened_at)

        dest = tmp_path / "baixado.bin"
        svc.enqueue_download(node_id, dest)
        svc.run_ready()
        downloaded = svc.get(node_id)
        assert downloaded.modified_at == last and downloaded.opened_at >= opened.opened_at
        assert untouched(downloaded)
        svc.sync()
    with vault(tmp_path / "r.db", remote) as svc:
        svc.recover()
        recovered = svc.get(node_id)
        assert (recovered.modified_at, recovered.opened_at) == (last, downloaded.opened_at)
        assert untouched(recovered)


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def test_new_failure_moves_the_view_to_history_instead_of_vanishing(app):
    page = TransferPage()
    try:
        page.update_progress(_progress(_status(1, "queued")))
        assert page.tabs.currentIndex() == 0 and len(page.model.rows) == 1
        page.update_progress(_progress(_status(1, "failed", error="source_changed")))
        assert page.tabs.currentIndex() == 2
        assert [s.id for s in page.model.rows] == [1]
    finally:
        page.close()
