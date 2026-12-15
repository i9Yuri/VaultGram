import shutil
import threading

import pytest

from vaultgram.core.contracts import Change, Config, MessageRef, RemoteDocument, VaultError
from vaultgram.core.service import VaultService


class MemoryTransport:
    chat_id = -100777
    environment = "simulation"

    def __init__(self):
        self.data = {}
        self.accept_then_fail = False
        self.flood = False
        self.on_send = None
        self.lock = threading.Lock()

    def send(self, path, caption, progress):
        data = path.read_bytes()
        with self.lock:
            if self.flood:
                self.flood = False
                raise VaultError("flood_wait", "Aguarde.", retry_after=60)
            mid = max(self.data, default=0) + 1
            doc = RemoteDocument(MessageRef(self.chat_id, mid, str(mid)), caption, len(data))
            self.data[mid] = (doc, data)
            fail = self.accept_then_fail
            self.accept_then_fail = False
        if self.on_send:
            self.on_send(doc)
        if fail:
            raise VaultError("network", "Resposta perdida.")
        progress(len(data), len(data))
        return doc

    def download(self, ref, caption, dest, progress):
        if ref.chat_id != self.chat_id or ref.message_id not in self.data:
            raise VaultError("remote_missing", "Documento ausente.")
        doc, data = self.data[ref.message_id]
        if doc.ref != ref or doc.caption != caption:
            raise VaultError("remote_identity", "Documento divergente.")
        dest.write_bytes(data)
        progress(len(data), len(data))

    def documents(self):
        with self.lock:
            yield from [doc for doc, _ in self.data.values()]

    def find(self, caption):
        return next((doc for doc in self.documents() if doc.caption == caption), None)

    def volumes(self):
        return [doc for doc, _ in self.data.values() if doc.caption.startswith('VG1 {"v":1,"u"')]


@pytest.fixture
def remote():
    return MemoryTransport()


def vault(path, remote, **options):
    return VaultService(path, remote, Config(remote.chat_id, "teste", volume_size=7, **options))


def write_source(tmp_path):
    path = tmp_path / "original.bin"
    path.write_bytes(b"0123456789abcdefghijklmn")
    return path


def test_vertical_multivolume_and_recovery(tmp_path, remote):
    src = write_source(tmp_path)
    dest = tmp_path / "obtido.bin"
    with vault(tmp_path / "first.db", remote) as svc:
        root = svc.mkdir("Projetos")
        work = svc.mkdir("Trabalho")
        up = svc.enqueue_upload(src, root)
        assert svc.run_ready()[0].state == "done"
        node_id = svc.transfer(up).node_id
        assert [doc.size for doc in remote.volumes()] == [7, 7, 7, 3]
        svc.snapshot()
        svc.change([Change(node_id, "rename", "texto.bin"), Change(node_id, "move", work)])
        svc.sync()
        assert len(remote.volumes()) == 4
    with vault(tmp_path / "recovered.db", remote) as svc:
        assert svc.recover() > 0
        assert svc.recover() == 0
        node = svc.list(work)[0]
        assert (node.id, node.name, svc.list(root)) == (node_id, "texto.bin", [])
        down = svc.enqueue_download(node_id, dest)
        svc.run_ready()
        assert svc.transfer(down).state == "done"
        assert dest.read_bytes() == src.read_bytes()


def test_upload_resumes_after_confirmed_message_response_lost(tmp_path, remote):
    src = write_source(tmp_path)
    path = tmp_path / "vault.db"
    with vault(path, remote) as svc:
        up = svc.enqueue_upload(src)
        remote.accept_then_fail = True
        svc.run_ready()
        assert svc.transfer(up).state == "retry"
        assert len(remote.volumes()) == 1
    with vault(path, remote) as svc:
        svc.resume(up)
        svc.run_ready()
        assert svc.transfer(up).state == "done"
        assert len(remote.volumes()) == 4


@pytest.mark.parametrize(("remove", "code"), [(False, "integrity"), (True, "remote_missing")])
def test_invalid_volume_leaves_no_finished_file(tmp_path, remote, remove, code):
    src = write_source(tmp_path)
    dest = tmp_path / "out.bin"
    with vault(tmp_path / "vault.db", remote) as svc:
        up = svc.enqueue_upload(src)
        svc.run_ready()
        second = remote.volumes()[1]
        if remove:
            del remote.data[second.ref.message_id]
        else:
            remote.data[second.ref.message_id] = (second, b"x" * second.size)
        down = svc.enqueue_download(svc.transfer(up).node_id, dest)
        svc.run_ready()
        assert svc.transfer(down).error == code
        assert not dest.exists()


def test_pause_between_volumes_and_resume(tmp_path, remote):
    source = write_source(tmp_path)
    with vault(tmp_path / "vault.db", remote) as svc:
        up = svc.enqueue_upload(source)
        remote.on_send = lambda _: svc.pause(up)
        svc.run_ready()
        assert svc.transfer(up).state == "paused"
        assert len(remote.volumes()) == 1
        remote.on_send = None
        svc.resume(up)
        svc.run_ready()
        assert svc.transfer(up).state == "done"
        assert len(remote.volumes()) == 4


def test_flood_wait_is_global_and_cannot_be_bypassed_by_resume(tmp_path, remote):
    a = write_source(tmp_path)
    b = tmp_path / "second.bin"
    shutil.copyfile(a, b)
    with vault(tmp_path / "vault.db", remote) as svc:
        first = svc.enqueue_upload(a)
        second = svc.enqueue_upload(b)
        remote.flood = True
        svc.run_ready()
        assert svc.transfer(first).error == "flood_wait"
        assert svc.transfer(second).state == "queued"
        svc.resume(first)
        assert svc.run_ready() == []
        assert not remote.data


def test_directory_preserves_empty_file_and_folders(tmp_path, remote):
    src = tmp_path / "dados"
    (src / "vazia").mkdir(parents=True)
    (src / "zero").touch()
    with vault(tmp_path / "vault.db", remote) as svc:
        root, ids = svc.enqueue_directory(src)
        svc.run_ready()
        assert len(ids) == 1
        assert [(n.name, n.kind) for n in svc.list(root)] == [("vazia", "folder"), ("zero", "file")]
        dest = tmp_path / "zero"
        svc.enqueue_download(svc.transfer(ids[0]).node_id, dest)
        svc.run_ready()
        assert dest.read_bytes() == b""
        assert not remote.volumes()


def test_configured_worker_limit(tmp_path, remote):
    first = write_source(tmp_path)
    others = [tmp_path / name for name in ("b", "c")]
    for path in others:
        path.write_bytes(b"x")
    with vault(tmp_path / "vault.db", remote, concurrency=2) as svc:
        ids = [svc.enqueue_upload(path) for path in (first, *others)]
        two_sending = threading.Barrier(2)
        seen = set()
        lock = threading.Lock()

        def observe(doc):
            if not doc.caption.startswith('VG1 {"v":1,"u"'):
                return
            with lock:
                tid = threading.get_ident()
                if tid in seen:
                    return
                seen.add(tid)
                assert sum(svc.transfer(i).state == "running" for i in ids) == 2
            two_sending.wait(timeout=3)

        remote.on_send = observe
        assert [status.state for status in svc.run_ready()] == ["done", "done", "done"]
        assert len(seen) == 2


def test_recover_rejects_fork_before_local_head(tmp_path, remote):
    with vault(tmp_path / "remote.db", remote) as svc:
        svc.mkdir("Remota")
        svc.sync()
    with vault(tmp_path / "local.db", remote) as svc:
        svc.mkdir("Local")
        svc.mkdir("Local 2")
        with pytest.raises(VaultError) as exc:
            svc.sync()
        assert exc.value.code == "catalog_conflict"
    with vault(tmp_path / "recovered.db", remote) as svc:
        svc.recover()
        assert [node.name for node in svc.list()] == ["Remota"]


def test_unexpected_exit_does_not_remove_cancelled_transfer_history(tmp_path, remote):
    class PowerLoss(BaseException):
        pass

    path = tmp_path / "vault.db"
    src = write_source(tmp_path)
    with vault(path, remote) as svc:
        up = svc.enqueue_upload(src)

        def interrupted(_):
            svc.cancel(up)
            raise PowerLoss

        remote.on_send = interrupted
        with pytest.raises(PowerLoss):
            svc.run_ready()
        assert svc.transfer(up).state == "running"
    with vault(path, remote) as svc:
        assert svc.transfer(up).state == "cancelled"
        assert svc.enqueue_upload(src) != up


def test_purge_tombstone_survives_rebuild(tmp_path, remote):
    source = write_source(tmp_path)
    with vault(tmp_path / "original.db", remote) as svc:
        root = svc.mkdir("Pasta")
        svc.enqueue_upload(source, root)
        svc.run_ready()
        svc.snapshot()
        svc.change([Change(root, "trash")])
        svc.purge(root, confirm=True)
        svc.sync()
    with vault(tmp_path / "recovered.db", remote) as svc:
        svc.recover()
        assert not svc.list()
        assert not svc.trash()
        with pytest.raises(VaultError) as exc:
            svc.get(root)
        assert exc.value.code == "not_found"


def test_catalog_recovers_response_lost_when_publishing_journal(tmp_path, remote):
    path = tmp_path / "vault.db"
    with vault(path, remote) as svc:
        svc.mkdir("Pasta")
        remote.accept_then_fail = True
        with pytest.raises(VaultError) as exc:
            svc.sync()
        assert exc.value.code == "network"
        assert len(remote.data) == 1
    with vault(path, remote) as svc:
        svc.sync()
        assert len(remote.data) == 1


def test_download_resumes_verified_partial_and_does_not_download_it_twice(tmp_path, remote):
    class PowerLoss(BaseException):
        pass

    source = write_source(tmp_path)
    db = tmp_path / "vault.db"
    dest = tmp_path / "reassembled"
    with vault(db, remote) as svc:
        up = svc.enqueue_upload(source)
        svc.run_ready()
        down = svc.enqueue_download(svc.transfer(up).node_id, dest)
        requests = []
        download = remote.download

        def interrupted(ref, caption, dest, progress):
            requests.append(ref)
            if len(requests) == 2:
                raise PowerLoss
            download(ref, caption, dest, progress)

        remote.download = interrupted
        with pytest.raises(PowerLoss):
            svc.run_ready()
        assert svc.transfer(down).bytes_done == 7
        assert not dest.exists()
    with vault(db, remote) as svc:
        remote.download = download
        svc.run_ready()
        assert svc.transfer(down).state == "done"
        assert dest.read_bytes() == source.read_bytes()


def test_rebuild_from_snapshot_without_older_operations(tmp_path, remote):
    source = write_source(tmp_path)
    with vault(tmp_path / "original.db", remote) as svc:
        folder = svc.mkdir("Pasta")
        up = svc.enqueue_upload(source, folder)
        svc.run_ready()
        svc.snapshot()
        svc.change([Change(svc.transfer(up).node_id, "rename", "Atual")])
        svc.sync()
    for mid, (doc, _) in list(remote.data.items()):
        if '"t":"ops"' in doc.caption and ('"u":"1-' in doc.caption or '"u":"2-' in doc.caption):
            del remote.data[mid]
    with vault(tmp_path / "reconstructed.db", remote) as svc:
        assert svc.recover() == 3
        assert [node.name for node in svc.list(folder)] == ["Atual"]


def test_cancelled_upload_does_not_reserve_name_or_allow_restore(tmp_path, remote):
    source = write_source(tmp_path)
    with vault(tmp_path / "vault.db", remote) as svc:
        up = svc.enqueue_upload(source)
        svc.cancel(up)
        assert svc.transfer(up).state == "cancelled"
        assert not svc.trash()
        assert svc.enqueue_upload(source) != up
        with pytest.raises(VaultError):
            svc.change([Change(svc.transfer(up).node_id, "restore")])


def test_exit_after_atomic_publication_recovers_without_writing_destination_again(
    tmp_path, remote, monkeypatch
):
    import os

    class PowerLoss(BaseException):
        pass

    source = write_source(tmp_path)
    db = tmp_path / "vault.db"
    dest = tmp_path / "verified"
    with vault(db, remote) as svc:
        up = svc.enqueue_upload(source)
        svc.run_ready()
        down = svc.enqueue_download(svc.transfer(up).node_id, dest)
        link = os.link

        def interrupted(*args, **kwargs):
            link(*args, **kwargs)
            raise PowerLoss

        with monkeypatch.context() as patch:
            patch.setattr(os, "link", interrupted)
            with pytest.raises(PowerLoss):
                svc.run_ready()
        assert dest.read_bytes() == source.read_bytes()
        inode = dest.stat().st_ino
    with vault(db, remote) as svc:
        svc.run_ready()
        assert svc.transfer(down).state == "done"
        assert dest.stat().st_ino == inode


def test_download_does_not_overwrite_file_created_after_enqueue(tmp_path, remote):
    source = write_source(tmp_path)
    target = tmp_path / "existente"
    with vault(tmp_path / "vault.db", remote) as svc:
        up = svc.enqueue_upload(source)
        svc.run_ready()
        down = svc.enqueue_download(svc.transfer(up).node_id, target)
        target.write_bytes(b"arquivo do usuario")
        svc.run_ready()
        assert svc.transfer(down).error == "destination_exists"
        assert target.read_bytes() == b"arquivo do usuario"
