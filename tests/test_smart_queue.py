"""Escalonamento inteligente, preempção cooperativa, priorização e persistência."""

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

import pytest
from PySide6.QtCore import QItemSelectionModel, QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from test_core_storage import MemoryTransport, vault
from test_transfers_tabs import _progress, _status
from vaultgram.core.catalog import MIGRATIONS
from vaultgram.core.contracts import Config, TransferStatus
from vaultgram.core.service import VaultService
from vaultgram.core.transfers import MAX_DEFERRALS
from vaultgram.ui.controller import DesktopController
from vaultgram.ui.pages import SettingsPage, TransferDrawer, TransferPage, queue_mode_preference
from vaultgram.ui.window import VaultWindow


@pytest.fixture
def remote():
    return MemoryTransport()


def make_source(tmp_path, name: str, data: bytes):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def tracked_transport(remote):
    sent = []
    downloaded = []
    orig_send = remote.send
    orig_down = remote.download

    def send(path, caption, progress):
        sent.append(caption)
        return orig_send(path, caption, progress)

    def download(ref, caption, dest, progress):
        downloaded.append(caption)
        return orig_down(ref, caption, dest, progress)

    remote.send = send
    remote.download = download
    return sent, downloaded


def volume_indices(captions):
    result = []
    for cap in captions:
        meta = json.loads(cap[4:])
        if "i" in meta:
            result.append((meta["u"], meta["i"]))
    return result


def test_small_upload_runs_immediately_via_fast_lane_without_waiting_for_volume(tmp_path, remote):
    sent, _ = tracked_transport(remote)
    big = make_source(tmp_path, "filme.bin", b"A" * 28)  # 4 volumes de 7 bytes
    small = make_source(tmp_path, "foto.jpg", b"XYZ")  # 1 volume de 3 bytes

    vol0_started = threading.Event()
    release_vol0 = threading.Event()
    orig_send = remote.send
    seen_priorities = {}

    def controlled_send(path, caption, progress):
        meta = json.loads(caption[4:])
        if "i" in meta:
            seen_priorities[(meta["u"], meta["i"])] = getattr(progress, "priority", None)
        if meta.get("u") == big_nid and meta.get("i") == 0:
            vol0_started.set()
            assert release_vol0.wait(timeout=3)
        return orig_send(path, caption, progress)

    remote.send = controlled_send
    with vault(tmp_path / "vault.db", remote) as svc:
        big_tid = svc.enqueue_upload(big)
        big_nid = svc.transfer(big_tid).node_id
        result = {}

        def runner():
            result["statuses"] = svc.run_ready()

        worker = threading.Thread(target=runner)
        worker.start()
        try:
            assert vol0_started.wait(timeout=2)
            small_tid = svc.enqueue_upload(small)
            small_nid = svc.transfer(small_tid).node_id
            # O arquivo pequeno conclui enquanto o volume 0 do grande ainda está em andamento!
            deadline = time.monotonic() + 3
            while svc.transfer(small_tid).state != "done" and time.monotonic() < deadline:
                time.sleep(0.01)
            assert svc.transfer(small_tid).state == "done"
            assert svc.transfer(big_tid).state == "running"
            assert seen_priorities[(small_nid, 0)] > seen_priorities[(big_nid, 0)]
        finally:
            release_vol0.set()
            worker.join(timeout=3)

        assert svc.transfer(big_tid).state == "done"
        assert volume_indices(sent).count((big_nid, 0)) == 1

        dest_big = tmp_path / "out_big.bin"
        dest_small = tmp_path / "out_small.jpg"
        svc.enqueue_download(big_nid, dest_big)
        svc.enqueue_download(small_nid, dest_small)
        svc.run_ready()
        assert dest_big.read_bytes() == big.read_bytes()
        assert dest_small.read_bytes() == small.read_bytes()


def test_small_download_runs_immediately_via_fast_lane_without_waiting_for_volume(tmp_path, remote):
    _, downloaded = tracked_transport(remote)
    big = make_source(tmp_path, "grande.bin", b"B" * 28)
    small = make_source(tmp_path, "pequeno.bin", b"123")

    with vault(tmp_path / "vault.db", remote) as svc:
        t_big_up = svc.enqueue_upload(big)
        t_small_up = svc.enqueue_upload(small)
        svc.run_ready()
        big_nid = svc.transfer(t_big_up).node_id
        small_nid = svc.transfer(t_small_up).node_id

        dest_big = tmp_path / "dl_big.bin"
        dest_small = tmp_path / "dl_small.bin"
        dl_big = svc.enqueue_download(big_nid, dest_big)

        vol0_started = threading.Event()
        release_vol0 = threading.Event()
        orig_down = remote.download
        seen_priorities = {}

        def controlled_down(ref, caption, dest, progress):
            cap = json.loads(caption[4:])
            seen_priorities[(cap["u"], cap["i"])] = getattr(progress, "priority", None)
            if cap.get("u") == big_nid and cap.get("i") == 0:
                vol0_started.set()
                assert release_vol0.wait(timeout=3)
            return orig_down(ref, caption, dest, progress)

        remote.download = controlled_down
        worker = threading.Thread(target=svc.run_ready)
        worker.start()
        try:
            assert vol0_started.wait(timeout=2)
            dl_small = svc.enqueue_download(small_nid, dest_small)
            deadline = time.monotonic() + 3
            while svc.transfer(dl_small).state != "done" and time.monotonic() < deadline:
                time.sleep(0.01)
            assert svc.transfer(dl_small).state == "done"
            assert svc.transfer(dl_big).state == "running"
            assert seen_priorities[(small_nid, 0)] > seen_priorities[(big_nid, 0)]
        finally:
            release_vol0.set()
            worker.join(timeout=3)

        assert svc.transfer(dl_big).state == "done"
        assert volume_indices(downloaded).count((big_nid, 0)) == 1
        assert dest_big.read_bytes() == big.read_bytes()
        assert dest_small.read_bytes() == small.read_bytes()


def test_multivolume_preemption_fallback_preserves_confirmed_volumes(tmp_path, remote):
    sent, _ = tracked_transport(remote)
    big = make_source(tmp_path, "filme.bin", b"A" * 35)  # 5 volumes de 7 bytes
    medium = make_source(tmp_path, "clip.bin", b"M" * 14)  # 2 volumes (> fast_limit): usa fallback

    with vault(tmp_path / "vault.db", remote) as svc:
        big_tid = svc.enqueue_upload(big)
        big_nid = svc.transfer(big_tid).node_id
        holder = {}
        first_seen = threading.Event()

        def on_send(doc):
            cap = json.loads(doc.caption[4:])
            if cap.get("u") == big_nid and cap.get("i") == 0 and not first_seen.is_set():
                first_seen.set()
                holder["tid"] = svc.enqueue_upload(medium)

        remote.on_send = on_send
        svc.run_ready()
        remote.on_send = None

        med_tid = holder["tid"]
        med_nid = svc.transfer(med_tid).node_id
        assert svc.transfer(big_tid).state == "done"
        assert svc.transfer(med_tid).state == "done"

        events = svc.events()
        assert any(
            e.id == big_tid and e.state == "paused" and e.pause_reason == "auto" for e in events
        )
        assert any(e.id == big_tid and e.state == "running" and e.auto_resumed for e in events)
        assert volume_indices(sent) == [
            (big_nid, 0),
            (med_nid, 0),
            (med_nid, 1),
            (big_nid, 1),
            (big_nid, 2),
            (big_nid, 3),
            (big_nid, 4),
        ]


def test_manual_pause_is_never_auto_resumed_and_overrides_auto_pause(tmp_path, remote):
    manual_src = make_source(tmp_path, "manual.bin", b"M" * 5)
    other_src = make_source(tmp_path, "outro.bin", b"O" * 5)
    big_src = make_source(tmp_path, "grande.bin", b"G" * 35)
    med_src = make_source(tmp_path, "medio.bin", b"N" * 14)

    with vault(tmp_path / "vault.db", remote) as svc:
        t_manual = svc.enqueue_upload(manual_src)
        svc.pause(t_manual)
        assert svc.transfer(t_manual).pause_reason == "user"
        t_other = svc.enqueue_upload(other_src)
        svc.run_ready()
        assert svc.transfer(t_other).state == "done"
        assert svc.transfer(t_manual).state == "paused"
        assert svc.transfer(t_manual).pause_reason == "user"

        # Auto-pausada convertida em pausa manual não retoma sozinha após o item prioritário.
        t_big = svc.enqueue_upload(big_src)
        big_nid = svc.transfer(t_big).node_id
        extra = {}

        def on_send(doc):
            cap = json.loads(doc.caption[4:])
            if cap.get("u") == big_nid and cap.get("i") == 0 and "tid" not in extra:
                extra["tid"] = svc.enqueue_upload(med_src)

        remote.on_send = on_send
        stop = {"flag": False}

        def stop_after_med():
            if "tid" in extra and svc.transfer(extra["tid"]).state == "done":
                stop["flag"] = True
            return stop["flag"]

        svc.run_ready(stop_after_med)
        remote.on_send = None
        assert svc.transfer(t_big).state == "paused"
        assert svc.transfer(t_big).pause_reason == "auto"

        svc.pause(t_big)
        assert svc.transfer(t_big).pause_reason == "user"
        svc.run_ready()
        assert svc.transfer(t_big).state == "paused"
        assert svc.transfer(t_big).pause_reason == "user"


def test_uncertain_publication_is_not_interrupted_and_reconciles(tmp_path, remote):
    big = make_source(tmp_path, "grande.bin", b"U" * 28)
    small = make_source(tmp_path, "pequeno.bin", b"SS")

    class ControlledTransport(MemoryTransport):
        def send(self, path, caption, progress):
            meta = json.loads(caption[4:])
            if meta.get("t") == "vol" or meta.get("i") == 0:
                progress.before_publish()
                if meta.get("i") == 0 and meta.get("u") == big_nid:
                    nonlocal small_tid
                    small_tid = svc.enqueue_upload(small)
            return super().send(path, caption, progress)

    transport = ControlledTransport()
    db = tmp_path / "vault.db"
    small_tid = None
    with vault(db, transport) as svc:
        big_tid = svc.enqueue_upload(big)
        big_nid = svc.transfer(big_tid).node_id
        transport.accept_then_fail = True
        svc.run_ready()
        # Volume 0 ficou em confirmação pendente (`flight:` ativo): não foi preemptado.
        assert svc.transfer(big_tid).state == "retry"
        assert svc.transfer(big_tid).error == "send_unconfirmed"
        assert small_tid is not None
        assert svc.transfer(small_tid).state == "done"

        svc.resume(big_tid)
        svc.run_ready()
        assert svc.transfer(big_tid).state == "done"
        big_vols = [
            json.loads(d.caption[4:])["i"]
            for d in transport.volumes()
            if json.loads(d.caption[4:])["u"] == big_nid
        ]
        assert sorted(big_vols) == [0, 1, 2, 3]


def test_starvation_protection_promotes_deferred_large_transfer(tmp_path, remote):
    sent, _ = tracked_transport(remote)
    big = make_source(tmp_path, "enorme.bin", b"E" * 49)  # 7 volumes de 7 bytes

    with vault(tmp_path / "vault.db", remote) as svc:
        big_tid = svc.enqueue_upload(big)
        big_nid = svc.transfer(big_tid).node_id
        med_nids = []
        med_tids = []

        def on_send(doc):
            cap = json.loads(doc.caption[4:])
            if cap.get("u") == big_nid and cap.get("i") == 0 and not med_tids:
                for idx in range(MAX_DEFERRALS + 2):
                    tid = svc.enqueue_upload(make_source(tmp_path, f"m{idx}.bin", b"ab" * 7))
                    med_tids.append(tid)
                    med_nids.append(svc.transfer(tid).node_id)

        remote.on_send = on_send
        svc.run_ready()
        remote.on_send = None

        assert svc.transfer(big_tid).state == "done"
        assert all(svc.transfer(tid).state == "done" for tid in med_tids)
        order = volume_indices(sent)
        # Após MAX_DEFERRALS passarem na frente, o arquivo grande avança antes dos demais.
        big_vol1_pos = order.index((big_nid, 1))
        med_before = {u for u, _ in order[:big_vol1_pos] if u in med_nids}
        med_after = {u for u, _ in order[big_vol1_pos + 1 :] if u in med_nids}
        assert len(med_before) == MAX_DEFERRALS
        assert len(med_after) == 2


def test_manual_prioritize_preempts_in_smart_and_fifo_modes(tmp_path, remote):
    sent, _ = tracked_transport(remote)
    first = make_source(tmp_path, "primeiro.bin", b"1" * 28)
    second = make_source(tmp_path, "segundo.bin", b"2" * 21)

    with VaultService(
        tmp_path / "vault.db",
        remote,
        Config(remote.chat_id, "teste", volume_size=7, queue_mode="fifo"),
    ) as svc:
        t1 = svc.enqueue_upload(first)
        n1 = svc.transfer(t1).node_id
        t2 = svc.enqueue_upload(second)
        n2 = svc.transfer(t2).node_id

        triggered = threading.Event()

        def on_send(doc):
            cap = json.loads(doc.caption[4:])
            if cap.get("u") == n1 and cap.get("i") == 0 and not triggered.is_set():
                triggered.set()
                svc.prioritize(t2)

        remote.on_send = on_send
        svc.run_ready()
        remote.on_send = None

        assert svc.transfer(t1).state == "done"
        assert svc.transfer(t2).state == "done"
        order = volume_indices(sent)
        assert order.index((n2, 0)) < order.index((n1, 1))
        assert order.index((n2, 2)) < order.index((n1, 1))


def test_restart_during_auto_pause_resumes_from_saved_checkpoint(tmp_path, remote):
    sent, _ = tracked_transport(remote)
    big = make_source(tmp_path, "filme.bin", b"R" * 35)
    med = make_source(tmp_path, "medio.bin", b"M" * 14)
    db = tmp_path / "vault.db"

    with vault(db, remote) as svc:
        big_tid = svc.enqueue_upload(big)
        big_nid = svc.transfer(big_tid).node_id
        holder = {}

        def on_send(doc):
            cap = json.loads(doc.caption[4:])
            if cap.get("u") == big_nid and cap.get("i") == 0 and "tid" not in holder:
                holder["tid"] = svc.enqueue_upload(med)

        remote.on_send = on_send

        def stop_when_auto_paused():
            return svc.transfer(big_tid).state == "paused"

        svc.run_ready(stop_when_auto_paused)
        remote.on_send = None
        paused = svc.transfer(big_tid)
        assert (paused.state, paused.pause_reason, paused.volumes_done) == ("paused", "auto", 1)

    sent_before_restart = len(volume_indices(sent))
    assert sent_before_restart == 1

    with vault(db, remote) as svc:
        reloaded = svc.transfer(big_tid)
        assert (reloaded.state, reloaded.pause_reason, reloaded.volumes_done) == (
            "paused",
            "auto",
            1,
        )
        svc.run_ready()
        assert svc.transfer(big_tid).state == "done"
        assert svc.transfer(holder["tid"]).state == "done"
        # Volume 0 não foi reenviado após reiniciar.
        assert volume_indices(sent).count((big_nid, 0)) == 1


def test_fifo_mode_completes_large_transfer_before_small_one(tmp_path, remote):
    sent, _ = tracked_transport(remote)
    big = make_source(tmp_path, "grande.bin", b"F" * 28)
    small = make_source(tmp_path, "pequeno.bin", b"p")

    with VaultService(
        tmp_path / "vault.db",
        remote,
        Config(remote.chat_id, "teste", volume_size=7, queue_mode="fifo"),
    ) as svc:
        t_big = svc.enqueue_upload(big)
        n_big = svc.transfer(t_big).node_id
        holder = {}

        def on_send(doc):
            cap = json.loads(doc.caption[4:])
            if cap.get("u") == n_big and cap.get("i") == 0 and "tid" not in holder:
                holder["tid"] = svc.enqueue_upload(small)

        remote.on_send = on_send
        svc.run_ready()
        remote.on_send = None
        n_small = svc.transfer(holder["tid"]).node_id

        assert volume_indices(sent) == [
            (n_big, 0),
            (n_big, 1),
            (n_big, 2),
            (n_big, 3),
            (n_small, 0),
        ]


def test_cancel_auto_paused_transfer_and_cancel_during_preemption(tmp_path, remote):
    big = make_source(tmp_path, "grande.bin", b"C" * 28)
    small = make_source(tmp_path, "pequeno.bin", b"sm")

    with vault(tmp_path / "vault.db", remote) as svc:
        big_tid = svc.enqueue_upload(big)
        big_nid = svc.transfer(big_tid).node_id
        holder = {}

        def on_send(doc):
            cap = json.loads(doc.caption[4:])
            if cap.get("u") == big_nid and cap.get("i") == 0 and "tid" not in holder:
                holder["tid"] = svc.enqueue_upload(small)
                svc.cancel(big_tid)

        remote.on_send = on_send
        svc.run_ready()
        remote.on_send = None
        assert svc.transfer(big_tid).state == "cancelled"
        assert svc.transfer(holder["tid"]).state == "done"

        # Auto-pausado cancelado antes de retomar também fica cancelado sem afetar os outros.
        big2 = svc.enqueue_upload(make_source(tmp_path, "grande2.bin", b"D" * 35))
        big2_nid = svc.transfer(big2).node_id
        holder2 = {}

        def on_send2(doc):
            cap = json.loads(doc.caption[4:])
            if cap.get("u") == big2_nid and cap.get("i") == 0 and "tid" not in holder2:
                holder2["tid"] = svc.enqueue_upload(make_source(tmp_path, "med2.bin", b"xy" * 7))

        remote.on_send = on_send2
        svc.run_ready(lambda: svc.transfer(big2).state == "paused")
        remote.on_send = None
        assert svc.transfer(big2).pause_reason == "auto"
        svc.cancel(big2)
        svc.run_ready()
        assert svc.transfer(big2).state == "cancelled"
        assert svc.transfer(holder2["tid"]).state == "done"


def test_migration_to_v6_marks_existing_paused_transfers_as_manual(tmp_path):
    db = tmp_path / "v5.db"
    con = sqlite3.connect(db)
    for script in MIGRATIONS[:5]:
        con.executescript(script)
    con.execute("PRAGMA user_version=5")
    nid = "a" * 32
    con.execute(
        "INSERT INTO node(id,parent_id,kind,name,name_key,size,state,created_at,modified_at) "
        "VALUES(?,NULL,'file','x.bin','x.bin',10,'uploading',1,1)",
        (nid,),
    )
    con.execute(
        "INSERT INTO transfer(node_id,direction,state,path,volume_size) VALUES(?,'up','paused','/tmp/x',7)",
        (nid,),
    )
    con.commit()
    con.close()

    with VaultService(db, MemoryTransport(), Config(-100777, "teste")) as svc:
        status = svc.transfer(1)
        assert (status.state, status.pause_reason) == ("paused", "user")


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def until(app, predicate, limit=4):
    end = time.monotonic() + limit
    while not predicate() and time.monotonic() < end:
        app.processEvents()
        QTest.qWait(10)
    assert predicate()


def test_ui_shows_auto_pause_auto_resume_prioritize_and_queue_mode_setting(app, tmp_path):
    page = TransferPage()
    drawer = TransferDrawer()
    settings_ini = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    settings_page = SettingsPage(settings_ini)
    emitted = []
    page.command.connect(lambda cmd, ids: emitted.append(("page", cmd, ids)))
    drawer.command.connect(lambda cmd, ids: emitted.append(("drawer", cmd, ids)))

    try:
        auto_paused = TransferStatus(
            id=1,
            node_id="n1",
            direction="up",
            state="paused",
            bytes_done=7,
            total=28,
            current_speed=0.0,
            average_speed=0.0,
            eta=None,
            error=None,
            next_retry_at=0.0,
            name="filme.mkv",
            volumes_done=1,
            total_volumes=4,
            pause_reason="auto",
        )
        resumed = TransferStatus(
            id=2,
            node_id="n2",
            direction="up",
            state="running",
            bytes_done=7,
            total=28,
            current_speed=0.0,
            average_speed=0.0,
            eta=None,
            error=None,
            next_retry_at=0.0,
            name="serie.mkv",
            volumes_done=1,
            total_volumes=4,
            stage="resuming_auto",
            stage_detail="Retomada automaticamente",
            stage_determinate=False,
            auto_resumed=True,
        )
        queued = _status(3, "queued")
        progress = _progress(auto_paused, resumed, queued)
        page.update_progress(progress)
        drawer.update_progress(progress)

        states_by_id = {
            page.model.rows[r].id: page.model.index(r, 2).data()
            for r in range(len(page.model.rows))
        }
        assert states_by_id[1] == "Pausada automaticamente"
        assert states_by_id[2] == "Retomada automaticamente"
        assert "1 pausada automaticamente" in page.summary.text()

        row_auto = drawer._rows[1]
        assert row_auto.stage.text() == "Pausada automaticamente"
        assert row_auto.prioritize_button.isEnabled()
        assert row_auto.pause_button.isEnabled()
        row_auto.prioritize_button.click()
        assert emitted[-1] == ("drawer", "prioritize", (1,))

        idx_auto = next(i for i, s in enumerate(page.model.rows) if s.id == 1)
        page.table.selectionModel().select(
            page.model.index(idx_auto, 0),
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )
        assert page.prioritize_button.isEnabled()
        page.prioritize_button.click()
        assert emitted[-1] == ("page", "prioritize", (1,))

        # Configuração padrão = smart, alternável para fifo e persistida em QSettings.
        assert queue_mode_preference(settings_ini) == "smart"
        assert settings_page.queue_mode.currentData() == "smart"
        modes = []
        settings_page.queue_mode_changed.connect(modes.append)
        settings_page.queue_mode.setCurrentIndex(1)
        assert modes == ["fifo"]
        assert queue_mode_preference(settings_ini) == "fifo"
    finally:
        page.close()
        drawer.close()
        settings_page.close()


def test_window_auto_resumes_auto_paused_transfer_on_restart(app, tmp_path):
    transport = MemoryTransport()
    db = tmp_path / "ui.db"
    src = make_source(tmp_path, "grande.bin", b"W" * 28)
    with vault(db, transport) as svc:
        tid = svc.enqueue_upload(src)
        with svc._catalog.transaction() as c:
            c.execute("UPDATE transfer SET state='paused',pause_reason='auto' WHERE id=?", (tid,))

    @contextmanager
    def factory(concurrency, _report):
        with VaultService(db, transport, Config(-100777, "teste", volume_size=7)) as svc:
            yield svc

    controller = DesktopController(factory)
    settings = QSettings(str(tmp_path / "win.ini"), QSettings.Format.IniFormat)
    window = VaultWindow(controller, settings)
    closed = []
    controller.closed.connect(lambda: closed.append(True))
    try:
        controller.connect_session(1, queue_mode_preference(settings))
        until(app, lambda: controller.ready)
        until(
            app,
            lambda: any(s.id == tid and s.state == "done" for s in window.transfers.model.all_rows),
        )
    finally:
        window.close()
        until(app, lambda: not window.isVisible())
        until(app, lambda: bool(closed))


def test_tdlib_multiplexes_concurrent_uploads_with_native_priority(tmp_path):
    from vaultgram.core.contracts import TransferControl
    from vaultgram.poc.tdlib_poc import Td
    from vaultgram.transport.tdlib import TdlibTransport, VaultTestPolicy

    chat_id = -1001234
    big_path = make_source(tmp_path, "big.vol", b"A" * 10)
    small_path = make_source(tmp_path, "small.vol", b"XYZ")
    big_cap = 'VG1 {"v":1,"u":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","i":0,"n":2,"h":"abc"}'
    small_cap = 'VG1 {"v":1,"u":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","i":0,"n":1,"h":"def"}'

    class MultiplexBackend:
        def __init__(self):
            self.lock = threading.Lock()
            self.queue = []
            self.preuploads = {}
            self.big_started = threading.Event()
            self.small_done = threading.Event()
            self.priorities = {}

        def td_execute(self, _raw):
            return None

        def td_create_client_id(self):
            return 1

        def td_send(self, _cid, raw):
            req = json.loads(raw)
            kind, extra = req["@type"], req["@extra"]
            with self.lock:
                if kind == "preliminaryUploadFile":
                    fid = 100 if req["file"]["path"] == str(big_path) else 200
                    self.priorities[fid] = req["priority"]
                    self.preuploads[fid] = req["file"]["path"]
                    self.queue.append(
                        {
                            "@type": "file",
                            "@extra": extra,
                            "id": fid,
                            "remote": {"uploaded_size": 0},
                        }
                    )
                    if fid == 200:
                        self.queue.append(
                            {
                                "@type": "updateFile",
                                "file": {
                                    "id": 200,
                                    "remote": {"uploaded_size": 3, "is_uploading_completed": True},
                                },
                            }
                        )
                    else:
                        self.big_started.set()
                elif kind == "sendMessage":
                    fid = req["input_message_content"]["document"]["document"]["id"]
                    cap = req["input_message_content"]["caption"]["text"]
                    size = 10 if fid == 100 else 3
                    mid = 1001 if fid == 100 else 2001
                    self.queue.append(
                        {
                            "@type": "message",
                            "@extra": extra,
                            "id": mid,
                            "chat_id": chat_id,
                            "content": {
                                "@type": "messageDocument",
                                "caption": {"text": cap},
                                "document": {
                                    "document": {
                                        "@type": "file",
                                        "id": fid,
                                        "size": size,
                                        "remote": {
                                            "unique_id": f"u{mid}",
                                            "is_uploading_completed": True,
                                        },
                                    }
                                },
                            },
                        }
                    )
                    if fid == 200:
                        self.small_done.set()

        def td_receive(self, timeout):
            with self.lock:
                if self.queue:
                    return json.dumps(self.queue.pop(0)).encode()
            time.sleep(min(timeout, 0.01))
            return None

    backend = MultiplexBackend()
    td = Td(backend=backend, policy=VaultTestPolicy(chat_id))
    td.retain_file_events = False
    adapter = TdlibTransport(td, chat_id)

    def complete_big():
        assert backend.big_started.wait(timeout=2)
        assert backend.small_done.wait(timeout=2)
        with backend.lock:
            backend.queue.append(
                {
                    "@type": "updateFile",
                    "file": {
                        "id": 100,
                        "remote": {"uploaded_size": 10, "is_uploading_completed": True},
                    },
                }
            )

    finisher = threading.Thread(target=complete_big)
    finisher.start()
    big_doc = {}

    def run_big():
        big_doc["doc"] = adapter.send(
            big_path, big_cap, TransferControl(lambda *_: None, lambda: None, priority=8)
        )

    t_big = threading.Thread(target=run_big)
    t_big.start()
    try:
        assert backend.big_started.wait(timeout=2)
        small_doc = adapter.send(
            small_path, small_cap, TransferControl(lambda *_: None, lambda: None, priority=24)
        )
        assert small_doc.ref.message_id == 2001
        t_big.join(timeout=3)
        finisher.join(timeout=3)
        assert big_doc["doc"].ref.message_id == 1001
        assert backend.priorities == {100: 8, 200: 24}
    finally:
        t_big.join(timeout=1)
        finisher.join(timeout=1)
