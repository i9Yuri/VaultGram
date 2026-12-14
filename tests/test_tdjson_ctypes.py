import ctypes
import json
from unittest.mock import MagicMock

import pytest

from vaultgram.poc import tdjson_ctypes
from vaultgram.poc.tdjson_ctypes import CtypesTdjson, find_tdjson_path, load_backend
from vaultgram.poc.tdlib_poc import Td


def _make_fake_cdll():
    lib = MagicMock()
    lib.td_create_client_id.return_value = 7
    lib.td_receive.return_value = b'{"@type":"ok"}'
    lib.td_execute.return_value = b'{"@type":"ok"}'
    return lib


def test_find_tdjson_path_missing_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("VAULTGRAM_TDJSON_PATH", str(tmp_path / "missing.so"))
    with pytest.raises(FileNotFoundError, match="build_tdlib.sh"):
        find_tdjson_path()


def test_ctypes_tdjson_configures_signatures_and_delegates(tmp_path):
    so = tmp_path / "libtdjson.so"
    so.write_bytes(b"")
    fake_lib = _make_fake_cdll()

    backend = CtypesTdjson(lib_path=so, cdll_factory=lambda p: fake_lib)

    assert fake_lib.td_create_client_id.argtypes == []
    assert fake_lib.td_create_client_id.restype is ctypes.c_int
    assert fake_lib.td_send.argtypes == [ctypes.c_int, ctypes.c_char_p]
    assert fake_lib.td_send.restype is None
    assert fake_lib.td_receive.argtypes == [ctypes.c_double]
    assert fake_lib.td_receive.restype is ctypes.c_char_p
    assert fake_lib.td_execute.argtypes == [ctypes.c_char_p]
    assert fake_lib.td_execute.restype is ctypes.c_char_p

    assert backend.td_create_client_id() == 7
    req = json.dumps({"@type": "getOption", "name": "version"}).encode()
    backend.td_send(7, req)
    fake_lib.td_send.assert_called_once_with(7, req)
    assert backend.td_receive(1.5) == b'{"@type":"ok"}'
    fake_lib.td_receive.assert_called_once_with(1.5)
    assert backend.td_execute(req) == b'{"@type":"ok"}'


def test_load_backend_prefers_local_library(tmp_path, monkeypatch):
    so = tmp_path / "libtdjson.so"
    so.write_bytes(b"")
    monkeypatch.setattr(tdjson_ctypes, "DEFAULT_LIB_PATH", so)
    monkeypatch.delenv("VAULTGRAM_TDJSON_PATH", raising=False)

    called = []
    monkeypatch.setattr(
        tdjson_ctypes,
        "CtypesTdjson",
        lambda p: called.append(p) or "ctypes-backend",
    )
    assert load_backend() == "ctypes-backend"
    assert called == [so]


def test_td_uses_load_backend_when_backend_not_passed(monkeypatch):
    from fake_tdjson import FakeTdjson

    fake = FakeTdjson()
    monkeypatch.setattr("vaultgram.poc.tdlib_poc.load_backend", lambda: fake)
    td = Td()
    assert td._td is fake
