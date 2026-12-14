"""PoC da Fase 1: login, chat de teste, upload, download e comparação SHA-256.

Uso:  python -m vaultgram.poc.tdlib_poc [--chat-id ID | --pick] [--size-mib N]
Sem flags de chat usa "Mensagens Salvas" (nenhum outro chat é lido).
Credenciais: VAULTGRAM_API_ID / VAULTGRAM_API_HASH ou ~/.config/vaultgram/credentials.json.
Nada sensível (telefone, código, senha, hash) é impresso.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import secrets
import sys
import time
import uuid
from pathlib import Path

import tdjson

from vaultgram.poc.events import build_caption, document_ref, parse_caption, send_outcome
from vaultgram.poc.volumes import sha256_file

CONFIG_DIR = Path.home() / ".config" / "vaultgram"
DATA_DIR = Path.home() / ".local" / "share" / "vaultgram"
TIMEOUT = 120.0


def load_credentials() -> tuple[int, str]:
    if os.environ.get("VAULTGRAM_API_ID") and os.environ.get("VAULTGRAM_API_HASH"):
        return int(os.environ["VAULTGRAM_API_ID"]), os.environ["VAULTGRAM_API_HASH"]
    path = CONFIG_DIR / "credentials.json"
    if path.exists():
        data = json.loads(path.read_text())
        return int(data["api_id"]), data["api_hash"]
    sys.exit(
        "Credenciais ausentes. Crie api_id/api_hash em https://my.telegram.org e defina\n"
        "VAULTGRAM_API_ID/VAULTGRAM_API_HASH ou grave ~/.config/vaultgram/credentials.json (0600)."
    )


def db_key() -> str:
    """Chave aleatória do banco local do TDLib, guardada fora do repositório (0600)."""
    path = CONFIG_DIR / "tdlib.key"
    if not path.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(base64.b64encode(secrets.token_bytes(32)).decode())
        path.chmod(0o600)
    return path.read_text().strip()


class Td:
    """Cliente TDLib síncrono mínimo sobre a interface JSON."""

    def __init__(self, backend=tdjson) -> None:
        self._td = backend
        self._td.td_execute(
            json.dumps({"@type": "setLogVerbosityLevel", "new_verbosity_level": 1}).encode()
        )
        self.cid = self._td.td_create_client_id()
        self._n = 0
        self.conn_state = "desconhecido"
        self.updates: list[dict] = []
        self.files: dict[int, dict] = {}
        self.file_events: list[dict] = []
        # O TDLib fica mudo (nem authorizationStateWaitTdlibParameters) até a 1ª requisição.
        self._send({"@type": "getOption", "name": "version"})

    def _send(self, req: dict) -> str:
        self._n += 1
        extra = str(self._n)
        self._td.td_send(self.cid, json.dumps({**req, "@extra": extra}).encode())
        return extra

    def _recv(self, timeout: float = 1.0) -> dict | None:
        raw = self._td.td_receive(timeout)
        return json.loads(raw) if raw else None

    def call(self, req: dict, timeout: float = TIMEOUT) -> dict:
        extra = self._send(req)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            msg = self._recv()
            if msg is None:
                continue
            if msg.get("@extra") == extra:
                if msg["@type"] == "error":
                    raise RuntimeError(f"{req['@type']}: {msg['code']} {msg['message']}")
                return msg
            self._on_update(msg)
        raise TimeoutError(req["@type"])

    def _track(self, msg: dict) -> None:
        if msg["@type"] == "updateConnectionState":
            self.conn_state = msg["state"]["@type"]
        if msg["@type"] == "updateFile":
            f = msg["file"]
            self.files[f["id"]] = f
            self.file_events.append(
                {
                    "t": time.monotonic(),
                    "id": f["id"],
                    "size": f.get("size", 0),
                    "up": f.get("remote", {}).get("uploaded_size", 0),
                    "down": f.get("local", {}).get("downloaded_size", 0),
                    "up_active": f.get("remote", {}).get("is_uploading_active", False),
                    "down_active": f.get("local", {}).get("is_downloading_active", False),
                }
            )

    def _on_update(self, msg: dict) -> None:
        self._track(msg)
        self.updates.append(msg)

    def pump_until(self, predicate, timeout: float = TIMEOUT):
        """Processa eventos (primeiro o backlog) até predicate(evento) devolver não-None."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.updates:
                msg = self.updates.pop(0)
            else:
                msg = self._recv()
                if msg is None:
                    continue
                self._track(msg)
            result = predicate(msg)
            if result is not None:
                return result
        raise TimeoutError("pump_until")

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


class AuthError(Exception):
    pass


RETRYABLE = {"PHONE_CODE_INVALID", "PHONE_CODE_EMPTY", "PASSWORD_HASH_INVALID"}


def log(text: str) -> None:
    print(f"[auth] {text}", flush=True)


def authenticate(td: Td, api_id: int, api_hash: str, state_timeout: float = 60.0) -> int:
    """Autentica e devolve quantas interações (telefone/código/senha) foram necessárias.

    Só imprime nomes de estados e códigos de erro do TDLib, nunca dados digitados.
    """
    prompts = 0
    auth_extras: set[str] = set()
    last = "nenhum"

    def send(req: dict) -> None:
        auth_extras.add(td._send(req))

    def handle(st: str) -> None:
        nonlocal prompts
        if st == "authorizationStateWaitTdlibParameters":
            send(
                {
                    "@type": "setTdlibParameters",
                    "use_test_dc": False,
                    "database_directory": str(DATA_DIR / "tdlib_db"),
                    "files_directory": str(DATA_DIR / "tdlib_files"),
                    "database_encryption_key": db_key(),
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
                    "phone_number": input("Telefone (+55...): ").strip(),
                }
            )
        elif st == "authorizationStateWaitCode":
            prompts += 1
            send(
                {
                    "@type": "checkAuthenticationCode",
                    "code": getpass.getpass("Código recebido: ").strip(),
                }
            )
        elif st == "authorizationStateWaitPassword":
            prompts += 1
            send(
                {"@type": "checkAuthenticationPassword", "password": getpass.getpass("Senha 2FA: ")}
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
            log(f"conexão: {msg['state']['@type']}")
        return None

    log("iniciando TDLib...")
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
            log(f"erro do TDLib: {code} {message}")
            if message in RETRYABLE and last in (
                "authorizationStateWaitCode",
                "authorizationStateWaitPassword",
            ):
                handle(last)
                continue
            raise AuthError(f"{code} {message}")
        last = ev[1]
        log(f"estado: {last}")
        if last == "authorizationStateReady":
            return prompts
        handle(last)


def choose_chat(td: Td, args: argparse.Namespace) -> int:
    if args.chat_id:
        return td.call({"@type": "getChat", "chat_id": args.chat_id})["id"]
    if args.pick:  # lista só quando pedido explicitamente; limite pequeno
        td.call({"@type": "loadChats", "chat_list": {"@type": "chatListMain"}, "limit": 30})
        ids = td.call({"@type": "getChats", "chat_list": {"@type": "chatListMain"}, "limit": 30})[
            "chat_ids"
        ]
        titles = [td.call({"@type": "getChat", "chat_id": i})["title"] for i in ids]
        for n, t in enumerate(titles):
            print(f"[{n}] {t}")
        return ids[int(input("Número do chat de teste: "))]
    me = td.call({"@type": "getMe"})["id"]
    return td.call({"@type": "createPrivateChat", "user_id": me, "force": True})["id"]


def upload(td: Td, chat_id: int, path: Path, digest: str) -> tuple[int, int, dict]:
    token = uuid.uuid4().hex
    sent = td.call(
        {
            "@type": "sendMessage",
            "chat_id": chat_id,
            "input_message_content": {
                "@type": "inputMessageDocument",
                "document": {"@type": "inputFileLocal", "path": str(path)},
                "disable_content_type_detection": True,
                "caption": {"@type": "formattedText", "text": build_caption(token, 0, 1, digest)},
            },
        }
    )
    pending_id = sent["id"]
    state = sent.get("sending_state", {}).get("@type")
    print(f"pendente: id temporário={pending_id} sending_state={state}")
    kind, value = td.pump_until(lambda m: send_outcome(m, pending_id), timeout=1800)
    if kind != "ok":
        raise RuntimeError(f"upload falhou: {value}")
    msg = td.call({"@type": "getMessage", "chat_id": chat_id, "message_id": value})
    ref = document_ref(msg)
    print(f"concluído: id final={value} ref={ref}")
    return value, pending_id, ref


def download(td: Td, ref: dict, dest: Path) -> None:
    msg = td.call(
        {"@type": "getMessage", "chat_id": ref["chat_id"], "message_id": ref["message_id"]}
    )
    file_id = msg["content"]["document"]["document"]["id"]
    f = td.call(
        {
            "@type": "downloadFile",
            "file_id": file_id,
            "priority": 32,
            "offset": 0,
            "limit": 0,
            "synchronous": True,
        },
        timeout=1800,
    )
    dest.write_bytes(Path(f["local"]["path"]).read_bytes())


def recover_by_search(td: Td, chat_id: int, token: str) -> int | None:
    """Reencontra a mensagem só pelo catálogo remoto (busca por legenda), sem usar IDs locais."""
    res = td.call(
        {
            "@type": "searchChatMessages",
            "chat_id": chat_id,
            "query": token,
            "limit": 5,
            "filter": {"@type": "searchMessagesFilterDocument"},
        }
    )
    for m in res.get("messages", []):
        cap = parse_caption(m["content"].get("caption", {}).get("text", ""))
        if cap and cap["u"] == token:
            return m["id"]
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chat-id", type=int)
    ap.add_argument("--pick", action="store_true")
    ap.add_argument("--size-mib", type=int, default=3)
    args = ap.parse_args()
    DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    api_id, api_hash = load_credentials()
    td = Td()
    authenticate(td, api_id, api_hash)
    print("autenticado")
    chat_id = choose_chat(td, args)
    work = DATA_DIR / "poc_work"
    work.mkdir(exist_ok=True)
    src = work / "poc_src.bin"
    src.write_bytes(secrets.token_bytes(args.size_mib << 20))
    digest = sha256_file(src)
    msg_id, _, ref = upload(td, chat_id, src, digest)
    dst = work / "poc_dst.bin"
    download(td, ref, dst)
    ok = sha256_file(dst) == digest
    cap = parse_caption(
        td.call({"@type": "getMessage", "chat_id": chat_id, "message_id": msg_id})["content"]
        .get("caption", {})
        .get("text", "")
    )
    found = recover_by_search(td, chat_id, cap["u"]) if cap else None
    print(f"SHA-256 igual: {ok} | recuperação por busca: {found == msg_id}")
    src.unlink(missing_ok=True)
    dst.unlink(missing_ok=True)
    td.close()
    sys.exit(0 if ok and found == msg_id else 1)


if __name__ == "__main__":
    main()
