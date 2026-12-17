import json
import runpy
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from vaultgram.poc import tdjson_ctypes

ENTRY = Path(__file__).resolve().parents[1] / "scripts" / "package_entry.py"


@pytest.mark.parametrize("windows,filename", [(False, "libtdjson.so"), (True, "tdjson.dll")])
@pytest.mark.parametrize("version,status", [("1.8.72", 0), ("1.8.73", 1)])
def test_package_probe_checks_bundled_tdlib_and_fts5(
    monkeypatch, tmp_path, version, status, windows, filename, capsys
):
    executable = tmp_path / "vaultgram"
    library = tmp_path / "lib" / filename
    monkeypatch.setattr(tdjson_ctypes, "WINDOWS", windows)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    backend = Mock()
    backend.td_execute.return_value = json.dumps({"value": version}).encode()
    loader = Mock(return_value=backend)
    monkeypatch.setattr(tdjson_ctypes, "CtypesTdjson", loader)
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setattr(sys, "argv", [str(executable), "--check-package"])
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(ENTRY), run_name="__main__")

    assert stopped.value.code == status
    loader.assert_called_once_with(library)
    if status == 0:
        assert "FTS5 | transporte simulado" in capsys.readouterr().out
