"""Binding ctypes para a API JSON oficial da TDLib (Linux e Windows)."""

from __future__ import annotations

import ctypes
import json
import os
import sys
from pathlib import Path

from vaultgram.local import WINDOWS

DEFAULT_LIB_PATH = Path.home() / ".local" / "share" / "vaultgram" / "lib" / "libtdjson.so"


def _bundled_library() -> Path:
    root = (
        Path(sys.executable).parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parents[1]
    )
    return root / "lib" / ("tdjson.dll" if WINDOWS else "libtdjson.so")


def find_tdjson_path() -> Path:
    override = os.environ.get("VAULTGRAM_TDJSON_PATH")
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise FileNotFoundError("VAULTGRAM_TDJSON_PATH precisa ser um caminho absoluto.")
        candidates = (path,)
    else:
        candidates = (_bundled_library(),)
        if not WINDOWS:
            candidates += (DEFAULT_LIB_PATH,)
    for path in candidates:
        if path.is_file():
            return path
    hint = (
        "Instale tdjson.dll e suas dependências no diretório lib do aplicativo."
        if WINDOWS
        else "Execute ./scripts/build_tdlib.sh para compilar e instalar a TDLib oficial."
    )
    raise FileNotFoundError(f"Biblioteca oficial TDLib 1.8.72 indisponível. {hint}")


class CtypesTdjson:
    """Wrapper mínimo sobre `td/telegram/td_json_client.h` usando apenas stdlib ctypes."""

    def __init__(self, lib_path: Path | None = None, cdll_factory=ctypes.CDLL) -> None:
        self.lib_path = lib_path if lib_path is not None else find_tdjson_path()
        if not self.lib_path.is_absolute():
            raise FileNotFoundError("O caminho da biblioteca TDLib precisa ser absoluto.")
        # LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32.
        kwargs = {"winmode": 0x900} if WINDOWS else {}
        lib = cdll_factory(str(self.lib_path), **kwargs)

        lib.td_create_client_id.argtypes = []
        lib.td_create_client_id.restype = ctypes.c_int

        lib.td_send.argtypes = [ctypes.c_int, ctypes.c_char_p]
        lib.td_send.restype = None

        lib.td_receive.argtypes = [ctypes.c_double]
        lib.td_receive.restype = ctypes.c_char_p

        lib.td_execute.argtypes = [ctypes.c_char_p]
        lib.td_execute.restype = ctypes.c_char_p

        self._lib = lib
        if WINDOWS:
            try:
                option = json.loads(self.td_execute(b'{"@type":"getOption","name":"version"}'))
            except (TypeError, ValueError):
                option = None
            if not isinstance(option, dict) or option.get("value") != "1.8.72":
                raise OSError("É necessária a TDLib oficial 1.8.72.")

    def td_create_client_id(self) -> int:
        return int(self._lib.td_create_client_id())

    def td_send(self, client_id: int, request: bytes) -> None:
        self._lib.td_send(client_id, request)

    def td_receive(self, timeout: float) -> bytes | None:
        return self._lib.td_receive(timeout)

    def td_execute(self, request: bytes) -> bytes | None:
        return self._lib.td_execute(request)


def load_backend() -> CtypesTdjson:
    """Carrega a biblioteca oficial do caminho configurado para o aplicativo."""
    return CtypesTdjson(find_tdjson_path())
