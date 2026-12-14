"""Binding ctypes para a API JSON oficial da TDLib (`libtdjson.so` compilada localmente)."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path

DEFAULT_LIB_PATH = Path.home() / ".local" / "share" / "vaultgram" / "lib" / "libtdjson.so"


def find_tdjson_path() -> Path:
    env_path = os.environ.get("VAULTGRAM_TDJSON_PATH")
    path = Path(env_path).expanduser() if env_path else DEFAULT_LIB_PATH
    if not path.is_file():
        raise FileNotFoundError(
            f"Biblioteca oficial não encontrada em {path}. "
            "Execute ./scripts/build_tdlib.sh para compilar e instalar a TDLib oficial."
        )
    return path


class CtypesTdjson:
    """Wrapper mínimo sobre `td/telegram/td_json_client.h` usando apenas stdlib ctypes."""

    def __init__(self, lib_path: Path | None = None, cdll_factory=ctypes.CDLL) -> None:
        self.lib_path = lib_path if lib_path is not None else find_tdjson_path()
        lib = cdll_factory(str(self.lib_path))

        lib.td_create_client_id.argtypes = []
        lib.td_create_client_id.restype = ctypes.c_int

        lib.td_send.argtypes = [ctypes.c_int, ctypes.c_char_p]
        lib.td_send.restype = None

        lib.td_receive.argtypes = [ctypes.c_double]
        lib.td_receive.restype = ctypes.c_char_p

        lib.td_execute.argtypes = [ctypes.c_char_p]
        lib.td_execute.restype = ctypes.c_char_p

        self._lib = lib

    def td_create_client_id(self) -> int:
        return int(self._lib.td_create_client_id())

    def td_send(self, client_id: int, request: bytes) -> None:
        self._lib.td_send(client_id, request)

    def td_receive(self, timeout: float) -> bytes | None:
        return self._lib.td_receive(timeout)

    def td_execute(self, request: bytes) -> bytes | None:
        return self._lib.td_execute(request)


def load_backend():
    """Carrega a libtdjson.so oficial local; usa o pacote tdjson apenas enquanto não compilada."""
    if os.environ.get("VAULTGRAM_TDJSON_PATH") or DEFAULT_LIB_PATH.is_file():
        return CtypesTdjson(find_tdjson_path())
    import tdjson  # fallback temporário até ./scripts/build_tdlib.sh ser executado

    return tdjson
