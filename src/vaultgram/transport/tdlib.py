"""Adaptador TDLib restrito a um canal privado autorizado por sessão."""

import re
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock, local
from time import monotonic

from vaultgram.core.catalog import Catalog
from vaultgram.core.contracts import (
    MessageRef,
    Progress,
    RemoteDocument,
    StorageIdentity,
    TransferControl,
    VaultError,
)
from vaultgram.core.remote import HEX, UUID
from vaultgram.core.storage import TDLIB_CHANNEL_ID_BASE, StorageProfile, load_storage_profile
from vaultgram.poc.events import build_caption, document_ref, parse_caption, send_outcome
from vaultgram.poc.policy import PURGE_REQUESTS, Forbidden, Policy
from vaultgram.poc.tdjson_ctypes import CtypesTdjson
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

TIMEOUT = 3600
PUBLICATION_TIMEOUT = 20
PURGE_TIMEOUT = 20
# MessageId::SERVER_ID_SHIFT e DialogId::ZERO_CHANNEL_ID na TDLib 1.8.72.
SERVER_ID_UNIT = 1 << 20


def _server_message_id(value) -> bool:
    return type(value) is int and 0 < value < (1 << 51) and value % SERVER_ID_UNIT == 0


class VaultChannelPolicy(Policy):
    _test_purge = False

    def __init__(self, chat_id: int):
        super().__init__(allowed_chats={chat_id})
        self.allowed_chats = frozenset({chat_id})
        self._lock = RLock()
        self.group_id: int | None = None
        self.preliminary_paths: set[str] = set()
        self.preliminary_ids: set[int] = set()
        self.download_ids: set[int] = set()
        self._purge_chat = chat_id
        self._purge_enabled = False
        self._purge_scope = local()
        self._delete_acknowledged: dict[int, bool] = {}

    def allow_chat(self, chat_id: int) -> None:
        raise Forbidden("O canal do perfil é fixo durante a sessão.")

    @property
    def purge_enabled(self) -> bool:
        with self._lock:
            return (
                self._test_purge
                and self._purge_enabled
                and type(self._purge_chat) is int
                and self.allowed_chats == {self._purge_chat}
                and type(self.group_id) is int
                and self.group_id > 0
                and self._purge_chat == TDLIB_CHANNEL_ID_BASE - self.group_id
            )

    def _enable_purge(self) -> None:
        with self._lock:
            self._purge_enabled = True
            if not self.purge_enabled:
                self._purge_enabled = False
                raise Forbidden("Exclusão exige um canal de teste validado.")

    @contextmanager
    def _permit_purge_request(self, request: dict):
        self._purge_scope.request = request
        try:
            yield
        finally:
            self._purge_scope.request = None

    def _check_purge(self, req: dict) -> None:
        if (
            not self.purge_enabled
            or type(req.get("chat_id")) is not int
            or req.get("chat_id") != self._purge_chat
            or req != getattr(self._purge_scope, "request", None)
        ):
            raise Forbidden("Requisição de exclusão fora da autorização ativa.")
        kind = req["@type"]
        if kind == "getMessageProperties":
            valid = set(req) == {"@type", "chat_id", "message_id"} and _server_message_id(
                req["message_id"]
            )
        else:
            ids = req.get("message_ids")
            valid = isinstance(ids, list) and len(ids) == 1 and _server_message_id(ids[0])
            fields = {"@type", "chat_id", "message_ids"}
            if kind == "deleteMessages":
                fields.add("revoke")
                volume = getattr(self._purge_scope, "volume", None)
                valid = (
                    valid
                    and req.get("revoke") is True
                    and volume is not None
                    and volume.ref.chat_id == self._purge_chat
                    and volume.ref.message_id == ids[0]
                )
            valid = valid and set(req) == fields
        if not valid:
            raise Forbidden("Requisição de exclusão tem referência ou formato inválido.")
        self._purge_scope.request = False  # consumida, com resposta ainda em trânsito
        if kind == "deleteMessages":
            # A partir do envio, a TDLib pode ocultar a mensagem antes da resposta do servidor.
            self._delete_acknowledged[ids[0]] = False

    def harvest(self, response) -> None:
        if getattr(self._purge_scope, "request", None) is None:
            super().harvest(response)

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
            if kind in PURGE_REQUESTS:
                return self._check_purge(req)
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
                raise Forbidden("Operação fora do canal de armazenamento autorizado.")
            if kind == "sendMessage":
                file = req["input_message_content"].get("document", {}).get("document", {})
                if (
                    file.get("@type") == "inputFileId"
                    and file.get("id") not in self.preliminary_ids
                ):
                    raise Forbidden("Arquivo preliminar não pertence à operação ativa.")
            super().check(req)


class VaultTestPolicy(VaultChannelPolicy):
    _test_purge = True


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

    def __init__(self, td: Td, chat_id: int, *, identity: StorageIdentity | None = None):
        if (
            not isinstance(td.policy, VaultChannelPolicy)
            or td.policy.allowed_chats != {chat_id}
            or (identity is not None and identity.chat_id != chat_id)
            or (
                identity is not None
                and identity.environment == "production"
                and td.policy._test_purge
            )
        ):
            raise VaultError("forbidden", "O transporte exige a política do canal autorizado.")
        self._td = td
        self.chat_id = chat_id
        self.storage_identity = identity
        self.environment = identity.environment if identity is not None else "test"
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
    def _doc(msg: dict, *, include_unsupported: bool = False) -> RemoteDocument | None:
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
        if not (caption.startswith("VG") if include_unsupported else parse_caption(caption)):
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

    @property
    def purge_enabled(self) -> bool:
        return self._td.policy.purge_enabled

    def _check_purge_ref(self, chat_id: int, message_id: int) -> None:
        if not self.purge_enabled:
            raise VaultError(
                "purge_unsupported", "A exclusão TDLib está desabilitada nesta sessão."
            )
        if (
            type(chat_id) is not int
            or chat_id != self.chat_id
            or not _server_message_id(message_id)
        ):
            raise VaultError(
                "remote_identity", "A referência não é uma mensagem final do canal autorizado."
            )

    def _purge_call(self, kind: str, **params) -> dict:
        request = {"@type": kind, "chat_id": self.chat_id, **params}
        with self._td.policy._permit_purge_request(request):
            try:
                result = self._td.call(request, timeout=PURGE_TIMEOUT)
            except TdRequestError as exc:
                if exc.code == 404 or (
                    exc.code == 400 and exc.message in {"Message not found", "MESSAGE_ID_INVALID"}
                ):
                    raise VaultError(
                        "delete_unconfirmed", "A TDLib não confirmou a ausência da mensagem."
                    ) from None
                if exc.code == 400 and (
                    exc.message
                    in {
                        "MESSAGE_DELETE_FORBIDDEN",
                        "CHAT_ADMIN_REQUIRED",
                        "CHANNEL_PRIVATE",
                        "Can't access the chat",
                        "Message can't be deleted",
                        "Message can't be deleted for everyone",
                    }
                    or (
                        exc.message.startswith("Can't find info about ")
                        and exc.message.endswith(" to get a message from it")
                    )
                ):
                    raise VaultError("forbidden", "A operação foi negada pelo Telegram.") from None
                raise
        if not isinstance(result, dict):
            raise VaultError("delete_unconfirmed", "Resposta de exclusão da TDLib inválida.")
        return result

    def get_document(self, chat_id: int, message_id: int) -> RemoteDocument | None:
        self._check_purge_ref(chat_id, message_id)
        with self._operation():
            return self._get_purge_document(message_id)

    def reconcile_document(
        self, chat_id: int, message_id: int, *, acknowledged: bool = False
    ) -> RemoteDocument | None:
        self._check_purge_ref(chat_id, message_id)
        with self._operation():
            return self._get_purge_document(message_id, uncertain=True, acknowledged=acknowledged)

    def _get_purge_document(
        self, message_id: int, *, uncertain: bool = False, acknowledged: bool = False
    ) -> RemoteDocument | None:
        result = self._purge_call("getMessages", message_ids=[message_id])
        messages = result.get("messages")
        if (
            result.get("@type") != "messages"
            or not isinstance(messages, list)
            or len(messages) != 1
        ):
            raise VaultError("delete_unconfirmed", "Resposta de consulta da TDLib ambígua.")
        if messages[0] is None:
            # A remoção otimista pode mascarar até uma resposta positiva do servidor. O
            # binlog da TDLib também pode repor o marcador local ao reabrir o perfil.
            with self._td.policy._lock:
                session_ack = self._td.policy._delete_acknowledged.get(message_id)
            if (uncertain or session_ack is False) and not (acknowledged or session_ack is True):
                raise VaultError(
                    "delete_unconfirmed",
                    "Ausência sem resposta confirmada de exclusão. O cache da TDLib pode ocultar o volume.",
                )
            return None
        try:
            msg = messages[0]
            doc = self._doc(msg) if msg["@type"] == "message" else None
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            doc = None
        if (
            doc is None
            or type(doc.ref.chat_id) is not int
            or not _server_message_id(doc.ref.message_id)
            or (doc.ref.chat_id, doc.ref.message_id) != (self.chat_id, message_id)
            or not isinstance(doc.ref.unique_id, str)
            or type(doc.size) is not int
            or doc.size <= 0
        ):
            raise VaultError("remote_identity", "A consulta não retornou o documento esperado.")
        return doc

    @contextmanager
    def _authorize_purge_volume(
        self, expected: RemoteDocument, on_acknowledged: Callable[[], None]
    ):
        self._check_purge_ref(expected.ref.chat_id, expected.ref.message_id)
        try:
            cap = parse_caption(expected.caption) or {}
        except (AttributeError, TypeError, RecursionError):
            cap = {}
        owner, digest = cap.get("u"), cap.get("h")
        index, total = cap.get("i"), cap.get("n")
        if not (
            isinstance(owner, str)
            and UUID.fullmatch(owner)
            and isinstance(digest, str)
            and HEX.fullmatch(digest)
            and type(index) is int
            and type(total) is int
            and 0 <= index < total
            and expected.caption == build_caption(owner, index, total, digest)
            and isinstance(expected.ref.unique_id, str)
            and expected.ref.unique_id
            and type(expected.size) is int
            and expected.size > 0
        ):
            raise VaultError(
                "remote_identity", "Somente volumes comprovados do VaultGram podem ser removidos."
            )
        scope = self._td.policy._purge_scope
        if getattr(scope, "volume", None) is not None:
            raise VaultError("forbidden", "Já existe uma autorização de volume ativa.")
        scope.volume = expected
        scope.on_acknowledged = on_acknowledged
        try:
            yield
        finally:
            scope.volume = None
            scope.on_acknowledged = None

    def delete_document(self, expected: RemoteDocument) -> None:
        mid = expected.ref.message_id
        self._check_purge_ref(expected.ref.chat_id, mid)
        policy = self._td.policy
        if getattr(policy._purge_scope, "volume", None) != expected:
            raise VaultError("forbidden", "O volume não foi autorizado pelo executor de exclusão.")
        with self._operation():
            found = self._get_purge_document(mid)
            if found is None:
                return
            if found != expected:
                raise VaultError(
                    "remote_identity", "A identidade do volume diverge da confirmação local."
                )
            properties = self._purge_call("getMessageProperties", message_id=mid)
            allowed = properties.get("can_be_deleted_for_all_users")
            if properties.get("@type") != "messageProperties" or type(allowed) is not bool:
                raise VaultError(
                    "delete_unconfirmed", "A TDLib não confirmou as permissões de exclusão."
                )
            if not allowed:
                raise VaultError(
                    "forbidden", "O Telegram não autoriza remover o volume para todos."
                )
            result = self._purge_call("deleteMessages", message_ids=[mid], revoke=True)
            if result.get("@type") != "ok":
                raise VaultError("delete_unconfirmed", "A TDLib não confirmou a remoção do volume.")
            with policy._lock:
                policy._delete_acknowledged[mid] = True
            policy._purge_scope.on_acknowledged()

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


def _authenticated_td(
    config_dir: Path,
    data_dir: Path,
    policy: Policy,
    *,
    allow_env: bool,
    prompt,
    report,
    tdjson_path: Path | None,
) -> Td:
    def reject_prompt(_kind: str) -> str:
        raise VaultError("auth_required", "A sessão existente exige autenticação.")

    try:
        api_id, api_hash = load_credentials(config_dir, allow_env=allow_env)
        if not 0 < api_id < 2**31 or not isinstance(api_hash, str) or not api_hash:
            raise ValueError
    except (SystemExit, OSError, ValueError, KeyError, TypeError):
        raise VaultError(
            "auth_required", "Credenciais do perfil de armazenamento indisponíveis."
        ) from None
    try:
        backend = CtypesTdjson(tdjson_path) if tdjson_path is not None else None
        td = Td(policy=policy, backend=backend) if backend is not None else Td(policy=policy)
    except (OSError, AttributeError):
        raise VaultError("config", "Biblioteca TDLib indisponível ou incompatível.") from None
    try:
        td.retain_file_events = False
        authenticate(
            td,
            api_id,
            api_hash,
            prompt=prompt or reject_prompt,
            report=report or (lambda _: None),
            config_dir=config_dir,
            data_dir=data_dir,
        )
    except BaseException as error:
        td.close()
        if isinstance(error, (AuthError, OSError)):
            raise VaultError("auth_required", "Falha ao abrir a sessão do armazenamento.") from None
        raise
    return td


def _private_channel_group(adapter: TdlibTransport, *, require_owner: bool) -> int:
    chat_id = adapter.chat_id
    info = adapter._call("getChat")
    kind = info.get("type") or {}
    group_id = TDLIB_CHANNEL_ID_BASE - chat_id
    if (
        type(info.get("id")) is not int
        or info["id"] != chat_id
        or not isinstance(kind, dict)
        or kind.get("@type") != "chatTypeSupergroup"
        or kind.get("is_channel") is not True
        or type(kind.get("supergroup_id")) is not int
        or kind["supergroup_id"] != group_id
    ):
        raise VaultError(
            "forbidden", "O canal configurado não corresponde à identidade autorizada."
        )
    adapter._td.policy.group_id = group_id
    group = adapter._td.call({"@type": "getSupergroup", "supergroup_id": group_id})
    if (
        group.get("@type") != "supergroup"
        or group.get("id") != group_id
        or group.get("is_channel") is not True
        or (group.get("usernames") or {}).get("active_usernames")
        or group.get("has_linked_chat") is not False
    ):
        raise VaultError("forbidden", "O armazenamento exige um canal privado sem grupo vinculado.")
    if require_owner:
        status = group.get("status") or {}
        if status.get("@type") != "chatMemberStatusCreator" or status.get("is_member") is not True:
            raise VaultError(
                "forbidden", "A conta precisa ser proprietária e membro do canal para publicar."
            )
        if (
            type(info.get("message_auto_delete_time")) is not int
            or info["message_auto_delete_time"] != 0
        ):
            raise VaultError(
                "forbidden",
                "O canal precisa estar com a expiração de mensagens do Telegram desativada.",
            )
    return group_id


@contextmanager
def _open_channel(
    profile: StorageProfile,
    *,
    prompt,
    report,
    allow_test_purge=False,
    bind_identity=True,
    tdjson_path: Path | None = None,
) -> Iterator[TdlibTransport]:
    identity = profile.identity
    test = identity.environment == "test"
    policy = VaultTestPolicy(identity.chat_id) if test else VaultChannelPolicy(identity.chat_id)
    td = _authenticated_td(
        profile.config_dir,
        profile.data_dir,
        policy,
        allow_env=test,
        prompt=prompt,
        report=report,
        tdjson_path=tdjson_path,
    )
    adapter = TdlibTransport(td, identity.chat_id, identity=identity if bind_identity else None)
    try:
        with adapter._operation():
            _private_channel_group(adapter, require_owner=not test)
            if test and allow_test_purge is True:
                policy._enable_purge()
        yield adapter
    finally:
        with adapter._lock:
            td.close()


@contextmanager
def open_storage_session(
    profile: StorageProfile,
    *,
    catalog_path: Path | None = None,
    tdjson_path: Path | None = None,
    prompt: Callable[[str], str] | None = None,
    report: Callable[[str], None] | None = None,
) -> Iterator[TdlibTransport]:
    """Abre um perfil explícito. O catálogo existente é conferido antes da sessão TDLib."""
    profile.validate()
    path = profile.catalog_path if catalog_path is None else catalog_path
    if path.exists() or path.is_symlink():
        with Catalog(path, identity=profile.identity):
            pass
    with _open_channel(profile, prompt=prompt, report=report, tdjson_path=tdjson_path) as adapter:
        yield adapter


@contextmanager
def open_test_session(
    *,
    prompt: Callable[[str], str] | None = None,
    report: Callable[[str], None] | None = None,
    allow_purge: bool = False,
) -> Iterator[TdlibTransport]:
    """Entrada legada da PoC. O smoke ainda pode escolher um namespace de teste próprio."""
    profile = load_storage_profile(CONFIG_DIR, DATA_DIR, "test")
    with _open_channel(
        profile, prompt=prompt, report=report, allow_test_purge=allow_purge, bind_identity=False
    ) as adapter:
        yield adapter
