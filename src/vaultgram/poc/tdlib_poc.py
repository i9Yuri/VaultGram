"""Cliente TDLib mínimo e autenticação. Execução: `python -m vaultgram.poc.validate`.

Credenciais: VAULTGRAM_API_ID / VAULTGRAM_API_HASH ou ~/.config/vaultgram/credentials.json.
Nada sensível (telefone, código, senha, hash) é impresso. Toda requisição passa por `Policy`.
"""

from __future__ import annotations

import base64
import getpass
import json
import os
import secrets
import sys
import threading
import time
from collections import deque
from pathlib import Path

from vaultgram.poc.policy import Policy
from vaultgram.poc.tdjson_ctypes import load_backend

CONFIG_DIR = Path.home() / ".config" / "vaultgram"
DATA_DIR = Path.home() / ".local" / "share" / "vaultgram"
TIMEOUT = 120.0


def load_credentials(config_dir: Path | None = None, *, allow_env: bool = True) -> tuple[int, str]:
    if allow_env and os.environ.get("VAULTGRAM_API_ID") and os.environ.get("VAULTGRAM_API_HASH"):
        return int(os.environ["VAULTGRAM_API_ID"]), os.environ["VAULTGRAM_API_HASH"]
    path = (CONFIG_DIR if config_dir is None else config_dir) / "credentials.json"
    if path.exists():
        data = json.loads(path.read_text())
        return int(data["api_id"]), data["api_hash"]
    sys.exit(
        "Credenciais ausentes. Crie api_id/api_hash em https://my.telegram.org e defina\n"
        "VAULTGRAM_API_ID/VAULTGRAM_API_HASH ou grave ~/.config/vaultgram/credentials.json (0600)."
    )


def db_key(config_dir: Path | None = None) -> str:
    """Chave aleatória do banco local do TDLib, guardada fora do repositório (0600)."""
    directory = CONFIG_DIR if config_dir is None else config_dir
    path = directory / "tdlib.key"
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(base64.b64encode(secrets.token_bytes(32)).decode())
        path.chmod(0o600)
    return path.read_text().strip()


KEEP_UPDATES = {
    "updateAuthorizationState",
    "updateConnectionState",
    "updateFile",
    "updateMessageSendSucceeded",
    "updateMessageSendFailed",
}


def harden_permissions(paths: list[Path]) -> None:
    """Diretórios 0700 e arquivos 0600, recursivamente (sem seguir symlinks)."""
    for root in paths:
        if not root.exists():
            continue
        for p in [root, *root.rglob("*")]:
            if p.is_symlink():
                continue
            p.chmod(0o700 if p.is_dir() else 0o600)


class TdRequestError(RuntimeError):
    def __init__(self, request: str, code: int, message: str) -> None:
        super().__init__(f"{request}: {code} {message}")
        self.code = code
        self.message = message


class Td:
    """Cliente TDLib multiplexado sobre a interface JSON."""

    multiplexed = True

    def __init__(self, backend=None, policy: Policy | None = None) -> None:
        os.umask(0o077)  # tudo que o TDLib criar nasce sem acesso para grupo/outros
        self.policy = policy or Policy()
        self.harden_paths: list[Path] = []
        self._td = backend if backend is not None else load_backend()
        # Nível 0 = só erros fatais: o nível 1 já chegou a registrar IDs de usuários no stderr.
        self._td.td_execute(
            json.dumps({"@type": "setLogVerbosityLevel", "new_verbosity_level": 0}).encode()
        )
        self.cid = self._td.td_create_client_id()
        self._n = 0
        self._init_sync_state()
        self.conn_state = "desconhecido"
        self.updates: list[dict] = []
        self.files: dict[int, dict] = {}
        self.file_events: list[dict] = []
        self.progress_observer = None
        self.retain_file_events = True
        # O TDLib fica mudo (nem authorizationStateWaitTdlibParameters) até a 1ª requisição.
        self._send({"@type": "getOption", "name": "version"})

    def _init_sync_state(self) -> None:
        if hasattr(self, "_io_lock"):
            return
        self._io_lock = threading.RLock()
        self._cond = threading.Condition(self._io_lock)
        self._pumping = False
        self._pending: dict[str, dict] = {}
        self._waiters: set[str] = set()
        self._file_queues: dict[int, deque[dict]] = {}
        self._file_observers: dict[int, object] = {}
        self._latest_files: dict[int, dict] = {}
        if not hasattr(self, "policy"):
            self.policy = Policy()
        if not hasattr(self, "files"):
            self.files = {}
        if not hasattr(self, "file_events"):
            self.file_events = []
        if not hasattr(self, "progress_observer"):
            self.progress_observer = None
        if not hasattr(self, "retain_file_events"):
            self.retain_file_events = True

    def _send(self, req: dict) -> str:
        with self._io_lock:
            self.policy.check(req)
            self._n += 1
            extra = str(self._n)
            self._td.td_send(self.cid, json.dumps({**req, "@extra": extra}).encode())
            return extra

    def _recv(self, timeout: float = 1.0) -> dict | None:
        raw = self._td.td_receive(timeout)
        return json.loads(raw) if raw else None

    def _pump_once(self, timeout: float) -> None:
        """Executa no máximo uma leitura `td_receive` por vez e distribui para quem aguarda."""
        if self._pumping:
            self._cond.wait(timeout)
            return
        self._pumping = True
        self._io_lock.release()
        try:
            msg = self._recv(timeout)
        finally:
            self._io_lock.acquire()
            self._pumping = False
        if msg is not None:
            extra = msg.get("@extra")
            if extra is not None and extra in self._waiters:
                self._pending[extra] = msg
            else:
                self._on_update(msg)
        self._cond.notify_all()

    def call(self, req: dict, timeout: float = TIMEOUT, *, check=None) -> dict:
        if check is not None:
            check()
        end = time.monotonic() + timeout
        with self._io_lock:
            extra = self._send(req)
            self._waiters.add(extra)
            try:
                while True:
                    if check is not None:
                        self._io_lock.release()
                        try:
                            check()
                        finally:
                            self._io_lock.acquire()
                    if extra in self._pending:
                        msg = self._pending.pop(extra)
                        if msg["@type"] == "error":
                            raise TdRequestError(req["@type"], msg["code"], msg["message"])
                        self.policy.harvest(msg)
                        return msg
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(req["@type"])
                    step = min(0.1 if check is not None else 0.2, remaining)
                    self._pump_once(step)
            finally:
                self._waiters.discard(extra)
                self._pending.pop(extra, None)

    def watch_file(self, file_id: int, observer=None):
        """Registra fila/observador por `file_id` para múltiplos uploads/downloads simultâneos."""
        with self._io_lock:
            queue = self._file_queues.setdefault(file_id, deque())
            if observer is not None:
                self._file_observers[file_id] = observer
            if (latest := self._latest_files.pop(file_id, None)) is not None:
                queue.append(latest)

        def release() -> None:
            with self._io_lock:
                self._file_queues.pop(file_id, None)
                self._file_observers.pop(file_id, None)
                self._latest_files.pop(file_id, None)

        return release

    def wait_file(self, file_id: int, predicate, timeout: float = TIMEOUT, *, check=None):
        """Aguarda atualização de um `file_id` específico sem consumir eventos de outros arquivos."""
        end = time.monotonic() + timeout
        with self._io_lock:
            queue = self._file_queues.setdefault(file_id, deque())
            if (latest := self._latest_files.pop(file_id, None)) is not None:
                queue.append(latest)
            while True:
                if check is not None:
                    self._io_lock.release()
                    try:
                        check()
                    finally:
                        self._io_lock.acquire()
                while queue:
                    file_info = queue.popleft()
                    result = predicate(file_info)
                    if result is not None:
                        return result
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("wait_file")
                step = min(0.1 if check is not None else 0.2, remaining)
                self._pump_once(step)

    def _track(self, msg: dict) -> None:
        if msg["@type"] == "updateConnectionState":
            self.conn_state = msg["state"]["@type"]
        if msg["@type"] == "updateFile":
            f = msg["file"]
            fid = f["id"]
            if (queue := self._file_queues.get(fid)) is not None:
                queue.append(f)
            else:
                self._latest_files[fid] = f
            observer = self._file_observers.get(fid)
            if observer is not None:
                observer(f)
            if not self.retain_file_events:
                if self.progress_observer is not None and fid in self.policy.allowed_files:
                    self.progress_observer(f)
                return
            self.files[fid] = f
            self.file_events.append(
                {
                    "t": time.monotonic(),
                    "id": fid,
                    "size": f.get("size", 0),
                    "up": f.get("remote", {}).get("uploaded_size", 0),
                    "down": f.get("local", {}).get("downloaded_size", 0),
                    "up_active": f.get("remote", {}).get("is_uploading_active", False),
                    "down_active": f.get("local", {}).get("is_downloading_active", False),
                }
            )

    def _keep(self, msg: dict) -> bool:
        kind = msg["@type"]
        if kind in {"updateMessageSendSucceeded", "updateMessageSendFailed"}:
            return msg.get("message", {}).get("chat_id") in self.policy.allowed_chats
        return not kind.startswith("update") or kind in KEEP_UPDATES

    def _on_update(self, msg: dict) -> None:
        # O TDLib entrega updates de TODAS as conversas da conta; só guardamos os necessários.
        if not self._keep(msg):
            return
        self._track(msg)
        if msg["@type"] != "updateFile" or self.retain_file_events:
            self.updates.append(msg)

    def pump_until(self, predicate, timeout: float = TIMEOUT, *, check=None):
        """Processa eventos (primeiro o backlog) até predicate(evento) devolver não-None."""
        self._init_sync_state()
        end = time.monotonic() + timeout
        seen: set[int] = set()
        with self._io_lock:
            while True:
                if check is not None:
                    self._io_lock.release()
                    try:
                        check()
                    finally:
                        self._io_lock.acquire()
                for index, msg in enumerate(self.updates):
                    marker = id(msg)
                    if marker in seen:
                        continue
                    seen.add(marker)
                    result = predicate(msg)
                    if result is not None:
                        del self.updates[index]
                        return result
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("pump_until")
                step = min(0.1 if check is not None else 0.2, remaining)
                self._pump_once(step)

    def close(self) -> None:
        """Fecha o cliente e espera o flush do banco (necessário para persistir a sessão)."""
        self._send({"@type": "close"})
        try:
            self.pump_until(
                lambda m: (
                    True
                    if m["@type"] == "updateAuthorizationState"
                    and m["authorization_state"]["@type"] == "authorizationStateClosed"
                    else None
                ),
                timeout=30,
            )
        except TimeoutError:
            pass
        harden_permissions(self.harden_paths)


class AuthError(Exception):
    pass


RETRYABLE = {"PHONE_CODE_INVALID", "PHONE_CODE_EMPTY", "PASSWORD_HASH_INVALID"}


def log(text: str) -> None:
    print(f"[auth] {text}", flush=True)


def authenticate(
    td: Td,
    api_id: int,
    api_hash: str,
    state_timeout: float = 60.0,
    *,
    prompt=None,
    report=None,
    config_dir: Path | None = None,
    data_dir: Path | None = None,
) -> int:
    """Autentica e devolve quantas interações (telefone/código/senha) foram necessárias.

    Só imprime nomes de estados e códigos de erro do TDLib, nunca dados digitados.
    """
    directory = DATA_DIR if data_dir is None else data_dir
    prompts = 0
    auth_extras: set[str] = set()
    last = "nenhum"
    notify = log if report is None else report

    def answer(kind: str, label: str) -> str:
        if prompt is not None:
            return prompt(kind).strip()
        return (input(label) if kind == "phone" else getpass.getpass(label)).strip()

    def send(req: dict) -> None:
        auth_extras.add(td._send(req))

    def handle(st: str) -> None:
        nonlocal prompts
        if st == "authorizationStateWaitTdlibParameters":
            send(
                {
                    "@type": "setTdlibParameters",
                    "use_test_dc": False,
                    "database_directory": str(directory / "tdlib_db"),
                    "files_directory": str(directory / "tdlib_files"),
                    "database_encryption_key": db_key(config_dir),
                    "use_file_database": True,
                    "use_chat_info_database": True,
                    "use_message_database": True,
                    "use_secret_chats": False,
                    "api_id": api_id,
                    "api_hash": api_hash,
                    "system_language_code": "pt-BR",
                    "device_model": "VaultGram PoC",
                    "application_version": "0.0.1",
                }
            )
        elif st == "authorizationStateWaitPhoneNumber":
            prompts += 1
            send(
                {
                    "@type": "setAuthenticationPhoneNumber",
                    "phone_number": answer("phone", "Telefone (+55...): "),
                }
            )
        elif st == "authorizationStateWaitCode":
            prompts += 1
            send(
                {
                    "@type": "checkAuthenticationCode",
                    "code": answer("code", "Código recebido: "),
                }
            )
        elif st == "authorizationStateWaitPassword":
            prompts += 1
            send(
                {
                    "@type": "checkAuthenticationPassword",
                    "password": answer("password", "Senha 2FA: "),
                }
            )
        elif st in ("authorizationStateClosed", "authorizationStateLoggingOut"):
            raise AuthError(f"Sessão encerrada ({st}).")
        elif st not in (
            "authorizationStateReady",
            "authorizationStateWaitOtherDeviceConfirmation",
        ):
            raise AuthError(f"Estado de autenticação não suportado no PoC: {st}")

    def event(msg):
        t = msg["@type"]
        if t == "updateAuthorizationState":
            return ("state", msg["authorization_state"]["@type"])
        if t == "error" and msg.get("@extra") in auth_extras:
            return ("error", msg["code"], msg["message"])
        if t == "updateConnectionState":
            notify(f"conexão: {msg['state']['@type']}")
        return None

    notify("iniciando TDLib...")
    while True:
        try:
            ev = td.pump_until(event, timeout=state_timeout)
        except TimeoutError:
            raise AuthError(
                f"TDLib sem resposta por {state_timeout:.0f}s. Último estado de autorização: "
                f"{last}; conexão: {td.conn_state}. Verifique a rede ou o proxy."
            ) from None
        if ev[0] == "error":
            _, code, message = ev
            notify(
                f"erro do TDLib: {code} {message}" if report is None else f"erro do TDLib: {code}"
            )
            if message in RETRYABLE and last in (
                "authorizationStateWaitCode",
                "authorizationStateWaitPassword",
            ):
                handle(last)
                continue
            raise AuthError(f"{code} {message}")
        last = ev[1]
        notify(f"estado: {last}")
        if last == "authorizationStateReady":
            return prompts
        handle(last)


def logout(td: Td, timeout: float = 60.0) -> bool:
    """Revoga a sessão no servidor e apaga o banco local. Exige Policy(allow_logout=True)."""
    td._send({"@type": "logOut"})
    try:
        td.pump_until(
            lambda m: (
                True
                if m["@type"] == "updateAuthorizationState"
                and m["authorization_state"]["@type"] == "authorizationStateClosed"
                else None
            ),
            timeout=timeout,
        )
    except TimeoutError:
        return False
    return True
