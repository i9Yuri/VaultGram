"""Timestamps originais do arquivo, separados das datas do VaultGram."""

import json
import os
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication

from test_core_storage import MemoryTransport, vault, write_source
from vaultgram.core import fsmeta
from vaultgram.core.catalog import MIGRATIONS, RECORD_FIELDS, Catalog
from vaultgram.core.contracts import Change
from vaultgram.ui.models import SORT, FileModel, date_text
from vaultgram.ui.pages import DetailsPanel

MTIME = 1_600_000_000_123_456_789
BTIME = 1_500_000_000_987_654_321


@pytest.fixture
def remote():
    return MemoryTransport()


@pytest.fixture
def source(tmp_path):
    path = write_source(tmp_path)
    os.utime(path, ns=(MTIME + 5, MTIME))
    return path


@pytest.fixture
def birth(monkeypatch):
    monkeypatch.setattr(fsmeta, "birth_time_ns", lambda _path: BTIME)


def upload(svc, source, parent=None):
    tid = svc.enqueue_upload(source, parent)
    svc.run_ready()
    assert svc.transfer(tid).state == "done"
    return svc.transfer(tid).node_id


def test_capture_original_times_with_full_precision(tmp_path, remote, source, birth):
    with vault(tmp_path / "v.db", remote) as svc:
        tid = svc.enqueue_upload(source)
        queued = svc.get(svc.transfer(tid).node_id)
        # Capturados no enfileiramento, antes de qualquer processamento.
        assert (queued.source_created_at, queued.source_modified_at) == (BTIME, MTIME)
        svc.run_ready()
        node = svc.get(queued.id)
        assert (node.source_created_at, node.source_modified_at) == (BTIME, MTIME)
        assert node.created_at > MTIME and node.modified_at >= node.created_at


def test_real_birth_time_is_an_int_or_unavailable(tmp_path):
    path = tmp_path / "x"
    path.write_text("x")
    assert fsmeta.birth_time_ns(path) is None or fsmeta.birth_time_ns(path) > 0
    assert fsmeta.birth_time_ns(tmp_path / "ausente") is None


def test_absent_creation_time_stays_unavailable_everywhere(tmp_path, remote, source, monkeypatch):
    monkeypatch.setattr(fsmeta, "birth_time_ns", lambda _path: None)
    with vault(tmp_path / "v.db", remote) as svc:
        node_id = upload(svc, source)
        node = svc.get(node_id)
        assert (node.source_created_at, node.source_modified_at) == (None, MTIME)
        manifest = svc._catalog.require(svc._catalog._db, node_id)["manifest"]
        assert '"src_created_ns":null' in manifest
        svc.snapshot()
    with vault(tmp_path / "r.db", remote) as svc:
        svc.recover()
        node = svc.get(node_id)
        assert (node.source_created_at, node.source_modified_at) == (None, MTIME)


def test_original_times_survive_restart(tmp_path, remote, source, birth):
    db = tmp_path / "v.db"
    with vault(db, remote) as svc:
        node_id = upload(svc, source)
    with vault(db, remote) as svc:
        node = svc.get(node_id)
        assert (node.source_created_at, node.source_modified_at) == (BTIME, MTIME)


def test_retry_and_reopen_do_not_recapture(tmp_path, remote, source, birth, monkeypatch):
    db = tmp_path / "v.db"
    with vault(db, remote) as svc:
        tid = svc.enqueue_upload(source)
        node_id = svc.transfer(tid).node_id
        remote.accept_then_fail = True
        svc.run_ready()
        assert svc.transfer(tid).state == "retry"
    # Os metadados da origem mudam entre as tentativas: vale o que foi capturado.
    monkeypatch.setattr(fsmeta, "birth_time_ns", lambda _path: 1)
    with vault(db, remote) as svc:
        svc.resume(tid)
        svc.run_ready()
        assert svc.transfer(tid).state == "done"
        node = svc.get(node_id)
        assert (node.source_created_at, node.source_modified_at) == (BTIME, MTIME)


def test_rename_move_trash_restore_only_touch_logical_date(tmp_path, remote, source, birth):
    with vault(tmp_path / "v.db", remote) as svc:
        folder = svc.mkdir("Destino")
        node_id = upload(svc, source)
        before = svc.get(node_id)
        stamps = [before.modified_at]
        for change in (
            Change(node_id, "rename", "novo.bin"),
            Change(node_id, "move", folder),
            Change(node_id, "trash"),
            Change(node_id, "restore"),
        ):
            svc.change([change])
            node = svc.get(node_id)
            assert (node.created_at, node.source_created_at, node.source_modified_at) == (
                before.created_at,
                BTIME,
                MTIME,
            )
            assert node.modified_at > stamps[-1]
            stamps.append(node.modified_at)
        assert (node.name, node.parent_id, node.trashed_at) == ("novo.bin", folder, None)


def test_remote_recovery_restores_original_times_without_republishing(
    tmp_path, remote, source, birth
):
    with vault(tmp_path / "a.db", remote) as svc:
        node_id = upload(svc, source)
        svc.change([Change(node_id, "rename", "x.bin"), Change(node_id, "trash")])
        svc.change([Change(node_id, "restore")])
        svc.sync()
        original = svc.get(node_id)
    count = len(remote.data)
    with vault(tmp_path / "b.db", remote) as svc:
        svc.recover()
        node = svc.get(node_id)
        assert (node.source_created_at, node.source_modified_at) == (BTIME, MTIME)
        assert (node.created_at, node.modified_at) == (original.created_at, original.modified_at)
        svc.sync()
    assert len(remote.data) == count


def test_snapshot_recovery_keeps_original_times(tmp_path, remote, source, birth):
    with vault(tmp_path / "a.db", remote) as svc:
        node_id = upload(svc, source)
        svc.snapshot()
    with vault(tmp_path / "b.db", remote) as svc:
        svc.recover()
        node = svc.get(node_id)
        assert (node.source_created_at, node.source_modified_at) == (BTIME, MTIME)


def test_old_journal_record_inherits_times_from_manifest_and_is_not_rewritten(
    tmp_path, remote, source, birth
):
    with vault(tmp_path / "a.db", remote) as svc:
        node_id = upload(svc, source)
        row = svc._catalog.require(svc._catalog._db, node_id)
        record = {key: row[key] for key in RECORD_FIELDS}
    legacy = {k: v for k, v in record.items() if not k.startswith("source_")}
    with vault(tmp_path / "b.db", remote) as svc, svc._catalog.transaction() as db:
        svc._remote._apply(db, [legacy], [])
    assert "source_created_at" not in legacy  # o registro do journal permanece intacto
    with vault(tmp_path / "b.db", remote) as svc:
        node = svc.get(node_id)
        assert (node.source_created_at, node.source_modified_at) == (BTIME, MTIME)


def test_legacy_record_without_manifest_times_stays_unknown(tmp_path, remote, source, birth):
    with vault(tmp_path / "a.db", remote) as svc:
        node_id = upload(svc, source)
        row = svc._catalog.require(svc._catalog._db, node_id)
        record = {key: row[key] for key in RECORD_FIELDS}
    manifest = json.loads(record["manifest"])
    manifest.pop("src_created_ns")
    manifest.pop("src_modified_ns")
    record["manifest"] = json.dumps(manifest)
    for key in ("source_created_at", "source_modified_at"):
        record.pop(key)
    with vault(tmp_path / "b.db", remote) as svc, svc._catalog.transaction() as db:
        svc._remote._apply(db, [record], [])
    with vault(tmp_path / "b.db", remote) as svc:
        node = svc.get(node_id)
        assert (node.source_created_at, node.source_modified_at) == (None, None)


def test_migration_keeps_old_records_and_invents_nothing(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    for index in range(3):
        con.executescript(MIGRATIONS[index])
    con.execute("PRAGMA user_version=3")
    con.execute(
        "INSERT INTO node(id,parent_id,kind,name,name_key,size,state,created_at,modified_at) "
        "VALUES('a'||hex(randomblob(15)),NULL,'file','velho.txt','velho.txt',3,'ready',111,222)"
    )
    con.commit()
    con.close()
    for _ in range(2):  # idempotente
        with Catalog(db) as catalog:
            (node,) = catalog.list()
            assert (node.created_at, node.modified_at) == (111, 222)
            assert (node.source_created_at, node.source_modified_at) == (None, None)
            with catalog.transaction() as c:
                assert c.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
                assert c.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0
    with Catalog(db) as catalog:
        catalog.change([Change(node.id, "rename", "renomeado.txt")])
        assert catalog.get(node.id).source_modified_at is None


def test_download_restores_modified_time_but_not_creation(tmp_path, remote, source, birth):
    dest = tmp_path / "baixado.bin"
    with vault(tmp_path / "v.db", remote) as svc:
        node_id = upload(svc, source)
        svc.enqueue_download(node_id, dest)
        svc.run_ready()
    assert dest.read_bytes() == source.read_bytes()
    assert dest.stat().st_mtime_ns == MTIME
    assert not list(tmp_path.glob(".vaultgram-*.part"))
    # O Linux não tem API para gravar birth time: o download não simula a criação.
    assert not hasattr(os, "setbirthtime")


def test_download_of_legacy_file_does_not_invent_modified_time(tmp_path, remote, source):
    dest = tmp_path / "baixado.bin"
    with vault(tmp_path / "v.db", remote) as svc:
        node_id = upload(svc, source)
        with svc._catalog.transaction() as db:
            db.execute("UPDATE node SET source_modified_at=NULL WHERE id=?", (node_id,))
        svc.enqueue_download(node_id, dest)
        svc.run_ready()
    assert dest.read_bytes() == source.read_bytes()
    assert dest.stat().st_mtime_ns > MTIME


def test_timestamp_restore_failure_does_not_invalidate_download(
    tmp_path, remote, source, birth, monkeypatch
):
    dest = tmp_path / "baixado.bin"
    with vault(tmp_path / "v.db", remote) as svc:
        node_id = upload(svc, source)
        down = svc.enqueue_download(node_id, dest)

        def denied(*_args, **_kwargs):
            raise PermissionError

        monkeypatch.setattr(os, "utime", denied)
        svc.run_ready()
        assert svc.transfer(down).state == "done"
    assert dest.read_bytes() == source.read_bytes()


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def test_list_and_details_show_original_and_vaultgram_dates(app, tmp_path, remote, source, birth):
    with vault(tmp_path / "v.db", remote) as svc:
        folder = svc.mkdir("Pasta")
        upload(svc, source, folder)
        legacy_src = tmp_path / "legado.bin"
        legacy_src.write_bytes(b"1234")
        legacy = upload(svc, legacy_src, folder)
        with svc._catalog.transaction() as db:
            db.execute(
                "UPDATE node SET source_created_at=NULL,source_modified_at=NULL WHERE id=?",
                (legacy,),
            )
        nodes = {node.name: node for node in [*svc.list(folder), *svc.list()]}
    model = FileModel()
    model.replace(nodes.values())
    rows = {node.name: row for row, node in enumerate(model.nodes)}
    sort = 3
    display = {name: model.index(row, sort).data() for name, row in rows.items()}
    keys = {name: model.index(row, sort).data(role=SORT) for name, row in rows.items()}
    assert display["original.bin"] == date_text(MTIME)
    assert keys["original.bin"] == MTIME
    assert display["legado.bin"] == "Desconhecida" and keys["legado.bin"] == -1
    assert keys["Pasta"] == nodes["Pasta"].modified_at  # pasta usa a alteração lógica
    assert keys["legado.bin"] < keys["original.bin"] < keys["Pasta"]

    panel = DetailsPanel()
    panel.show_node(nodes["original.bin"], [nodes["Pasta"]], (4, False))
    shown = {key: value.text() for key, (_t, value) in panel.fields.items() if key != "sha"}
    assert not panel.groups["group_original"].isHidden()
    assert shown["source_created"] != shown["added"] != shown["source_modified"]
    assert shown["source_created"] == date_text(BTIME)
    assert shown["source_modified"] == date_text(MTIME)
    panel.show_node(nodes["legado.bin"], [nodes["Pasta"]], (4, False))
    assert panel.fields["source_created"][1].text() == "Indisponível"
    assert panel.fields["source_modified"][1].text() == "Desconhecido"
    panel.show_node(nodes["Pasta"], [], (None, False))
    assert panel.groups["group_original"].isHidden()
    assert panel.fields["source_modified"][1].isHidden()
    assert not panel.fields["added"][1].isHidden() and not panel.fields["changed"][1].isHidden()
