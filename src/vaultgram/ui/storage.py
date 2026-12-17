"""Ligação entre perfis do desktop e serviços de armazenamento."""

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from vaultgram.core.contracts import Config, VaultError
from vaultgram.core.provisioning import ProductionSetup, read_setup_status
from vaultgram.core.service import VaultService
from vaultgram.core.storage import (
    load_storage_profile,
    production_directories,
    validate_credentials,
)
from vaultgram.poc.tdlib_poc import load_credentials, save_credentials


class DesktopStorage:
    def __init__(self, config_root: Path, data_root: Path, test_catalog: Path):
        self.config_root = config_root
        self.data_root = data_root
        self.test_catalog = test_catalog

    @contextmanager
    def session(self, environment, concurrency, report):
        from vaultgram.transport.tdlib import open_storage_session

        profile = load_storage_profile(self.config_root, self.data_root, environment)
        database = self.test_catalog if environment == "test" else profile.catalog_path
        try:
            with TemporaryDirectory(prefix=".desktop-preflight-", dir=profile.data_dir):
                pass
        except FileNotFoundError:
            raise VaultError(
                "auth_required", "O perfil local do Telegram ainda não existe."
            ) from None
        except OSError:
            raise VaultError(
                "profile_read_only", "O perfil local do Telegram está sem acesso de escrita."
            ) from None
        identity = profile.identity
        config = Config(
            identity.chat_id,
            identity.namespace,
            identity.environment,
            concurrency=concurrency,
            protocol_version=identity.protocol_version,
        )
        with (
            open_storage_session(profile, catalog_path=database, report=report) as transport,
            VaultService(database, transport, config) as service,
        ):
            yield service

    @contextmanager
    def setup(self, prompt, report, *, interact=None, check=None):
        from vaultgram.transport.provisioning import open_provisioning_gateway

        with (
            open_provisioning_gateway(
                self.config_root,
                self.data_root,
                prompt=prompt,
                report=report,
                interact=interact,
                check=check,
            ) as gateway,
            ProductionSetup(self.config_root, self.data_root, gateway) as setup,
        ):
            yield setup

    def status(self):
        return read_setup_status(self.data_root)

    def has_setup_credentials(self) -> bool:
        config, _ = production_directories(self.config_root, self.data_root)
        try:
            api_id, api_hash = load_credentials(config, allow_env=False)
            return bool(validate_credentials(str(api_id), api_hash))
        except (SystemExit, OSError, VaultError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def save_setup_credentials(self, api_id: int, api_hash: str) -> None:
        config, _ = production_directories(self.config_root, self.data_root)
        save_credentials(config, *validate_credentials(str(api_id), api_hash))


def startup_profile(storage: DesktopStorage, preferred: str, *, pending: bool = False):
    """Mantém instalações existentes. Uma instalação interrompida volta ao assistente."""
    if not pending:
        fallback = ("production", "test")
        order = (preferred, *fallback) if preferred in fallback else fallback
        for environment in dict.fromkeys(order):
            try:
                load_storage_profile(storage.config_root, storage.data_root, environment)
            except VaultError:
                continue
            return environment
    return None
