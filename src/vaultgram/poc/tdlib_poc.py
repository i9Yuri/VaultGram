"""Cliente TDLib mínimo e autenticação. Execução: `python -m vaultgram.poc.validate`.

Credenciais: VAULTGRAM_API_ID / VAULTGRAM_API_HASH ou ~/.config/vaultgram/credentials.json.
Nada sensível (telefone, código, senha, hash) é impresso. Toda requisição passa por `Policy`.
"""

from __future__ import annotations

import base64
import getpass
import json
import os
import re
import secrets
import sys
import threading
import time
from collections import deque
from pathlib import Path

from vaultgram.core.contracts import VaultError
from vaultgram.local import (
    WINDOWS,
    app_directories,
    is_link,
    private_dir,
    protect_secret,
    publish_bytes,
    session_directories,
    unprotect_secret,
)
from vaultgram.poc.policy import Policy
from vaultgram.poc.tdjson_ctypes import load_backend

CONFIG_DIR, DATA_DIR, _ = app_directories()
TIMEOUT = 120.0


def _read_secret(path: Path) -> bytes:
    if WINDOWS:
        from vaultgram.winfs import read_secret

        private_dir(path.parent)
        return unprotect_secret(read_secret(path))
    if is_link(path):
        raise PermissionError("O arquivo de credenciais aponta para um caminho inválido.")
    return unprotect_secret(path.read_bytes())


def load_credentials(config_dir: Path | None = None, *, allow_env: bool = True) -> tuple[int, str]:
    if allow_env and os.environ.get("VAULTGRAM_API_ID") and os.environ.get("VAULTGRAM_API_HASH"):
        return int(os.environ["VAULTGRAM_API_ID"]), os.environ["VAULTGRAM_API_HASH"]
    path = (CONFIG_DIR if config_dir is None else config_dir) / "credentials.json"
    try:
        payload = _read_secret(path)
    except FileNotFoundError:
        sys.exit(
            "Credenciais ausentes. Crie api_id/api_hash em https://my.telegram.org "
            "ou use as credenciais do perfil local."
        )
    try:
        data = json.loads(payload)
        return int(data["api_id"]), data["api_hash"]
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError("Arquivo de credenciais inválido.") from None


def _save_secret(path: Path, value: bytes, *, replace: bool) -> None:
    private_dir(path.parent)
    publish_bytes(path, protect_secret(value), replace=replace)


def save_credentials(directory: Path, api_id: int, api_hash: str) -> None:
    """Publica as credenciais completas de uma vez, com acesso restrito ao usuário."""
    value = json.dumps({"api_id": api_id, "api_hash": api_hash}).encode()
    _save_secret(directory / "credentials.json", value, replace=True)


def db_key(config_dir: Path | None = None) -> str:
    """Carrega ou publica uma única chave aleatória para o banco TDLib."""
    directory = CONFIG_DIR if config_dir is None else config_dir
    path = directory / "tdlib.key"
    try:
        return _read_secret(path).decode().strip()
    except FileNotFoundError:
        try:
            _save_secret(path, base64.b64encode(secrets.token_bytes(32)), replace=False)
        except FileExistsError:
            pass  # Outro inicializador publicou a chave que ambos devem reutilizar.
        return _read_secret(path).decode().strip()


KEEP_UPDATES = {
    "updateAuthorizationState",
    "updateConnectionState",
    "updateFile",
    "updateMessageSendSucceeded",
    "updateMessageSendFailed",
}


def harden_permissions(paths: list[Path]) -> None:
    """Diretórios 0700 e arquivos 0600, recursivamente (sem seguir symlinks)."""
    if WINDOWS:
        for root in paths:
            private_dir(root)
        return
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
        if not WINDOWS:
            os.umask(0o077)  # Tudo que o TDLib criar nasce sem acesso para grupo/outros.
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
        if msg["@type"] == "updateAuthorizationState":
            self.auth_state = msg["authorization_state"]["@type"]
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
        if getattr(self, "auth_state", None) == "authorizationStateClosed":
            harden_permissions(self.harden_paths)
            return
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


AUTH_FIELDS = {
    "authorizationStateWaitPhoneNumber": (
        "phone",
        "setAuthenticationPhoneNumber",
        "phone_number",
        "Telefone (+55...): ",
    ),
    "authorizationStateWaitCode": (
        "code",
        "checkAuthenticationCode",
        "code",
        "Código recebido: ",
    ),
    "authorizationStateWaitPassword": (
        "password",
        "checkAuthenticationPassword",
        "password",
        "Senha 2FA: ",
    ),
    "authorizationStateWaitEmailAddress": (
        "email",
        "setAuthenticationEmailAddress",
        "email_address",
        "E-mail de autenticação: ",
    ),
    "authorizationStateWaitEmailCode": (
        "email_code",
        "checkAuthenticationEmailCode",
        "code",
        "Código recebido por e-mail: ",
    ),
}

AUTH_HINTS = {
    "phone": "Use o código do país e o DDD. Exemplo para o Brasil: +55 83 99999-0000.",
    "code": "Confira onde o Telegram entregou seu código.",
    "password": "Digite a senha de verificação em duas etapas da sua conta Telegram.",
    "email": "O Telegram pediu um endereço de e-mail para verificar este acesso.",
    "email_code": "Consulte a caixa de entrada e a pasta de spam do e-mail usado pelo Telegram.",
}
CODE_DELIVERY = {
    "authenticationCodeTypeTelegramMessage": "Abra a conversa de serviço do Telegram em um dispositivo conectado.",
    "authenticationCodeTypeSms": "Confira as mensagens SMS do telefone informado.",
    "authenticationCodeTypeSmsWord": "Digite a palavra enviada por SMS.",
    "authenticationCodeTypeSmsPhrase": "Digite a frase enviada por SMS.",
    "authenticationCodeTypeCall": "Aguarde a ligação do Telegram e use o código informado.",
    "authenticationCodeTypeFlashCall": "Use o número que apareceu na chamada perdida do Telegram.",
    "authenticationCodeTypeMissedCall": "Use os últimos dígitos do número da chamada perdida do Telegram.",
    "authenticationCodeTypeFragment": "O Telegram enviou o código pelo Fragment. Consulte o código lá para continuar.",
}
BLOCKED_STATES = {
    "authorizationStateWaitPremiumPurchase": "O Telegram exige uma compra para este login. Resolva isso no app oficial e tente novamente.",
    "authorizationStateWaitRegistration": "Este número ainda precisa ser cadastrado. Crie a conta no app oficial do Telegram e tente novamente.",
    "authorizationStateWaitOtherDeviceConfirmation": "O Telegram pediu confirmação por QR. Volte e tente entrar pelo telefone da sua conta.",
    "authorizationStateLoggingOut": "O Telegram está encerrando a sessão. Aguarde e tente novamente.",
    "authorizationStateClosing": "A sessão está sendo fechada. Tente novamente.",
    "authorizationStateClosed": "A sessão foi fechada. Tente novamente.",
}
AUTH_RETRIES = {
    "PHONE_NUMBER_INVALID": (
        "phone",
        "O Telegram recusou o número. Confira o país, o DDD e o telefone.",
    ),
    "PHONE_CODE_INVALID": ("code", "O código é inválido. Confira e tente novamente."),
    "PHONE_CODE_EMPTY": ("code", "Digite o código recebido."),
    "PASSWORD_HASH_INVALID": ("password", "A senha está incorreta. Tente novamente."),
    "EMAIL_INVALID": (
        "email",
        "O Telegram recusou o endereço de e-mail. Confira e tente novamente.",
    ),
    "EMAIL_NOT_ALLOWED": ("email", "O Telegram recusou este endereço. Tente outro e-mail."),
    "EMAIL_CODE_INVALID": (
        "email_code",
        "O código do e-mail é inválido. Confira e tente novamente.",
    ),
    "CODE_INVALID": ("email_code", "O código do e-mail é inválido. Confira e tente novamente."),
}


def log(text: str) -> None:
    print(f"[auth] {text}", flush=True)


def authenticate(
    td: Td,
    api_id: int,
    api_hash: str,
    state_timeout: float = 60.0,
    *,
    prompt=None,
    interact=None,
    report=None,
    check=None,
    config_dir: Path | None = None,
    data_dir: Path | None = None,
) -> int:
    """Autentica e conta as entradas solicitadas. Nunca registra valores digitados."""
    directory = DATA_DIR if data_dir is None else data_dir
    session_directories(CONFIG_DIR if config_dir is None else config_dir, directory)
    prompts = 0
    auth_extra = None
    state = {"@type": "nenhum"}
    notify = log if report is None else report

    def send(req: dict) -> None:
        nonlocal auth_extra
        if check is not None:
            check()
        auth_extra = td._send(req)

    def handle(retry: str = "") -> None:
        nonlocal prompts
        name = state["@type"]
        if name == "authorizationStateWaitTdlibParameters":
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
                    "device_model": "VaultGram",
                    "application_version": "0.0.1",
                }
            )
            return
        if name not in AUTH_FIELDS:
            if name == "authorizationStateWaitOtherDeviceConfirmation" and interact is None:
                return
            message = BLOCKED_STATES.get(
                name, "O Telegram pediu uma etapa de acesso indisponível nesta versão do VaultGram."
            )
            if interact is not None:
                raise VaultError("auth_step", message)
            raise AuthError(f"{message} ({name})")
        kind, request, field, label = AUTH_FIELDS[name]
        if interact is not None:
            hint = AUTH_HINTS[kind]
            if kind == "code":
                delivery = ((state.get("code_info") or {}).get("type") or {}).get("@type", "")
                if delivery in {
                    "authenticationCodeTypeFirebaseAndroid",
                    "authenticationCodeTypeFirebaseIos",
                }:
                    raise VaultError(
                        "auth_step",
                        "O Telegram pediu confirmação pelo aplicativo oficial móvel. "
                        "Abra a conta nele e tente entrar novamente.",
                    )
                hint = CODE_DELIVERY.get(delivery, hint)
            value = interact(kind, f"{retry} {hint}".strip())
        elif prompt is not None:
            value = prompt(kind)
        else:
            value = (input if kind in {"phone", "email"} else getpass.getpass)(label)
        if kind != "password":
            value = value.strip()
        prompts += 1
        if kind == "email_code":
            value = {"@type": "emailAddressAuthenticationCode", "code": value}
        send({"@type": request, field: value})

    def event(msg):
        kind = msg["@type"]
        if kind == "updateAuthorizationState":
            return msg
        if auth_extra is not None and kind in {"ok", "error"} and msg.get("@extra") == auth_extra:
            return msg
        if kind == "updateConnectionState":
            notify(f"conexão: {msg['state']['@type']}")
        return None

    notify("iniciando TDLib...")
    while True:
        try:
            ev = td.pump_until(event, timeout=state_timeout, check=check)
        except TimeoutError:
            if interact is not None:
                raise VaultError(
                    "network",
                    "O Telegram demorou a responder. Confira a conexão e tente novamente.",
                ) from None
            raise AuthError(
                f"TDLib sem resposta por {state_timeout:.0f}s. Último estado de autorização: "
                f"{state['@type']}; conexão: {td.conn_state}. Verifique a rede ou o proxy."
            ) from None
        if ev["@type"] == "ok":
            auth_extra = None
            continue
        if ev["@type"] == "error":
            auth_extra = None
            code, message = ev["code"], ev["message"]
            if report is None:
                safe_code = message if re.fullmatch(r"[A-Z_]{1,48}", message) else ""
                notify(f"erro do TDLib: {code} {safe_code}".rstrip())
            else:
                notify(f"erro do TDLib: {code}")
            retry = AUTH_RETRIES.get(message)
            if retry and AUTH_FIELDS.get(state["@type"], ("",))[0] == retry[0]:
                handle(retry[1])
                continue
            if interact is None:
                raise AuthError(f"{code} {message}")
            if message in {"API_ID_INVALID", "API_ID_PUBLISHED_FLOOD"}:
                raise VaultError(
                    "api_credentials",
                    "O Telegram recusou as credenciais. Confira o API ID e o API Hash no site oficial.",
                )
            if code == 429 or message.startswith("FLOOD_WAIT"):
                raise VaultError(
                    "flood_wait",
                    "O Telegram limitou as tentativas. Aguarde antes de tentar novamente.",
                )
            if message in {"PHONE_CODE_EXPIRED", "EMAIL_CODE_EXPIRED", "CODE_EXPIRED"}:
                state = {"@type": "authorizationStateWaitPhoneNumber"}
                handle("O código expirou. Confirme o telefone para solicitar outro.")
                continue
            if message == "PHONE_NUMBER_BANNED":
                raise VaultError(
                    "auth_required",
                    "O Telegram bloqueou esse número. Consulte o app oficial ou use sua outra conta.",
                )
            raise VaultError(
                "auth_required",
                "O Telegram recusou a autenticação. Confira os dados e tente novamente.",
            )
        state = ev["authorization_state"]
        notify(f"estado: {state['@type']}")
        if state["@type"] == "authorizationStateReady":
            return prompts
        handle()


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
