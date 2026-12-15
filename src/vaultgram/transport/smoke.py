"""Teste manual do fluxo v1 usando exclusivamente a sessão do VaultGram Test."""

import argparse
import hashlib
import tempfile
import uuid
from pathlib import Path

from vaultgram.core.contracts import Change, Config, VaultError
from vaultgram.core.service import VaultService
from vaultgram.poc.tdlib_poc import DATA_DIR
from vaultgram.transport.tdlib import open_test_session


def run() -> None:
    # O perfil precisa aceitar o flush do banco TDLib antes de abrir a sessão existente.
    try:
        with tempfile.TemporaryDirectory(prefix=".vaultgram-v1-preflight-", dir=DATA_DIR):
            pass
    except OSError:
        raise VaultError(
            "profile_read_only", "O ambiente não consegue gravar no perfil local do TDLib."
        ) from None
    namespace = f"smoke-{uuid.uuid4().hex}"
    with (
        tempfile.TemporaryDirectory(prefix="vaultgram-v1-test-") as root,
        open_test_session() as td,
    ):
        work = Path(root)
        config = Config(td.chat_id, namespace, environment="test", volume_size=4096)
        source = work / "amostra.bin"
        payload = b"VaultGram v1 smoke\n" * 513
        source.write_bytes(payload)
        with VaultService(work / "vault.db", td, config) as vault:
            folder = vault.mkdir("Integração v1")
            upload = vault.enqueue_upload(source, folder)
            vault.run_ready()
            status = vault.transfer(upload)
            if status.state != "done":
                raise VaultError(
                    status.error or "upload_failed", "Upload de integração incompleto."
                )
            vault.snapshot()
            vault.change([Change(status.node_id, "rename", "amostra-renomeada.bin")])
            vault.sync()
        with VaultService(work / "recovered.db", td, config) as vault:
            restored = vault.recover()
            nodes = vault.list(folder)
            if len(nodes) != 1 or nodes[0].name != "amostra-renomeada.bin":
                raise VaultError("catalog_conflict", "Catálogo reconstruído divergente.")
            target = work / "amostra-restaurada.bin"
            download = vault.enqueue_download(nodes[0].id, target)
            vault.run_ready()
            status = vault.transfer(download)
            if status.state != "done":
                raise VaultError(
                    status.error or "download_failed", "Download de integração incompleto."
                )
            if hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(payload).digest():
                raise VaultError("integrity", "SHA-256 divergente na integração.")
        print(f"VaultGram Test OK | {len(payload)} bytes | {restored} revisões | SHA-256 idêntico")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vaultgram-test", required=True, action="store_true")
    parser.parse_args()
    try:
        run()
    except VaultError as exc:
        raise SystemExit(f"{exc.code} — {exc}") from None


if __name__ == "__main__":
    main()
