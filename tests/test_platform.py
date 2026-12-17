import os
from pathlib import PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from vaultgram.core import transfers
from vaultgram.core.contracts import VaultError
from vaultgram.poc import tdjson_ctypes, tdlib_poc


@pytest.mark.parametrize(
    "name", ["AUX.txt", "Lpt².log", "NUL .txt", "bad:stream", "x.", "x ", "a?"]
)
def test_windows_download_rejects_reserved_names(name, monkeypatch):
    from vaultgram.core import download_dest

    monkeypatch.setattr(download_dest, "WINDOWS", True, raising=False)
    with pytest.raises(VaultError):
        download_dest.validate_component(name)


def test_windows_profile_paths_and_destination(monkeypatch):
    from vaultgram.local import app_directories, windows_absolute

    monkeypatch.setenv("LOCALAPPDATA", r"C:\Usuário\AppData\Local")
    config, data, cache = app_directories(windows=True)
    assert tuple(p.name for p in (config, data, cache)) == ("config", "data", "cache")
    assert config.parent == data.parent == cache.parent
    assert windows_absolute(PureWindowsPath(r"C:\Fotos\Férias")) == PureWindowsPath(
        r"C:\Fotos\Férias"
    )
    for path in (r"C:relative", r"\\srv\share\file", r"\\?\C:\file", r"C:\base\..\file"):
        with pytest.raises(ValueError):
            windows_absolute(PureWindowsPath(path))


def test_windows_tdlib_uses_bundled_path_and_restricted_loader(tmp_path, monkeypatch):
    native = tmp_path / "tdjson.dll"
    native.touch()
    monkeypatch.setattr(tdjson_ctypes, "WINDOWS", True, raising=False)
    monkeypatch.setattr(tdjson_ctypes, "_bundled_library", lambda: native, raising=False)
    monkeypatch.delenv("VAULTGRAM_TDJSON_PATH", raising=False)
    loader = Mock()
    loader.return_value.td_execute.return_value = b'{"@type":"optionValueString","value":"1.8.72"}'
    tdjson_ctypes.CtypesTdjson(cdll_factory=loader)
    loader.assert_called_once_with(str(native), winmode=0x900)
    monkeypatch.setenv("VAULTGRAM_TDJSON_PATH", "tdjson.dll")
    with pytest.raises(OSError):
        tdjson_ctypes.find_tdjson_path()


def test_windows_secrets_are_protected_before_publishing(tmp_path, monkeypatch):
    monkeypatch.setattr(tdlib_poc, "private_dir", lambda path: None, raising=False)
    monkeypatch.setattr(
        tdlib_poc, "protect_secret", lambda value: b"protected:" + value, raising=False
    )
    monkeypatch.setattr(
        tdlib_poc,
        "unprotect_secret",
        lambda value: value.removeprefix(b"protected:"),
        raising=False,
    )
    tdlib_poc.save_credentials(tmp_path, 123, "test-secret")
    assert (tmp_path / "credentials.json").read_bytes().startswith(b"protected:")
    assert tdlib_poc.load_credentials(tmp_path, allow_env=False) == (123, "test-secret")
    key = tdlib_poc.db_key(tmp_path)
    assert (tmp_path / "tdlib.key").read_bytes().startswith(b"protected:")
    assert tdlib_poc.db_key(tmp_path) == key


def test_windows_source_identity_includes_volume_and_birth():
    st = SimpleNamespace(st_ino=91, st_size=20, st_mtime_ns=1)
    same = transfers.signature(st, file_id=("ntfs", 1, "a"), created_ns=32)
    assert transfers.same_source(st, same, file_id=("ntfs", 1, "a"), created_ns=32)
    assert not transfers.same_source(st, same, file_id=("ntfs", 2, "a"), created_ns=32)
    assert not transfers.same_source(st, same, file_id=("ntfs", 1, "a"), created_ns=33)
    assert not transfers.same_source(st, transfers.signature(st), file_id=("ntfs", 1, "a"))


@pytest.mark.skipif(os.name != "nt", reason="requer Windows nativo e NTFS")
def test_windows_native_no_replace_and_handle_protection(tmp_path):
    from vaultgram.core import download_dest as dest

    target = tmp_path / "destination"
    target.mkdir()
    with dest.directory(target) as parent:
        dest.mkdir(parent, "stage", private=True)
        with dest.directory(("stage",), root=parent) as stage:
            assert dest.private_directory(stage)
            with pytest.raises(OSError):
                target.rename(tmp_path / "moved")
            with dest.open_file(stage, "data", write=True) as stream:
                stream.write(b"verified")
                stream.flush()
                os.fsync(stream.fileno())
                (target / "conflict").write_bytes(b"original")
                with pytest.raises(FileExistsError):
                    dest.publish(stream.fileno(), parent, "conflict")
                dest.publish(stream.fileno(), parent, "done")
        with dest.directory(("stage",), root=parent, cleanup=True) as stage:
            dest.remove_stage(parent, "stage", stage)
    assert (target / "done").read_bytes() == b"verified"
    assert (target / "conflict").read_bytes() == b"original"
    assert not (target / "stage").exists()


def test_windows_queue_conflict_by_parent_identity_and_case():
    import sqlite3

    from vaultgram.core import download_dest

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE transfer(path,dest_identity,direction,state)")
    db.execute("INSERT INTO transfer VALUES('C:/Alias/Férias.txt','id','down','paused')")
    with pytest.raises(VaultError, match="fila"):
        download_dest.reject_queued_windows(db, "id", "FÉRIAS.txt")
    download_dest.reject_queued_windows(db, "another-dir", "FÉRIAS.txt")


def test_desktop_local_open_uses_qt_url(tmp_path, monkeypatch):
    from vaultgram.ui import integration

    path = tmp_path / "férias #1.txt"
    path.touch()
    opened = []
    monkeypatch.setattr(
        integration.QDesktopServices, "openUrl", lambda url: opened.append(url) or True
    )
    assert integration.open_local(path)
    assert opened[0].isLocalFile()
    assert opened[0].toLocalFile() == path.as_posix()
    assert not integration.open_local(tmp_path / "missing")
    assert len(opened) == 1


def test_windows_startup_uses_private_platform_locations(tmp_path, monkeypatch):
    from vaultgram import __main__ as desktop

    config, data, cache = (tmp_path / name for name in ("config", "data", "cache"))
    monkeypatch.setattr(desktop, "WINDOWS", True, raising=False)
    monkeypatch.setattr(desktop, "app_directories", lambda: (config, data, cache), raising=False)
    locked = []
    monkeypatch.setattr(desktop, "private_dir", locked.append, raising=False)
    assert desktop._desktop_paths(None) == (config, data, config, data)
    assert locked == [config, data]


def test_desktop_exposes_only_completed_download_paths(tmp_path, monkeypatch):
    from test_core_storage import MemoryTransport, vault
    from vaultgram import local

    monkeypatch.setattr(local, "app_directories", lambda: (None, None, tmp_path / "cache"))
    source = tmp_path / "dados"
    source.write_bytes(b"payload")
    target = tmp_path / "salvo"
    with vault(tmp_path / "catalog.db", MemoryTransport()) as service:
        upload = service.enqueue_upload(source)
        service.run_ready()
        assert service.transfer(upload).download_path is None
        download = service.enqueue_download(service.transfer(upload).node_id, target)
        assert service.transfer(download).download_path is None
        service.run_ready()
        assert service.transfer(download).download_path == str(target)


@pytest.mark.skipif(os.name != "nt", reason="requer Windows nativo, DPAPI e NTFS")
def test_windows_native_credentials_catalog_lock_and_metadata(tmp_path):
    from vaultgram import winfs
    from vaultgram.core.catalog import Catalog
    from vaultgram.core.fsmeta import open_source, restore_times, source_metadata

    config = tmp_path / "config"
    tdlib_poc.save_credentials(config, 123, "secret-test")
    assert b"secret-test" not in (config / "credentials.json").read_bytes()
    assert tdlib_poc.load_credentials(config, allow_env=False) == (123, "secret-test")
    key = tdlib_poc.db_key(config)
    assert tdlib_poc.db_key(config) == key
    assert key.encode() not in (config / "tdlib.key").read_bytes()
    with winfs.directory(config) as handle:
        assert winfs.private_directory(handle)

    path = config / "catalog.db"
    with Catalog(path), pytest.raises(VaultError, match="uso"):
        Catalog(path)
    with Catalog(path):
        pass

    created, modified = 1_700_000_001_000_000_000, 1_700_000_002_000_000_000
    with (
        winfs.directory(config) as parent,
        winfs.open_file(parent, "data", write=True, create=True) as stream,
    ):
        stream.write(b"data")
        stream.flush()
        assert restore_times(stream.fileno(), created, modified)
    path = config / "data"
    with open_source(path) as stream:
        identity, birth, change = source_metadata(stream.fileno())
        assert birth == created and change is not None
        assert os.fstat(stream.fileno()).st_mtime_ns == modified
    path.rename(config / "renamed")
    with open_source(config / "renamed") as stream:
        assert source_metadata(stream.fileno())[0] == identity


@pytest.mark.skipif(os.name != "nt", reason="requer Windows nativo e uma junction NTFS")
def test_windows_native_rejects_junction_and_replaced_destination(tmp_path, monkeypatch):
    import subprocess

    from test_core_storage import MemoryTransport, vault
    from vaultgram import local
    from vaultgram.core import download_dest

    monkeypatch.setattr(local, "app_directories", lambda: (None, None, tmp_path / "cache"))
    root = tmp_path / "target"
    root.mkdir()
    subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", "junction", "target"],
        cwd=tmp_path,
        capture_output=True,
        check=True,
    )
    try:
        with (
            pytest.raises(VaultError, match="publicação segura"),
            download_dest.directory(tmp_path / "junction"),
        ):
            pytest.fail("junction foi seguida")
    finally:
        (tmp_path / "junction").rmdir()

    source = tmp_path / "original"
    source.write_bytes(b"12345678")
    with vault(tmp_path / "catalog.db", MemoryTransport()) as service:
        up = service.enqueue_upload(source)
        service.run_ready()
        down = service.enqueue_download(service.transfer(up).node_id, root / "data")
        root.rename(tmp_path / "moved")
        root.mkdir()
        service.run_ready()
        assert service.transfer(down).error == "unsafe_destination"
        assert not (root / "data").exists()
        assert not (tmp_path / "moved" / "data").exists()


@pytest.mark.skipif(os.name != "nt", reason="requer Windows nativo e NTFS")
def test_windows_native_download_resume_and_recover_link(tmp_path, monkeypatch):
    import hashlib

    from test_core_storage import MemoryTransport, vault
    from vaultgram import local
    from vaultgram.core import download_dest

    class Interrupted(BaseException):
        pass

    monkeypatch.setattr(local, "app_directories", lambda: (None, None, tmp_path / "cache"))
    remote = MemoryTransport()
    source = tmp_path / "origem"
    content = b"123456789abcdefg"
    source.write_bytes(content)
    db, target = tmp_path / "cat.db", tmp_path / "concluído"
    download, publish = remote.download, download_dest.publish
    seen = []

    def interrupted_download(ref, *args):
        seen.append(ref)
        if len(seen) == 2:
            raise Interrupted
        return download(ref, *args)

    def interrupted_publish(*args):
        publish(*args)
        raise Interrupted

    with vault(db, remote) as service:
        up = service.enqueue_upload(source)
        service.run_ready()
        down = service.enqueue_download(service.transfer(up).node_id, target)
        with pytest.raises(VaultError, match="fila"):
            service.enqueue_download(service.transfer(up).node_id, target.with_name("CONCLUÍDO"))
        monkeypatch.setattr(remote, "download", interrupted_download)
        with pytest.raises(Interrupted):
            service.run_ready()
        assert service.transfer(down).bytes_done == 7
        assert not target.exists()

    with vault(db, remote) as service:
        seen.clear()

        def observe(ref, *args):
            seen.append(ref)
            return download(ref, *args)

        monkeypatch.setattr(remote, "download", observe)
        monkeypatch.setattr(download_dest, "publish", interrupted_publish)
        with pytest.raises(Interrupted):
            service.run_ready()
        assert len(seen) == 2
        assert hashlib.sha256(target.read_bytes()).digest() == hashlib.sha256(content).digest()
        inode = target.stat().st_ino

    with vault(db, remote) as service:
        monkeypatch.setattr(remote, "download", lambda *args: pytest.fail("download repetido"))
        monkeypatch.setattr(download_dest, "publish", lambda *args: pytest.fail("link repetido"))
        service.run_ready()
        assert service.transfer(down).state == "done"
        assert target.stat().st_ino == inode
        assert not list(tmp_path.glob(".vaultgram-*.d"))


def test_windows_loader_rejects_other_tdlib_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(tdjson_ctypes, "WINDOWS", True)
    loader = Mock()
    loader.return_value.td_execute.return_value = b'{"@type":"optionValueString","value":"1.8.73"}'
    with pytest.raises(OSError, match="1.8.72"):
        tdjson_ctypes.CtypesTdjson(tmp_path / "tdjson.dll", cdll_factory=loader)


@pytest.mark.skipif(os.name != "nt", reason="requer carregamento nativo de Qt no Windows")
def test_windows_native_desktop_startup_and_shutdown():
    import subprocess
    import sys
    from pathlib import Path

    src = str(Path(__file__).resolve().parents[1] / "src")
    output = subprocess.run(
        [sys.executable, "-m", "vaultgram", "--check-ui"],
        env={**os.environ, "PYTHONPATH": src, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        check=True,
        timeout=30,
        encoding="utf-8",
    )
    assert "VaultGram UI OK" in output.stdout
