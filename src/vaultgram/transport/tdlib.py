"""Adaptador do cliente TDLib validado na PoC, restrito ao perfil VaultGram Test."""

import json
import re
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from vaultgram.core.contracts import MessageRef, Progress, RemoteDocument, VaultError
from vaultgram.poc.events import document_ref, parse_caption, send_outcome
from vaultgram.poc.policy import Forbidden, Policy
from vaultgram.poc.tdlib_poc import (
    CONFIG_DIR,
    DATA_DIR,
    AuthError,
    Td,
    TdRequestError,
    authenticate,
    load_credentials,
)

TEST_CHAT = CONFIG_DIR / "test_chat.json"
TIMEOUT = 3600


class VaultTestPolicy(Policy):
    def __init__(self, chat_id: int):
        super().__init__(allowed_chats={chat_id})
        self.group_id: int | None = None

    def check(self, req: dict) -> None:
        kind = req["@type"]
        if (
            kind == "getRemoteFile"
            or (
                kind == "getSupergroup"
                and (self.group_id is None or req.get("supergroup_id") != self.group_id)
            )
            or (
                kind == "sendMessage"
                and (req.get("input_message_content", {}).get("@type") != "inputMessageDocument")
            )
        ):
            raise Forbidden("Operação fora do perfil VaultGram Test.")
        super().check(req)


def translate_error(code: int, message: str, *, lookup: bool = False) -> VaultError:
    if code == 429 or message.startswith("FLOOD_WAIT"):
        match = re.search(r"(?:FLOOD_WAIT_?|retry after\s+)(\d+)", message, re.IGNORECASE)
        return VaultError(
            "flood_wait",
            "Limite temporário do Telegram.",
            retry_after=int(match[1]) if match else 60,
        )
    if code == 401:
        return VaultError("auth_required", "Sessão do Telegram indisponível.")
    if code == 403:
        return VaultError("forbidden", "A operação foi negada pelo Telegram.")
    if lookup and (
        code == 404 or (code == 400 and message in {"Message not found", "MESSAGE_ID_INVALID"})
    ):
        return VaultError("remote_missing", "Documento remoto ausente.")
    if code in (408, 500, 502, 503, 504):
        return VaultError("network", "Falha temporária na comunicação com o Telegram.")
    return VaultError("transport", f"Telegram recusou a operação (código {code}).")


class TdlibTransport:
    environment = "test"

    def __init__(self, td: Td, chat_id: int):
        if not isinstance(td.policy, VaultTestPolicy) or td.policy.allowed_chats != {chat_id}:
            raise VaultError("forbidden", "O transporte exige a política do canal de teste.")
        self._td = td
        self.chat_id = chat_id
        self._lock = RLock()

    @contextmanager
    def _operation(self):
        with self._lock:
            try:
                yield
            except TdRequestError as exc:
                raise translate_error(exc.code, exc.message) from None
            except TimeoutError:
                raise VaultError("network", "Tempo de resposta do Telegram excedido.") from None
            except Forbidden:
                raise VaultError(
                    "forbidden", "Operação fora do armazenamento autorizado."
                ) from None
            finally:
                self._td.progress_observer = None
                self._td.policy.allowed_files.clear()

    @staticmethod
    def _doc(msg: dict) -> RemoteDocument | None:
        ref = document_ref(msg)
        if (
            not ref
            or msg.get("sending_state")
            or not ref["uploaded"]
            or not ref["unique_id"]
            or ref["message_id"] <= 0
        ):
            return None
        caption = msg["content"].get("caption", {}).get("text", "")
        if not parse_caption(caption):
            return None
        return RemoteDocument(
            MessageRef(ref["chat_id"], ref["message_id"], ref["unique_id"]), caption, ref["size"]
        )

    def _call(self, kind: str, **params) -> dict:
        return self._td.call({"@type": kind, "chat_id": self.chat_id, **params})

    def send(self, path: Path, caption: str, progress: Progress) -> RemoteDocument:
        if not parse_caption(caption):
            raise VaultError("forbidden", "Documento sem identificação do VaultGram.")
        with self._operation():
            sent = self._call(
                "sendMessage",
                input_message_content={
                    "@type": "inputMessageDocument",
                    "document": {
                        "@type": "inputDocument",
                        "document": {"@type": "inputFileLocal", "path": str(path.resolve())},
                        "disable_content_type_detection": True,
                    },
                    "caption": {"@type": "formattedText", "text": caption},
                },
            )
            message = sent
            if sent.get("sending_state"):
                pending_id = sent["id"]
                pending_file = sent["content"]["document"]["document"]["id"]
                size = path.stat().st_size

                def sample(file: dict) -> None:
                    if file["id"] == pending_file:
                        progress(file.get("remote", {}).get("uploaded_size", 0), size)

                def outcome(update: dict):
                    if update.get("message", {}).get("chat_id") != self.chat_id:
                        return None
                    result = send_outcome(update, pending_id)
                    return update if result else None

                self._td.progress_observer = sample
                update = self._td.pump_until(outcome, timeout=TIMEOUT)
                if update["@type"] == "updateMessageSendFailed":
                    error = update["error"]
                    raise translate_error(error["code"], error["message"])
                message = update["message"]
            doc = self._doc(message)
            if doc is None or doc.ref.chat_id != self.chat_id or doc.caption != caption:
                raise VaultError("remote_identity", "O Telegram não confirmou o documento enviado.")
            progress(doc.size, doc.size)
            return doc

    def download(self, ref: MessageRef, caption: str, dest: Path, progress: Progress) -> None:
        if ref.chat_id != self.chat_id or ref.message_id <= 0:
            raise VaultError("forbidden", "Referência fora do armazenamento autorizado.")
        with self._operation():
            try:
                message = self._call("getMessage", message_id=ref.message_id)
            except TdRequestError as exc:
                raise translate_error(exc.code, exc.message, lookup=True) from None
            doc = self._doc(message)
            if doc is None or doc.ref != ref or doc.caption != caption:
                raise VaultError("remote_identity", "Referência ou legenda remota divergente.")
            file = message["content"]["document"]["document"]
            file_id = file["id"]
            cached = file.get("local", {}).get("is_downloading_completed", False)

            def sample(update: dict) -> None:
                if update["id"] == file_id:
                    progress(update.get("local", {}).get("downloaded_size", 0), doc.size)

            self._td.progress_observer = sample
            result = self._td.call(
                {
                    "@type": "downloadFile",
                    "file_id": file_id,
                    "priority": 16,
                    "offset": 0,
                    "limit": 0,
                    "synchronous": True,
                },
                timeout=TIMEOUT,
            )
            local = result.get("local", {})
            if not local.get("is_downloading_completed") or not local.get("path"):
                raise VaultError("network", "Download incompleto no TDLib.")
            path = Path(local["path"])
            if not path.is_file() or not path.resolve().is_relative_to(
                (DATA_DIR / "tdlib_files").resolve()
            ):
                raise VaultError("forbidden", "Arquivo retornado fora do cache do TDLib.")
            try:
                shutil.copyfile(path, dest)
                progress(doc.size, doc.size)
            finally:
                if not cached and local.get("can_be_deleted"):
                    self._td.call({"@type": "deleteFile", "file_id": file_id})

    def _history(self) -> Iterator[dict]:
        cursor = 0
        while True:
            page = self._call(
                "getChatHistory", from_message_id=cursor, offset=0, limit=100, only_local=False
            ).get("messages", [])
            self._td.policy.allowed_files.clear()
            messages = [
                msg
                for msg in page
                if msg.get("chat_id") == self.chat_id and (not cursor or msg["id"] < cursor)
            ]
            if not messages:
                return
            yield from messages
            cursor = min(msg["id"] for msg in messages)

    def documents(self) -> Iterator[RemoteDocument]:
        with self._operation():
            for message in self._history():
                if doc := self._doc(message):
                    yield doc

    def find(self, caption: str) -> RemoteDocument | None:
        pending = False
        with self._operation():
            for message in self._history():
                if message.get("content", {}).get("caption", {}).get("text") != caption:
                    continue
                if doc := self._doc(message):
                    return doc
                if (message.get("sending_state") or {}).get(
                    "@type"
                ) == "messageSendingStatePending":
                    pending = True
        if pending:
            raise VaultError("network", "O Telegram ainda processa o envio anterior.")
        return None


@contextmanager
def open_test_session(
    *,
    prompt: Callable[[str], str] | None = None,
    report: Callable[[str], None] | None = None,
) -> Iterator[TdlibTransport]:
    """Abre a sessão existente no perfil de teste. Callback ausente proíbe novo login."""
    try:
        if TEST_CHAT.is_symlink():
            raise ValueError
        chat_id = json.loads(TEST_CHAT.read_text())["chat_id"]
        if type(chat_id) is not int or not chat_id < 0:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise VaultError("config", "Canal VaultGram Test não configurado.") from None

    def reject_prompt(_kind: str) -> str:
        raise VaultError("auth_required", "A sessão existente exige autenticação.")

    policy = VaultTestPolicy(chat_id)
    try:
        api_id, api_hash = load_credentials()
    except (SystemExit, OSError, ValueError, KeyError):
        raise VaultError("auth_required", "Configuração de autenticação indisponível.") from None
    td = Td(policy=policy)
    td.retain_file_events = False
    adapter = TdlibTransport(td, chat_id)
    try:
        try:
            authenticate(
                td,
                api_id,
                api_hash,
                prompt=prompt or reject_prompt,
                report=report or (lambda _: None),
            )
        except AuthError:
            raise VaultError("auth_required", "Falha na autenticação do Telegram.") from None
        with adapter._operation():
            info = adapter._call("getChat")
            kind = info.get("type", {})
            if (
                info.get("id") != chat_id
                or info.get("title") != "VaultGram Test"
                or kind.get("@type") != "chatTypeSupergroup"
                or not kind.get("is_channel")
                or type(kind.get("supergroup_id")) is not int
            ):
                raise VaultError("forbidden", "Identidade do canal de teste divergente.")
            policy.group_id = kind["supergroup_id"]
            group = td.call({"@type": "getSupergroup", "supergroup_id": policy.group_id})
            if (
                not group.get("is_channel")
                or (group.get("usernames") or {}).get("active_usernames")
                or group.get("has_linked_chat")
            ):
                raise VaultError(
                    "forbidden", "O armazenamento de teste precisa ser um canal privado."
                )
        yield adapter
    finally:
        with adapter._lock:
            td.close()
