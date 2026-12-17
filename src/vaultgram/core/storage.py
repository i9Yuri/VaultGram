"""Perfis de armazenamento independentes de Qt e da máquina local."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from vaultgram.local import WINDOWS, is_link

from .contracts import StorageIdentity, VaultError

TDLIB_CHANNEL_ID_BASE = -1_000_000_000_000


def validate_credentials(api_id: str, api_hash: str) -> tuple[int, str]:
    api_id, api_hash = api_id.strip(), api_hash.strip()
    if not re.fullmatch(r"[0-9]{1,10}", api_id) or not 0 < int(api_id) < 2**31:
        raise VaultError("api_id", "Informe o API ID numérico exibido no site do Telegram.")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        raise VaultError("api_hash", "O API Hash deve ter 32 dígitos hexadecimais (0–9 e A–F).")
    return int(api_id), api_hash.lower()


def _read_object(path: Path) -> dict:
    if is_link(path):
        raise ValueError
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError
    return raw


def _outside_repositories(*directories: Path) -> None:
    for directory in directories:
        if WINDOWS and any(is_link(path) for path in (directory, *directory.parents)):
            raise VaultError(
                "config", "O perfil precisa usar diretórios locais sem redirecionamento."
            )
        resolved = directory.resolve()
        markers = (parent / ".git" for parent in (resolved, *resolved.parents))
        if any(marker.is_file() or (marker / "HEAD").is_file() for marker in markers):
            raise VaultError(
                "config",
                "Credenciais e sessão do armazenamento devem ficar fora de repositórios Git.",
            )


def production_directories(config_root: Path, data_root: Path) -> tuple[Path, Path]:
    config, data = config_root / "production", data_root / "production"
    _outside_repositories(config, data)
    paths = (
        config,
        data,
        config / "storage.json",
        config / "credentials.json",
        config / "tdlib.key",
        data / "vault.db",
        data / "tdlib_db",
        data / "tdlib_files",
    )
    if any(is_link(path) for path in paths):
        raise VaultError(
            "config", "O armazenamento de produção precisa de canal e perfil próprios."
        )
    return config, data


@dataclass(frozen=True)
class StorageProfile:
    identity: StorageIdentity
    config_root: Path
    data_root: Path

    @property
    def config_dir(self) -> Path:
        return (
            self.config_root / "production"
            if self.identity.environment == "production"
            else self.config_root
        )

    @property
    def data_dir(self) -> Path:
        return (
            self.data_root / "production"
            if self.identity.environment == "production"
            else self.data_root
        )

    @property
    def catalog_path(self) -> Path:
        if self.identity.environment == "test":
            return self.data_dir / "desktop" / "vault-test.db"
        return self.data_dir / "vault.db"

    def validate(self) -> None:
        channel_id = TDLIB_CHANNEL_ID_BASE - self.identity.chat_id
        if (
            self.identity.environment not in {"test", "production"}
            or not 0 < channel_id < 10**12 - 2**31
        ):
            raise VaultError("config", "O armazenamento remoto exige o ID de um canal TDLib.")
        if self.identity.environment == "test":
            _outside_repositories(self.config_dir, self.data_dir)
            production = self.config_root / "production" / "storage.json"
            try:
                if (
                    production.exists()
                    and _read_object(production).get("chat_id") == self.identity.chat_id
                ):
                    raise ValueError
            except (OSError, ValueError, TypeError, RecursionError):
                raise VaultError(
                    "config", "Os armazenamentos de teste e produção precisam de canais distintos."
                ) from None
        else:
            production_directories(self.config_root, self.data_root)
            try:
                legacy = self.config_root / "test_chat.json"
                if legacy.exists() or is_link(legacy):
                    test_chat = _read_object(legacy)["chat_id"]
                    StorageIdentity("test", test_chat, "desktop-v1")
                    if test_chat == self.identity.chat_id:
                        raise ValueError
            except (OSError, KeyError, TypeError, ValueError, RecursionError, VaultError):
                raise VaultError(
                    "config", "O armazenamento de produção precisa de canal e perfil próprios."
                ) from None


def load_storage_profile(
    config_root: Path, data_root: Path, environment: Literal["test", "production"]
) -> StorageProfile:
    try:
        if environment == "test":
            raw = _read_object(config_root / "test_chat.json")
            identity = StorageIdentity("test", raw["chat_id"], "desktop-v1")
        elif environment == "production":
            directory = config_root / "production"
            if is_link(directory):
                raise ValueError
            raw = _read_object(directory / "storage.json")
            if raw.keys() != {"environment", "chat_id", "namespace", "protocol_version"}:
                raise ValueError
            identity = StorageIdentity(**raw)
            if identity.environment != environment:
                raise ValueError
        else:
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError, RecursionError, VaultError):
        raise VaultError("config", "Configuração do armazenamento ausente ou inválida.") from None
    profile = StorageProfile(identity, config_root, data_root)
    profile.validate()
    return profile
