"""Download recursivo de pastas, preservando hierarquia, segurança e persistência."""

import os
import time
from contextlib import contextmanager

import pytest
from PySide6.QtCore import QItemSelectionModel, QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog

from test_core_storage import MemoryTransport, vault
from vaultgram.core.contracts import Change, Config, VaultError
from vaultgram.core.service import VaultService
from vaultgram.ui.controller import DesktopController
from vaultgram.ui.window import VaultWindow

MTIME_A = 1_610_000_000_111_222_333
MTIME_B = 1_620_000_000_444_555_666


@pytest.fixture
def remote():
    return MemoryTransport()


def make_file(path, data: bytes, mtime_ns: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def upload_file(svc, path, parent=None):
    tid = svc.enqueue_upload(path, parent)
    svc.run_ready()
    assert svc.transfer(tid).state == "done"
    return svc.transfer(tid).node_id


def test_tree_download_deep_hierarchy_empty_folders_timestamps_and_integrity(tmp_path, remote):
    src_root = tmp_path / "src"
    f1 = make_file(src_root / "top.txt", b"conteudo topo", MTIME_A)
    f2 = make_file(src_root / "sub" / "deep" / "movie.bin", b"0123456789abcdefghij", MTIME_B)
    (src_root / "vazia").mkdir(parents=True)
    (src_root / "sub" / "vazia_interna").mkdir(parents=True)

    with vault(tmp_path / "vault.db", remote) as svc:
        root_id = svc.mkdir("Projeto")
        sub_id = svc.mkdir("sub", root_id)
        deep_id = svc.mkdir("deep", sub_id)
        svc.mkdir("vazia", root_id)
        svc.mkdir("vazia_interna", sub_id)
        trashed_dir = svc.mkdir("lixo_dir", root_id)
        top_id = upload_file(svc, f1, root_id)
        deep_file_id = upload_file(svc, f2, deep_id)
        trashed_file_id = upload_file(svc, make_file(src_root / "del.txt", b"x", MTIME_A), root_id)
        hidden_child_id = upload_file(
            svc, make_file(src_root / "hidden.txt", b"y", MTIME_A), trashed_dir
        )
        svc.change([Change(trashed_dir, "trash"), Change(trashed_file_id, "trash")])

        dest_dir = tmp_path / "dest"
        dest_dir.mkdir()
        tids = svc.enqueue_tree_download([root_id, trashed_file_id, hidden_child_id], dest_dir)
        assert len(tids) == 2
        svc.run_ready()
        assert all(svc.transfer(tid).state == "done" for tid in tids)
        assert svc.get(top_id).opened_at is not None
        assert svc.get(deep_file_id).opened_at is not None

    out = dest_dir / "Projeto"
    assert (out / "vazia").is_dir()
    assert (out / "sub" / "vazia_interna").is_dir()
    assert not (out / "lixo_dir").exists()
    assert not (out / "del.txt").exists()
    assert not (dest_dir / "hidden.txt").exists()
    assert (out / "top.txt").read_bytes() == f1.read_bytes()
    assert (out / "top.txt").stat().st_mtime_ns == MTIME_A
    assert (out / "sub" / "deep" / "movie.bin").read_bytes() == f2.read_bytes()
    assert (out / "sub" / "deep" / "movie.bin").stat().st_mtime_ns == MTIME_B
    assert not list(dest_dir.rglob("*.zip"))


def test_tree_download_mixed_selection_deduplicates_descendants(tmp_path, remote):
    src = tmp_path / "src"
    f_inside = make_file(src / "a.bin", b"inside-folder", MTIME_A)
    f_outside = make_file(src / "b.bin", b"outside-folder", MTIME_B)

    with vault(tmp_path / "vault.db", remote) as svc:
        folder = svc.mkdir("Pasta")
        sub = svc.mkdir("Sub", folder)
        inside_id = upload_file(svc, f_inside, sub)
        outside_id = upload_file(svc, f_outside)

        dest = tmp_path / "dest"
        dest.mkdir()
        tids = svc.enqueue_tree_download([folder, sub, inside_id, outside_id, folder], dest)
        assert len(tids) == 2
        svc.run_ready()
        assert all(svc.transfer(tid).state == "done" for tid in tids)

    assert (dest / "Pasta" / "Sub" / "a.bin").read_bytes() == b"inside-folder"
    assert (dest / "b.bin").read_bytes() == b"outside-folder"
    assert not (dest / "a.bin").exists()


def test_tree_download_only_empty_folders(tmp_path, remote):
    with vault(tmp_path / "vault.db", remote) as svc:
        root = svc.mkdir("Vazia")
        svc.mkdir("SubVazia", root)
        dest = tmp_path / "dest"
        dest.mkdir()
        assert svc.enqueue_tree_download([root], dest) == []
    assert (dest / "Vazia" / "SubVazia").is_dir()


def test_tree_download_conflicts_are_atomic_and_never_overwrite(tmp_path, remote):
    src = tmp_path / "src"
    f1 = make_file(src / "um.txt", b"um", MTIME_A)
    f2 = make_file(src / "dois.txt", b"dois", MTIME_B)

    with vault(tmp_path / "vault.db", remote) as svc:
        folder = svc.mkdir("Album")
        sub = svc.mkdir("Extras", folder)
        upload_file(svc, f1, folder)
        upload_file(svc, f2, sub)
        other_folder = svc.mkdir("Outro")
        dup_file = upload_file(svc, make_file(src / "dup.txt", b"dup", MTIME_A), other_folder)
        dup_sub = svc.mkdir("Extras", other_folder)
        upload_file(svc, make_file(src / "dup2.txt", b"dup2", MTIME_A), dup_sub)

        # 1. Arquivo já existe no destino (não cria Extras nem enfileira nada)
        d1 = tmp_path / "d1"
        (d1 / "Album").mkdir(parents=True)
        (d1 / "Album" / "um.txt").write_bytes(b"original")
        with pytest.raises(VaultError, match="Já existe um arquivo"):
            svc.enqueue_tree_download([folder], d1)
        assert not (d1 / "Album" / "Extras").exists()
        assert (d1 / "Album" / "um.txt").read_bytes() == b"original"
        assert not svc.progress().transfers or all(
            t.direction != "down" for t in svc.progress().transfers
        )

        # 2. Pasta no destino com nome do arquivo
        d2 = tmp_path / "d2"
        (d2 / "Album" / "um.txt").mkdir(parents=True)
        with pytest.raises(VaultError, match="pasta"):
            svc.enqueue_tree_download([folder], d2)
        assert not (d2 / "Album" / "Extras").exists()

        # 3. Arquivo no destino com nome da pasta
        d3 = tmp_path / "d3"
        d3.mkdir()
        (d3 / "Album").write_bytes(b"arquivo")
        with pytest.raises(VaultError, match="arquivo"):
            svc.enqueue_tree_download([folder], d3)

        # 4. Colisão de nomes na mesma seleção (pastas de pais diferentes)
        d4 = tmp_path / "d4"
        d4.mkdir()
        with pytest.raises(VaultError, match="mesmo caminho"):
            svc.enqueue_tree_download([sub, dup_sub], d4)
        assert not (d4 / "Extras").exists()

        # 5. Arquivo solto de busca com mesmo nome da pasta selecionada
        folder_same = svc.mkdir("dup.txt")
        with pytest.raises(VaultError, match="mesmo caminho"):
            svc.enqueue_tree_download([folder_same, dup_file], d4)

        # 6. Destino inexistente ou arquivo
        with pytest.raises(VaultError) as err:
            svc.enqueue_tree_download([folder], tmp_path / "inexistente")
        assert err.value.code == "invalid_destination"


@pytest.mark.parametrize(
    "bad_name",
    ["../fora", "/etc/passwd", "a/b", "..", ".", "a\\b", "x\0y", "   "],
)
def test_tree_download_rejects_malicious_catalog_names(tmp_path, remote, bad_name):
    src = make_file(tmp_path / "src" / "ok.txt", b"seguro", MTIME_A)
    with vault(tmp_path / "vault.db", remote) as svc:
        folder = svc.mkdir("Raiz")
        upload_file(svc, src, folder)
        with svc._catalog.transaction() as db:
            db.execute("UPDATE node SET name=? WHERE parent_id=?", (bad_name, folder))
        dest = tmp_path / "dest"
        dest.mkdir()
        with pytest.raises(VaultError) as err:
            svc.enqueue_tree_download([folder], dest)
        assert err.value.code == "invalid_name"
        assert not (dest / "Raiz").exists()


def test_tree_download_blocks_symlinks_at_enqueue_and_runtime(tmp_path, remote):
    src = make_file(tmp_path / "src" / "dado.bin", b"0123456789abcdef", MTIME_A)
    outside = tmp_path / "fora"
    outside.mkdir()

    with vault(tmp_path / "vault.db", remote) as svc:
        folder = svc.mkdir("Segura")
        sub = svc.mkdir("Sub", folder)
        upload_file(svc, src, sub)

        # Symlink pré-existente dentro do destino é rejeitado no enfileiramento.
        d1 = tmp_path / "d1"
        (d1 / "Segura").mkdir(parents=True)
        os.symlink(outside, d1 / "Segura" / "Sub")
        with pytest.raises(VaultError) as err:
            svc.enqueue_tree_download([folder], d1)
        assert err.value.code == "unsafe_destination"
        assert not list(outside.iterdir())

        # Symlink criado após o enfileiramento é bloqueado na execução.
        d2 = tmp_path / "d2"
        d2.mkdir()
        (tid,) = svc.enqueue_tree_download([folder], d2)
        sub_dir = d2 / "Segura" / "Sub"
        sub_dir.rmdir()
        os.symlink(outside, sub_dir)
        svc.run_ready()
        status = svc.transfer(tid)
        assert (status.state, status.error) == ("failed", "unsafe_destination")
        assert not list(outside.iterdir())


@pytest.mark.parametrize("recursive", [False, True])
def test_download_rejects_replaced_destination_directory(tmp_path, remote, recursive):
    source = make_file(tmp_path / "src" / "input", b"0123456789abcdef", MTIME_A)
    root = tmp_path / "chosen"
    root.mkdir()
    with vault(tmp_path / "catalog.db", remote) as svc:
        folder = svc.mkdir("Folder")
        node = upload_file(svc, source, folder)
        if recursive:
            (tid,) = svc.enqueue_tree_download([folder], root)
        else:
            tid = svc.enqueue_download(node, root / source.name)
        moved = tmp_path / "moved"
        root.rename(moved)
        root.mkdir()
        if recursive:
            (root / "Folder").mkdir()
        svc.run_ready()
        assert svc.transfer(tid).error == "unsafe_destination"
        assert not list(root.rglob(source.name))
        assert not list(moved.rglob(source.name))


def test_download_rechecks_directory_before_publication(tmp_path, remote):
    source = make_file(tmp_path / "src" / "input", b"0123456789abcdef", MTIME_A)
    root = tmp_path / "chosen"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    download = remote.download
    with vault(tmp_path / "catalog.db", remote) as svc:
        node = upload_file(svc, source)
        tid = svc.enqueue_download(node, root / "out")
        moved = tmp_path / "moved"

        def switch_parent(*args):
            download(*args)
            if root.is_dir() and not root.is_symlink():
                root.rename(moved)
                root.symlink_to(outside, target_is_directory=True)

        remote.download = switch_parent
        svc.run_ready()
        assert svc.transfer(tid).error == "unsafe_destination"
        assert not list(outside.iterdir())
        assert not (moved / "out").exists()
        root.unlink()
        moved.rename(root)
        remote.download = download
        svc.resume(tid)
        svc.run_ready()
        assert (root / "out").read_bytes() == source.read_bytes()
        assert (root / "out").stat().st_mtime_ns == MTIME_A


def test_publication_uses_verified_descriptor_if_staging_name_changes(
    tmp_path, remote, monkeypatch
):
    source = make_file(tmp_path / "src" / "input", b"original", MTIME_A)
    root = tmp_path / "chosen"
    root.mkdir()
    with vault(tmp_path / "catalog.db", remote) as svc:
        node = upload_file(svc, source)
        tid = svc.enqueue_download(node, root / "out")
        publish = svc._transfers._publish_download

        def rename_staging_entry(*args, **kwargs):
            (stage,) = root.glob(".vaultgram-*.d")
            (stage / "data").rename(stage / "verified")
            (stage / "data").write_bytes(b"substituto")
            publish(*args, **kwargs)

        monkeypatch.setattr(svc._transfers, "_publish_download", rename_staging_entry)
        svc.run_ready()
        assert svc.transfer(tid).state == "done"
        assert (root / "out").read_bytes() == source.read_bytes()
        assert (root / "out").stat().st_mtime_ns == MTIME_A


def test_tree_download_corrupt_volume_fails_and_persists_destination_across_restart(
    tmp_path, remote
):
    src = make_file(tmp_path / "src" / "filme.bin", b"0123456789abcdefghijklmn", MTIME_A)
    db = tmp_path / "vault.db"
    dest = tmp_path / "dest"
    dest.mkdir()

    with vault(db, remote) as svc:
        folder = svc.mkdir("Filmes")
        upload_file(svc, src, folder)
        (tid,) = svc.enqueue_tree_download([folder], dest)
        svc.pause(tid)
        assert svc.transfer(tid).state == "paused"

    # Reinicia e testa falha de integridade antes de restaurar o volume remoto.
    doc, raw = remote.data[1]
    remote.data[1] = (doc, b"X" * len(raw))
    with vault(db, remote) as svc:
        svc.resume(tid)
        svc.run_ready()
        assert (svc.transfer(tid).state, svc.transfer(tid).error) == ("failed", "integrity")
        assert not (dest / "Filmes" / "filme.bin").exists()

    remote.data[1] = (doc, raw)
    with vault(db, remote) as svc:
        svc.resume(tid)
        svc.run_ready()
        assert svc.transfer(tid).state == "done"

    final = dest / "Filmes" / "filme.bin"
    assert final.read_bytes() == src.read_bytes()
    assert final.stat().st_mtime_ns == MTIME_A

    # Download individual segue funcionando normalmente.
    single_dest = tmp_path / "individual.bin"
    with vault(db, remote) as svc:
        node_id = svc.transfer(tid).node_id
        single = svc.enqueue_download(node_id, single_dest)
        svc.run_ready()
        assert svc.transfer(single).state == "done"
    assert single_dest.read_bytes() == src.read_bytes()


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


def test_window_enables_folder_download_and_uses_single_directory_dialog(
    app, tmp_path, remote, monkeypatch
):
    src = make_file(tmp_path / "src" / "doc.txt", b"conteudo ui", MTIME_A)
    db = tmp_path / "ui.db"
    with vault(db, remote) as svc:
        folder = svc.mkdir("Docs")
        upload_file(svc, src, folder)
        upload_file(svc, make_file(tmp_path / "src" / "avulso.txt", b"avulso", MTIME_B))

    @contextmanager
    def factory(concurrency, _report):
        with VaultService(db, remote, Config(remote.chat_id, "teste", volume_size=7)) as svc:
            yield svc

    dest = tmp_path / "escolhido"
    dest.mkdir()
    dialogs = []
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        lambda *_args: dialogs.append("dir") or str(dest),
    )

    controller = DesktopController(factory)
    window = VaultWindow(
        controller, QSettings(str(tmp_path / "win.ini"), QSettings.Format.IniFormat)
    )
    closed = []
    controller.closed.connect(lambda: closed.append(True))
    try:
        controller.connect_session(1)
        until(app, lambda: controller.ready and len(window.file_model.nodes) == 2)
        selection = window.table.selectionModel()
        selection.select(
            window.file_model.index(0, 0),
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )
        selection.select(
            window.file_model.index(1, 0),
            QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
        )
        app.processEvents()
        assert window.download_button.isEnabled()
        window.download_button.click()
        until(
            app,
            lambda: (dest / "Docs" / "doc.txt").exists() and (dest / "avulso.txt").exists(),
        )
        assert dialogs == ["dir"]
        assert (dest / "Docs" / "doc.txt").read_bytes() == b"conteudo ui"
        assert (dest / "Docs" / "doc.txt").stat().st_mtime_ns == MTIME_A
        assert (dest / "avulso.txt").read_bytes() == b"avulso"
    finally:
        window.close()
        until(app, lambda: not window.isVisible())
        until(app, lambda: bool(closed))
