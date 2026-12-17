import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_core_storage import MemoryTransport, vault, write_source
from vaultgram.core.contracts import VaultError


class SlowTransport(MemoryTransport):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.interrupting = threading.Event()
        self.ack = threading.Event()
        self.release = threading.Event()
        self.block_send = False
        self.block_download = False
        self.invoked = []

    def slow(self, progress):
        self.started.set()
        while not self.release.wait(0.01):
            try:
                check = getattr(progress, "check", None)
                if check:
                    check()
            except VaultError:
                self.interrupting.set()
                self.ack.wait(2)
                raise

    def send(self, path, caption, progress):
        if caption.startswith('VG1 {"v":1,"u"'):
            self.invoked.append(caption)
            if self.block_send and len(self.invoked) == 2:
                self.slow(progress)
        return super().send(path, caption, progress)

    def download(self, ref, caption, dest, progress):
        if self.block_download and caption.startswith('VG1 {"v":1,"u"'):
            self.slow(progress)
        super().download(ref, caption, dest, progress)


def test_pause_upload_before_volume_confirms_and_resume_after_restart(tmp_path):
    remote = SlowTransport()
    remote.block_send = True
    database = tmp_path / "vault.db"
    original = write_source(tmp_path)
    with (
        vault(database, remote, queue_mode="fifo") as svc,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        up = svc.enqueue_upload(original)
        worker = pool.submit(svc.run_ready)
        try:
            assert remote.started.wait(2)
            svc.pause(up)
            assert svc.transfer(up).state == "pausing"
            assert remote.interrupting.wait(1)
            assert svc.transfer(up).state == "pausing"
            remote.ack.set()
            assert worker.result(timeout=2)[0].state == "paused"
            assert svc.transfer(up).volumes_done == 1
            assert len(remote.volumes()) == 1
        finally:
            remote.release.set()
            remote.ack.set()
    with vault(database, remote) as svc:
        svc.resume(up)
        svc.run_ready()
        assert svc.transfer(up).state == "done"
        assert len(remote.volumes()) == 4
        assert remote.invoked.count(remote.volumes()[0].caption) == 1


@pytest.mark.parametrize("direction", ["up", "down"])
def test_cancel_active_and_queued_jobs_does_not_block_other_items(tmp_path, direction):
    remote = SlowTransport()
    database = tmp_path / "vault.db"
    source = write_source(tmp_path)
    next_file = tmp_path / "next.bin"
    next_file.write_bytes(b"following")
    queued_path = tmp_path / "skipped.bin"
    queued_path.write_bytes(b"skip")
    dest = tmp_path / "destination.bin"
    with (
        vault(database, remote, queue_mode="fifo") as svc,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        if direction == "up":
            remote.block_send = True
            target = svc.enqueue_upload(source)
        else:
            uploaded = svc.enqueue_upload(source)
            svc.run_ready()
            remote.block_download = True
            target = svc.enqueue_download(svc.transfer(uploaded).node_id, dest)
        queued = svc.enqueue_upload(queued_path)
        following = svc.enqueue_upload(next_file)
        worker = pool.submit(svc.run_ready)
        try:
            assert remote.started.wait(2)
            svc.cancel(queued)
            assert svc.transfer(queued).state == "cancelled"
            svc.cancel(target)
            assert svc.transfer(target).state == "cancelling"
            assert remote.interrupting.wait(1)
            assert svc.transfer(following).state == "queued"
            remote.ack.set()
            worker.result(timeout=3)
            assert svc.transfer(target).state == "cancelled"
            assert svc.transfer(following).state == "done"
            assert not dest.exists()
        finally:
            remote.release.set()
            remote.ack.set()
        if direction == "up":
            node = svc.transfer(target).node_id
            with svc._catalog.transaction() as db:
                orphan = db.execute(
                    "SELECT idx, ref FROM orphan_volume WHERE node_id=? ORDER BY idx", (node,)
                ).fetchall()
            assert [(row["idx"], bool(row["ref"])) for row in orphan] == [(0, True), (1, False)]
            assert all(
                f'"u":"{node}"' not in doc.caption
                for doc in remote.documents()
                if '"t":"manifest"' in doc.caption
            )
    with vault(database, remote) as svc:
        assert svc.transfer(target).state == svc.transfer(queued).state == "cancelled"


def test_control_is_detected_during_tdlib_receive_silence():
    from vaultgram.poc.tdlib_poc import Td

    td = object.__new__(Td)
    td.updates = []

    def recv(timeout=1.0):
        time.sleep(min(timeout, 0.02))

    td._recv = recv
    calls = []

    def check():
        calls.append(True)
        if len(calls) == 2:
            raise VaultError("paused", "interrompido")

    with pytest.raises(VaultError, match="interrompido"):
        td.pump_until(lambda _: False, timeout=0.75, check=check)


@pytest.mark.parametrize("requested", ["paused", "cancelled"])
@pytest.mark.parametrize("direction", ["up", "down"])
def test_adapter_interrupts_tdlib_in_silence_without_deleting_messages(
    tmp_path, requested, direction
):
    import json

    from test_core_tdlib import CAPTION, CHAT, message
    from vaultgram.core.contracts import MessageRef, TransferControl
    from vaultgram.poc.tdlib_poc import Td
    from vaultgram.transport.tdlib import TdlibTransport, VaultTestPolicy

    class Backend:
        def __init__(self):
            self.calls = []
            self.replies = []
            self.active = False

        def td_create_client_id(self):
            return 1

        def td_execute(self, _):
            return b'{"@type":"ok"}'

        def td_send(self, _client, raw):
            req = json.loads(raw)
            self.calls.append(req)
            match req["@type"]:
                case "preliminaryUploadFile":
                    self.active = True
                    response = {
                        "@type": "file",
                        "id": 5,
                        "remote": {
                            "is_uploading_active": True,
                            "uploaded_size": 0,
                        },
                    }
                case "downloadFile":
                    self.active = True
                    return
                case "getMessage":
                    response = message()
                case "getOption" | "cancelDownloadFile" | "cancelPreliminaryUploadFile":
                    response = {"@type": "ok"}
                case _:
                    raise AssertionError(req)
            self.replies.append(json.dumps({**response, "@extra": req["@extra"]}).encode())

        def td_receive(self, _timeout):
            return self.replies.pop(0) if self.replies else None

    backend = Backend()
    client = Td(backend=backend, policy=VaultTestPolicy(CHAT))
    client.retain_file_events = False
    adapter = TdlibTransport(client, CHAT)
    path = tmp_path / "sample"
    path.write_bytes(b"abc")

    def stop():
        if backend.active:
            raise VaultError(requested, "controle solicitado")

    progress = TransferControl(lambda *_: None, stop)
    with pytest.raises(VaultError) as exc:
        if direction == "up":
            adapter.send(path, CAPTION, progress)
        else:
            adapter.download(MessageRef(CHAT, 100, "unique"), CAPTION, tmp_path / "out", progress)
    assert exc.value.code == requested
    operations = [req["@type"] for req in backend.calls][1:]
    assert operations == (
        ["preliminaryUploadFile", "cancelPreliminaryUploadFile"]
        if direction == "up"
        else ["getMessage", "downloadFile", "cancelDownloadFile"]
    )
    assert backend.calls[-1]["file_id"] == 5
    if direction == "down":
        assert backend.calls[-1]["only_if_pending"] is False


def test_pause_download_reuses_verified_volume_after_restart(tmp_path):
    remote = SlowTransport()
    database = tmp_path / "vault.db"
    source = write_source(tmp_path)
    destination = tmp_path / "result.bin"
    copied = []
    original_download = remote.download

    def slow_second(ref, caption, dest, progress):
        if caption.startswith('VG1 {"v":1,"u"'):
            copied.append(ref)
            if len(copied) == 2:
                remote.slow(progress)
        original_download(ref, caption, dest, progress)

    with (
        vault(database, remote, queue_mode="fifo") as svc,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        up = svc.enqueue_upload(source)
        svc.run_ready()
        down = svc.enqueue_download(svc.transfer(up).node_id, destination)
        remote.download = slow_second
        running = pool.submit(svc.run_ready)
        try:
            assert remote.started.wait(2)
            svc.pause(down)
            assert remote.interrupting.wait(1)
            assert svc.transfer(down).state == "pausing"
            remote.ack.set()
            assert running.result(timeout=2)[0].state == "paused"
            assert svc.transfer(down).volumes_done == 1
            assert not destination.exists()
        finally:
            remote.release.set()
            remote.ack.set()
    with vault(database, remote) as svc:
        svc.resume(down)
        svc.run_ready()
        assert svc.transfer(down).state == "done"
        assert destination.read_bytes() == source.read_bytes()
        assert copied.count(copied[0]) == 1


def test_unacknowledged_stop_is_failure_until_session_reopens(tmp_path):
    remote = SlowTransport()
    db_path = tmp_path / "vault.db"
    source = write_source(tmp_path)
    remote.block_send = True

    slow = remote.slow

    def fail_cancel(progress):
        try:
            slow(progress)
        except VaultError:
            raise VaultError("interrupt_unconfirmed", "sem retorno") from None

    remote.slow = fail_cancel
    with vault(db_path, remote) as svc, ThreadPoolExecutor(max_workers=1) as pool:
        up = svc.enqueue_upload(source)
        running = pool.submit(svc.run_ready)
        try:
            assert remote.started.wait(2)
            svc.cancel(up)
            assert remote.interrupting.wait(1)
            remote.ack.set()
            status = running.result(timeout=2)[0]
            assert (status.state, status.error) == ("failed", "interrupt_unconfirmed")
            with pytest.raises(VaultError, match="Reabra"):
                svc.cancel(up)
        finally:
            remote.release.set()
            remote.ack.set()
    with vault(db_path, remote) as svc:
        assert svc.transfer(up).state == "cancelled"
        assert len(remote.volumes()) == 1


def test_control_can_stop_a_job_waiting_for_tdlib_lock(tmp_path):
    from test_core_tdlib import CAPTION, CHAT, StubTd
    from vaultgram.core.contracts import TransferControl
    from vaultgram.transport.tdlib import TdlibTransport

    requested = threading.Event()
    td = StubTd()
    adapter = TdlibTransport(td, CHAT)
    path = tmp_path / "x"
    path.write_bytes(b"abc")

    def stop():
        if requested.is_set():
            raise VaultError("cancelled", "interrompido")

    with ThreadPoolExecutor(max_workers=1) as pool, adapter._lock:
        result = pool.submit(adapter.send, path, CAPTION, TransferControl(lambda *_: None, stop))
        requested.set()
        with pytest.raises(VaultError, match="interrompido"):
            result.result(timeout=0.9)
    assert not td.requests


def test_cancel_during_publication_keeps_the_final_volume_as_orphan(tmp_path):
    remote = MemoryTransport()
    original = write_source(tmp_path)
    with vault(tmp_path / "vault.db", remote) as svc:
        up = svc.enqueue_upload(original)
        committed = []

        def before_reply(doc):
            committed.append(doc)
            svc.cancel(up)
            assert svc.transfer(up).state == "cancelling"

        remote.on_send = before_reply
        status = svc.run_ready()[0]
        assert (status.state, status.volumes_done) == ("cancelled", 1)
        with svc._catalog.transaction() as db:
            orphan = db.execute("SELECT ref FROM orphan_volume").fetchone()[0]
        assert str(committed[0].ref.message_id) in orphan
        assert len(remote.data) == 1


def test_controlled_upload_attaches_preliminary_id_but_returns_final_message(tmp_path):
    from test_core_tdlib import CAPTION, CHAT, StubTd
    from vaultgram.core.contracts import TransferControl
    from vaultgram.transport.tdlib import TdlibTransport, VaultTestPolicy

    class Uploaded(StubTd):
        def __init__(self):
            super().__init__()
            self.policy = VaultTestPolicy(CHAT)

        def call(self, request, **kwargs):
            if request["@type"] == "preliminaryUploadFile":
                self.policy.check(request)
                self.requests.append(request)
                return {"@type": "file", "id": 55, "remote": {"uploaded_size": 3}}
            return super().call(request, **kwargs)

    td = Uploaded()
    path = tmp_path / "x"
    path.write_bytes(b"abc")
    doc = TdlibTransport(td, CHAT).send(
        path, CAPTION, TransferControl(lambda *_: None, lambda: None)
    )
    assert doc.ref.message_id == 100
    assert [req["@type"] for req in td.requests] == ["preliminaryUploadFile", "sendMessage"]
    assert td.requests[1]["input_message_content"]["document"]["document"] == {
        "@type": "inputFileId",
        "id": 55,
    }
    assert td.policy.preliminary_id is None


def test_file_control_requests_are_denied_outside_active_operation():
    from test_core_tdlib import CHAT
    from vaultgram.poc.policy import Forbidden
    from vaultgram.transport.tdlib import VaultTestPolicy

    policy = VaultTestPolicy(CHAT)
    policy.allowed_files.add(5)
    for request in (
        {"@type": "cancelDownloadFile", "file_id": 5, "only_if_pending": False},
        {"@type": "cancelPreliminaryUploadFile", "file_id": 5},
        {
            "@type": "preliminaryUploadFile",
            "file": {"@type": "inputFileLocal", "path": "/tmp/file"},
            "file_type": {"@type": "fileTypeDocument"},
            "priority": 16,
        },
    ):
        with pytest.raises(Forbidden):
            policy.check(request)


def test_tdlib_history_and_same_file_wait_do_not_interrupt_other_downloads(tmp_path, monkeypatch):
    import json
    from queue import Empty, Queue

    from test_core_tdlib import CAPTION, CHAT, message
    from vaultgram.core.contracts import MessageRef, TransferControl
    from vaultgram.poc.tdlib_poc import Td
    from vaultgram.transport import tdlib

    cache = tmp_path / "tdlib_files"
    cache.mkdir()
    for fid in (5, 6):
        (cache / str(fid)).write_bytes(bytes((fid,)) * 3)
    monkeypatch.setattr(tdlib, "DATA_DIR", tmp_path)
    first_started, second_lookup, cancel = (threading.Event() for _ in range(3))
    cancels, overlap = [], []

    class Backend:
        def __init__(self):
            self.responses = Queue()

        def td_create_client_id(self):
            return 1

        def td_execute(self, _):
            return None

        def td_send(self, _cid, raw):
            request = json.loads(raw)
            kind = request["@type"]
            result = {"@type": "ok"}
            if kind == "getMessage":
                mid = request["message_id"]
                result = message(mid)
                result["content"]["document"]["document"]["id"] = 5 if mid != 101 else 6
                if mid == 102:
                    second_lookup.set()
            elif kind == "getChatHistory":
                result = {"@type": "messages", "messages": []}
            elif kind == "downloadFile":
                fid = request["file_id"]
                if fid == 5 and not first_started.is_set():
                    first_started.set()
                    return
                if fid == 5 and not cancels:
                    overlap.append(fid)
                result = {
                    "@type": "file",
                    "id": fid,
                    "local": {"is_downloading_completed": True, "path": str(cache / str(fid))},
                }
            elif kind == "cancelDownloadFile":
                cancels.append(request["file_id"])
            self.responses.put(json.dumps({**result, "@extra": request["@extra"]}).encode())

        def td_receive(self, timeout):
            try:
                return self.responses.get(timeout=timeout)
            except Empty:
                return None

    td = Td(backend=Backend(), policy=tdlib.VaultTestPolicy(CHAT))
    td.retain_file_events = False
    adapter = tdlib.TdlibTransport(td, CHAT)

    def check_first():
        if cancel.is_set():
            raise VaultError("cancelled", "Cancelado.")

    def download(mid, check=lambda: None):
        out = tmp_path / str(mid)
        adapter.download(
            MessageRef(CHAT, mid, "unique"), CAPTION, out, TransferControl(lambda *_: None, check)
        )
        return out.read_bytes()

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(download, 100, check_first)
        try:
            assert first_started.wait(2)
            second = pool.submit(download, 102)
            assert second_lookup.wait(2)
            assert list(adapter.documents()) == []
            independent = pool.submit(download, 101)
            assert independent.result(timeout=3) == bytes((6,)) * 3
        finally:
            cancel.set()
        with pytest.raises(VaultError) as exc:
            first.result(timeout=3)
        assert exc.value.code == "cancelled"
        assert second.result(timeout=3) == bytes((5,)) * 3
    assert cancels == [5]
    assert overlap == []


def test_interrupted_publication_is_reconciled_without_resending_or_blocking_queue(tmp_path):
    class Crash(BaseException):
        pass

    remote = MemoryTransport()
    db = tmp_path / "vault.db"
    src = write_source(tmp_path)
    following = tmp_path / "following.bin"
    following.write_bytes(b"hello")
    send = remote.send
    with vault(db, remote, queue_mode="fifo") as svc:
        transfer = svc.enqueue_upload(src)
        next_id = svc.enqueue_upload(following)

        def interrupted(path, caption, progress):
            progress.before_publish()
            svc.cancel(transfer)
            raise Crash

        remote.send = interrupted
        with pytest.raises(Crash):
            svc.run_ready()

    with vault(db, remote, queue_mode="fifo") as svc:
        remote.send = send
        assert svc.transfer(transfer).state == "retry"
        svc.run_ready()
        assert svc.transfer(next_id).state == "done"
        assert svc.transfer(transfer).error == "send_unconfirmed"
        with svc._catalog.transaction() as conn:
            caption = conn.execute(
                "SELECT substr(key,8) FROM meta WHERE key LIKE 'flight:%'"
            ).fetchone()[0]
            conn.execute("UPDATE transfer SET retry_at=0 WHERE id=?", (transfer,))
        volume = tmp_path / "first-volume"
        volume.write_bytes(src.read_bytes()[:7])
        doc = send(volume, caption, lambda *_: None)
        svc.run_ready()
        assert svc.transfer(transfer).state == "cancelled"
        assert svc.transfer(transfer).volumes_done == 1
        assert [d.ref for d in remote.documents() if d.caption == caption] == [doc.ref]


def test_worker_error_does_not_leave_a_running_row_or_block_next_item(tmp_path):
    remote = MemoryTransport()
    source = write_source(tmp_path)
    send = remote.send
    following = tmp_path / "following.txt"
    following.write_bytes(b"next")

    with vault(tmp_path / "vault.db", remote) as svc:
        bad_id = svc.enqueue_upload(source)
        good_id = svc.enqueue_upload(following)
        bad_node = svc.transfer(bad_id).node_id

        def send_with_error(path, caption, progress):
            if bad_node in caption:
                raise RuntimeError("worker abortou")
            return send(path, caption, progress)

        remote.send = send_with_error
        svc.run_ready()
        assert svc.transfer(bad_id).error == "worker_error"
        assert svc.transfer(bad_id).state == "failed"
        assert svc.transfer(good_id).state == "done"


def test_legacy_active_upload_is_recovered_conservatively(tmp_path):
    import hashlib

    from vaultgram.core.contracts import Config
    from vaultgram.core.service import VaultService

    remote = MemoryTransport()
    remote.environment = "test"
    cfg = Config(remote.chat_id, "legacy", "test", volume_size=7)
    db = tmp_path / "legacy.db"
    src = write_source(tmp_path)
    next_file = tmp_path / "next.bin"
    next_file.write_bytes(b"next")
    with VaultService(db, remote, cfg) as svc:
        up = svc.enqueue_upload(src)
        following = svc.enqueue_upload(next_file)
        node_id = svc.transfer(up).node_id
        with svc._catalog.transaction() as conn:
            conn.execute("DELETE FROM meta WHERE key='publication_tracking_v1'")
            conn.execute(
                "UPDATE transfer SET state='running',command='cancelled' WHERE id=?", (up,)
            )
            conn.execute(
                "INSERT INTO volume VALUES(?,0,7,?,NULL)",
                (node_id, hashlib.sha256(src.read_bytes()[:7]).hexdigest()),
            )
    with VaultService(db, remote, cfg) as svc:
        assert svc.transfer(up).state == "retry"
        svc.run_ready()
        assert svc.transfer(up).error == "send_unconfirmed"
        assert svc.transfer(following).state == "done"
        assert all(node_id not in doc.caption for doc in remote.documents())
