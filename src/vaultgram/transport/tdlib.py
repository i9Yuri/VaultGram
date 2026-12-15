"""Adaptador do cliente TDLib validado na PoC, restrito ao perfil VaultGram Test."""

import json
import re
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from time import monotonic

from vaultgram.core.contracts import (
    MessageRef,
    Progress,
    RemoteDocument,
    TransferControl,
    VaultError,
)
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
from vaultgram.poc.volumes import CHUNK

TEST_CHAT = CONFIG_DIR / "test_chat.json"
TIMEOUT = 3600
PUBLICATION_TIMEOUT = 20


class VaultTestPolicy(Policy):
    def __init__(self, chat_id: int):
        super().__init__(allowed_chats={chat_id})
        self._lock = RLock()
        self.group_id: int | None = None
        self.preliminary_paths: set[str] = set()
        self.preliminary_ids: set[int] = set()
        self.download_ids: set[int] = set()

    @property
    def preliminary_path(self) -> str | None:
        with self._lock:
            return next(iter(self.preliminary_paths), None)

    @preliminary_path.setter
    def preliminary_path(self, value: str | None) -> None:
        with self._lock:
            self.preliminary_paths.clear()
            if value is not None:
                self.preliminary_paths.add(value)

    @property
    def preliminary_id(self) -> int | None:
        with self._lock:
            return next(iter(self.preliminary_ids), None)

    @preliminary_id.setter
    def preliminary_id(self, value: int | None) -> None:
        with self._lock:
            self.preliminary_ids.clear()
            if value is not None:
                self.preliminary_ids.add(value)

    @property
    def download_id(self) -> int | None:
        with self._lock:
            return next(iter(self.download_ids), None)

    @download_id.setter
    def download_id(self, value: int | None) -> None:
        with self._lock:
            self.download_ids.clear()
            if value is not None:
                self.download_ids.add(value)

    def check(self, req: dict) -> None:
        kind = req["@type"]
        with self._lock:
            if (
                kind == "preliminaryUploadFile"
                and set(req) == {"@type", "file", "file_type", "priority"}
                and req.get("file", {}).get("@type") == "inputFileLocal"
                and req["file"].get("path") in self.preliminary_paths
                and req.get("file_type") == {"@type": "fileTypeDocument"}
                and type(req.get("priority")) is int
                and 1 <= req["priority"] <= 32
            ):
                return
            if (
                kind == "cancelPreliminaryUploadFile"
                and set(req) == {"@type", "file_id"}
                and req.get("file_id") in self.preliminary_ids
            ):
                return
            if (
                kind == "cancelDownloadFile"
                and set(req) == {"@type", "file_id", "only_if_pending"}
                and req.get("file_id") in self.download_ids
                and req.get("file_id") in self.allowed_files
                and req.get("only_if_pending") is False
            ):
                return
            if (
                kind == "getRemoteFile"
                or (
                    kind == "getSupergroup"
                    and (self.group_id is None or req.get("supergroup_id") != self.group_id)
                )
                or (
                    kind == "sendMessage"
                    and (
                        req.get("input_message_content", {}).get("@type") != "inputMessageDocument"
                    )
                )
            ):
                raise Forbidden("Operação fora do perfil VaultGram Test.")
            if kind == "sendMessage":
                file = req["input_message_content"].get("document", {}).get("document", {})
                if (
                    file.get("@type") == "inputFileId"
                    and file.get("id") not in self.preliminary_ids
                ):
                    raise Forbidden("Arquivo preliminar não pertence à operação ativa.")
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
        self._ops_lock = RLock()
        self._active_ops = 0

    @contextmanager
    def _operation(self, control: TransferControl | None = None, *, concurrent: bool = False):
        multiplex = concurrent and bool(getattr(self._td, "multiplexed", False))
        if not multiplex:
            if control is None:
                self._lock.acquire()
            else:
                while not self._lock.acquire(timeout=0.2):
                    control.check()
        with self._ops_lock:
            self._active_ops += 1
        try:
            if control is not None:
                control.check()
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
            if not multiplex:
                self._td.progress_observer = None
            with self._ops_lock:
                self._active_ops -= 1
                if self._active_ops == 0:
                    with self._td.policy._lock:
                        self._td.policy.allowed_files.clear()
            if not multiplex:
                self._lock.release()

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

    def _call(
        self, kind: str, *, control: TransferControl | None = None, timeout=None, **params
    ) -> dict:
        return self._td.call(
            {"@type": kind, "chat_id": self.chat_id, **params},
            **({"check": control.check} if control else {}),
            **({"timeout": timeout} if timeout is not None else {}),
        )

    def _cancel_file(self, request: dict) -> None:
        try:
            if self._td.call(request, timeout=15).get("@type") == "ok":
                return
        except (TdRequestError, TimeoutError, Forbidden):
            pass
        raise VaultError(
            "interrupt_unconfirmed", "TDLib não confirmou a interrupção da transferência."
        )

    @staticmethod
    def _check_ambiguous_send(progress: Progress) -> None:
        if isinstance(progress, TransferControl):
            try:
                progress.check()
            except VaultError:
                raise VaultError(
                    "interrupt_unconfirmed", "TDLib ainda não confirmou o resultado do envio."
                ) from None

    def _preupload(self, source: dict, size: int, control: TransferControl) -> tuple[dict, int]:
        control.check()
        priority = max(1, min(32, getattr(control, "priority", 16)))
        path_str = source["path"]
        with self._td.policy._lock:
            self._td.policy.preliminary_paths.add(path_str)
        try:
            file = self._td.call(
                {
                    "@type": "preliminaryUploadFile",
                    "file": source,
                    "file_type": {"@type": "fileTypeDocument"},
                    "priority": priority,
                }
            )
        except TimeoutError:
            with self._td.policy._lock:
                self._td.policy.preliminary_paths.discard(path_str)
            self._check_ambiguous_send(control)
            raise
        except BaseException:
            with self._td.policy._lock:
                self._td.policy.preliminary_paths.discard(path_str)
            raise
        file_id = file["id"]
        with self._td.policy._lock:
            self._td.policy.preliminary_ids.add(file_id)
        active = False

        def ready(info: dict, *, update=False) -> bool:
            nonlocal active
            remote = info.get("remote", {})
            uploaded = remote.get("uploaded_size", 0)
            control(uploaded, size)
            if remote.get("is_uploading_completed") or uploaded >= size:
                return True
            if update and active and not remote.get("is_uploading_active"):
                raise VaultError("network", "O upload preliminar terminou antes do fim do volume.")
            active = bool(remote.get("is_uploading_active"))
            return False

        def uploaded(update: dict):
            if update["@type"] == "updateFile" and update["file"]["id"] == file_id:
                return True if ready(update["file"], update=True) else None
            return None

        release_watch = self._td.watch_file(file_id) if hasattr(self._td, "watch_file") else None
        try:
            if not ready(file):
                if hasattr(self._td, "wait_file"):
                    self._td.wait_file(
                        file_id,
                        lambda info: True if ready(info, update=True) else None,
                        timeout=TIMEOUT,
                        check=control.check,
                    )
                else:
                    self._td.pump_until(uploaded, timeout=TIMEOUT, check=control.check)
            control.check()
        except (VaultError, TimeoutError):
            try:
                self._cancel_file({"@type": "cancelPreliminaryUploadFile", "file_id": file_id})
            finally:
                with self._td.policy._lock:
                    self._td.policy.preliminary_ids.discard(file_id)
                    self._td.policy.preliminary_paths.discard(path_str)
            raise
        except BaseException:
            with self._td.policy._lock:
                self._td.policy.preliminary_ids.discard(file_id)
                self._td.policy.preliminary_paths.discard(path_str)
            raise
        finally:
            if release_watch is not None:
                release_watch()
        with self._td.policy._lock:
            self._td.policy.preliminary_paths.discard(path_str)
        return {"@type": "inputFileId", "id": file_id}, file_id

    def send(self, path: Path, caption: str, progress: Progress) -> RemoteDocument:
        if not parse_caption(caption):
            raise VaultError("forbidden", "Documento sem identificação do VaultGram.")
        control = progress if isinstance(progress, TransferControl) else None
        with self._operation(control, concurrent=control is not None):
            source = {"@type": "inputFileLocal", "path": str(path.resolve())}
            prelim_id = None
            try:
                if control:
                    source, prelim_id = self._preupload(source, path.stat().st_size, control)
                    try:
                        control.before_publish()
                    except VaultError:
                        self._cancel_file(
                            {"@type": "cancelPreliminaryUploadFile", "file_id": prelim_id}
                        )
                        raise
                try:
                    sent = self._call(
                        "sendMessage",
                        timeout=PUBLICATION_TIMEOUT,
                        input_message_content={
                            "@type": "inputMessageDocument",
                            "document": {
                                "@type": "inputDocument",
                                "document": source,
                                "disable_content_type_detection": True,
                            },
                            "caption": {"@type": "formattedText", "text": caption},
                        },
                    )
                except TdRequestError as exc:
                    if control and exc.code in {400, 401, 403, 429}:
                        control.publication_failed()
                    raise
                except TimeoutError:
                    raise VaultError(
                        "send_unconfirmed", "Resposta de publicação indisponível."
                    ) from None
            finally:
                if prelim_id is not None:
                    with self._td.policy._lock:
                        self._td.policy.preliminary_ids.discard(prelim_id)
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

                release_watch = (
                    self._td.watch_file(pending_file, sample)
                    if hasattr(self._td, "watch_file")
                    else None
                )
                if release_watch is None:
                    self._td.progress_observer = sample
                # A publicação já começou. Aguarde o ID definitivo sem apagar a mensagem.
                try:
                    update = self._td.pump_until(outcome, timeout=PUBLICATION_TIMEOUT)
                except TimeoutError:
                    raise VaultError(
                        "send_unconfirmed", "Confirmação de publicação indisponível."
                    ) from None
                finally:
                    if release_watch is not None:
                        release_watch()
                if update["@type"] == "updateMessageSendFailed":
                    if control:
                        control.publication_failed()
                    error = update["error"]
                    raise translate_error(error["code"], error["message"])
                message = update["message"]
            doc = self._doc(message)
            if doc is None or doc.ref.chat_id != self.chat_id or doc.caption != caption:
                raise VaultError(
                    "send_unconfirmed", "O Telegram não confirmou o documento enviado."
                )
            progress(doc.size, doc.size)
            return doc

    def download(self, ref: MessageRef, caption: str, dest: Path, progress: Progress) -> None:
        if ref.chat_id != self.chat_id or ref.message_id <= 0:
            raise VaultError("forbidden", "Referência fora do armazenamento autorizado.")
        control = progress if isinstance(progress, TransferControl) else None
        with self._operation(control, concurrent=control is not None):
            try:
                message = self._call("getMessage", message_id=ref.message_id, control=control)
            except TdRequestError as exc:
                raise translate_error(exc.code, exc.message, lookup=True) from None
            doc = self._doc(message)
            if doc is None or doc.ref != ref or doc.caption != caption:
                raise VaultError("remote_identity", "Referência ou legenda remota divergente.")
            file = message["content"]["document"]["document"]
            file_id = file["id"]
            cached = file.get("local", {}).get("is_downloading_completed", False)
            priority = max(1, min(32, getattr(control, "priority", 16) if control else 16))

            def sample(update: dict) -> None:
                if update["id"] == file_id:
                    progress(update.get("local", {}).get("downloaded_size", 0), doc.size)

            release_watch = (
                self._td.watch_file(file_id, sample) if hasattr(self._td, "watch_file") else None
            )
            if release_watch is None:
                self._td.progress_observer = sample
            with self._td.policy._lock:
                self._td.policy.download_ids.add(file_id)
            try:
                result = self._td.call(
                    {
                        "@type": "downloadFile",
                        "file_id": file_id,
                        "priority": priority,
                        "offset": 0,
                        "limit": 0,
                        "synchronous": True,
                    },
                    timeout=TIMEOUT,
                    **({"check": control.check} if control else {}),
                )
            except (VaultError, TimeoutError) as error:
                if control and (
                    isinstance(error, TimeoutError) or error.code in {"paused", "cancelled"}
                ):
                    self._cancel_file(
                        {
                            "@type": "cancelDownloadFile",
                            "file_id": file_id,
                            "only_if_pending": False,
                        }
                    )
                raise
            finally:
                if release_watch is not None:
                    release_watch()
                with self._td.policy._lock:
                    self._td.policy.download_ids.discard(file_id)
            local = result.get("local", {})
            if not local.get("is_downloading_completed") or not local.get("path"):
                raise VaultError("network", "Download incompleto no TDLib.")
            path = Path(local["path"])
            if not path.is_file() or not path.resolve().is_relative_to(
                (DATA_DIR / "tdlib_files").resolve()
            ):
                raise VaultError("forbidden", "Arquivo retornado fora do cache do TDLib.")
            if control:
                with path.open("rb") as source, dest.open("wb") as target:
                    while block := source.read(CHUNK):
                        control.check()
                        target.write(block)
            else:
                shutil.copyfile(path, dest)
            progress(doc.size, doc.size)
            if not cached and local.get("can_be_deleted"):
                self._td.call({"@type": "deleteFile", "file_id": file_id})

    def _history(
        self, control: TransferControl | None = None, deadline: float | None = None
    ) -> Iterator[dict]:
        cursor = 0
        while True:
            timeout = None if deadline is None else deadline - monotonic()
            if timeout is not None and timeout <= 0:
                raise TimeoutError("getChatHistory")
            page = self._call(
                "getChatHistory",
                control=control,
                timeout=timeout,
                from_message_id=cursor,
                offset=0,
                limit=100,
                only_local=False,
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
        return self.find_controlled(caption, None)

    def find_controlled(
        self, caption: str, control: TransferControl | None
    ) -> RemoteDocument | None:
        pending = False
        rejected = False
        with self._operation(control):
            for message in self._history(control, monotonic() + PUBLICATION_TIMEOUT):
                if message.get("content", {}).get("caption", {}).get("text") != caption:
                    continue
                if doc := self._doc(message):
                    return doc
                if (message.get("sending_state") or {}).get(
                    "@type"
                ) == "messageSendingStatePending":
                    pending = True
                if (message.get("sending_state") or {}).get("@type") == "messageSendingStateFailed":
                    rejected = True
        if pending:
            raise VaultError("network", "O Telegram ainda processa o envio anterior.")
        if rejected:
            raise VaultError("send_rejected", "A TDLib registrou o envio como falho.")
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
