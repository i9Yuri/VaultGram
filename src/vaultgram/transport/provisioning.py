"""Sessão TDLib restrita para a configuração inicial de produção."""

import re
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from vaultgram.core.contracts import StorageIdentity, VaultError
from vaultgram.core.provisioning import MARKER_KEY, ChannelAccess
from vaultgram.core.remote import HEX
from vaultgram.core.storage import TDLIB_CHANNEL_ID_BASE, StorageProfile, production_directories
from vaultgram.local import private_dir
from vaultgram.poc.events import parse_caption
from vaultgram.poc.policy import AUTH, Forbidden, Policy
from vaultgram.poc.tdlib_poc import TdRequestError

from .tdlib import (
    PUBLICATION_TIMEOUT,
    TdlibTransport,
    VaultChannelPolicy,
    _authenticated_td,
    _private_channel_group,
    translate_error,
)

SETUP_MARKER = re.compile(r"VaultGram storage setup v1 [0-9a-f]{32}")


class _SetupPolicy(Policy):
    def __init__(self):
        super().__init__()
        self.creation = None
        self.creation_dispatched = False

    def check(self, req: dict) -> None:
        if req["@type"] in AUTH or req == {"@type": "getMe"}:
            return
        if (
            req["@type"] == "createNewSupergroupChat"
            and req == self.creation
            and not self.creation_dispatched
        ):
            self.creation = None
            self.creation_dispatched = True
            return
        raise Forbidden("Operação fora do provisionamento autorizado.")


class _SetupChannelPolicy(VaultChannelPolicy):
    def __init__(self, identity: StorageIdentity, *, writable: bool):
        super().__init__(identity.chat_id)
        self.identity = identity
        self.writable = writable
        self.message_link = None

    def harvest(self, response) -> None:
        if self.message_link is None:
            super().harvest(response)

    def check(self, req: dict) -> None:
        kind = req["@type"]
        if kind == "getMessageLinkInfo":
            if req == self.message_link:
                return
            raise Forbidden("O link não pertence ao canal indicado.")
        if kind == "getSupergroupFullInfo":
            if self.group_id is not None and req == {
                "@type": kind,
                "supergroup_id": self.group_id,
            }:
                return
            raise Forbidden("Detalhes pedidos fora do canal autorizado.")
        if kind in {"sendMessage", "preliminaryUploadFile", "cancelPreliminaryUploadFile"}:
            if not self.writable:
                raise Forbidden("A descoberta e a recuperação têm acesso somente leitura.")
            if kind == "sendMessage":
                content = req.get("input_message_content") or {}
                caption = parse_caption((content.get("caption") or {}).get("text", "")) or {}
                digest = caption.get("h")
                if (
                    (caption.get("t"), caption.get("ns"), caption.get("u"))
                    != (
                        "storage",
                        self.identity.namespace,
                        MARKER_KEY,
                    )
                    or type(caption.get("v")) is not int
                    or caption["v"] != self.identity.protocol_version
                    or not isinstance(digest, str)
                    or not HEX.fullmatch(digest)
                ):
                    raise Forbidden("A configuração só pode publicar o marcador de identidade.")
        super().check(req)


class _SetupTransport(TdlibTransport):
    @staticmethod
    def _doc(msg: dict):
        return TdlibTransport._doc(msg, include_unsupported=True)


class TdlibProvisioningGateway:
    def __init__(self, td, account_id: int, config_root: Path, data_root: Path):
        self._td = td
        self.account_id = account_id
        self._config_root = config_root
        self._data_root = data_root
        self._lock = RLock()

    def create_channel(self, title: str, description: str) -> int:
        if not isinstance(description, str) or not SETUP_MARKER.fullmatch(description):
            raise VaultError("config", "Marca de criação do canal inválida.")
        if not isinstance(title, str) or not title.strip() or len(title) > 128:
            raise VaultError("config", "Título inválido para o canal.")
        request = {
            "@type": "createNewSupergroupChat",
            "title": title,
            "is_forum": False,
            "is_channel": True,
            "description": description,
            "location": None,
            "message_auto_delete_time": 0,
            "for_import": False,
        }
        with self._lock:
            policy = self._td.policy
            if not isinstance(policy, _SetupPolicy):
                raise VaultError("busy", "Há um canal em inspeção nesta sessão.")
            if policy.creation_dispatched:
                raise VaultError(
                    "create_unconfirmed", "Esta sessão já enviou uma solicitação de criação."
                )
            policy.creation = request
            try:
                result = self._td.call(request, timeout=PUBLICATION_TIMEOUT)
            except TdRequestError as error:
                raise translate_error(error.code, error.message) from None
            except TimeoutError:
                raise VaultError(
                    "create_unconfirmed", "A TDLib não confirmou a criação do canal."
                ) from None
            finally:
                policy.creation = None
        if result.get("@type") != "chat" or type(result.get("id")) is not int:
            raise VaultError(
                "create_unconfirmed", "A criação não retornou uma referência de canal válida."
            )
        return result["id"]

    @contextmanager
    def open_channel(
        self, identity: StorageIdentity, *, writable: bool = False, message_id: int | None = None
    ):
        if identity.environment != "production":
            raise VaultError("config", "O provisionamento não pode acessar um perfil de teste.")
        profile = StorageProfile(identity, self._config_root, self._data_root)
        profile.validate()
        with self._lock:
            parent = self._td.policy
            if not isinstance(parent, _SetupPolicy):
                raise VaultError("busy", "Já há um canal em inspeção nesta sessão.")
            policy = _SetupChannelPolicy(identity, writable=writable)
            self._td.policy = policy
            adapter = _SetupTransport(
                self._td,
                identity.chat_id,
                identity=identity,
                cache_dir=profile.data_dir / "tdlib_files",
            )
            try:
                with adapter._operation():
                    if message_id is not None:
                        self._load_message_link(policy, message_id)
                    group_id = _private_channel_group(adapter, require_owner=True)
                    info = self._td.call(
                        {"@type": "getSupergroupFullInfo", "supergroup_id": group_id}
                    )
                    description = info.get("description")
                    if info.get("@type") != "supergroupFullInfo" or not isinstance(
                        description, str
                    ):
                        raise VaultError("integrity", "A descrição do canal não pôde ser validada.")
                    if writable and not SETUP_MARKER.fullmatch(description):
                        raise VaultError(
                            "forbidden", "Só um canal marcado para criação pode receber metadados."
                        )
                yield ChannelAccess(identity.chat_id, description), adapter
            finally:
                self._td.policy = parent

    def _load_message_link(self, policy: _SetupChannelPolicy, message_id: int) -> None:
        """Permite que uma TDLib recém-autenticada localize só o canal indicado."""
        if type(message_id) is not int or not 0 < message_id < 2**31:
            raise VaultError("config", "O número da mensagem no link é inválido.")
        channel = TDLIB_CHANNEL_ID_BASE - policy.identity.chat_id
        request = {"@type": "getMessageLinkInfo", "url": f"https://t.me/c/{channel}/{message_id}"}
        policy.message_link = request
        try:
            info = self._td.call(request)
        finally:
            policy.message_link = None
        if info.get("@type") != "messageLinkInfo" or info.get("chat_id") != policy.identity.chat_id:
            raise VaultError(
                "storage_missing",
                "O Telegram não encontrou o canal desse link. Confira se o link é de uma "
                "mensagem do canal privado e se você entrou com a conta proprietária.",
            )


@contextmanager
def open_provisioning_gateway(
    config_root: Path,
    data_root: Path,
    *,
    prompt=None,
    report=None,
    tdjson_path: Path | None = None,
    interact=None,
    check=None,
):
    """Abre a sessão exclusiva de produção para o fluxo de configuração inicial."""
    config, data = production_directories(config_root, data_root)
    try:
        for directory in (config, data):
            private_dir(directory)
    except OSError:
        raise VaultError(
            "setup_io",
            "Sem acesso às pastas do VaultGram. Confira o espaço e as permissões da pasta pessoal.",
        ) from None
    td = _authenticated_td(
        config,
        data,
        _SetupPolicy(),
        allow_env=False,
        prompt=prompt,
        report=report,
        tdjson_path=tdjson_path,
        interact=interact,
        check=check,
    )
    try:
        try:
            account = td.call(
                {"@type": "getMe"},
                timeout=PUBLICATION_TIMEOUT,
                **({"check": check} if check else {}),
            )
        except TdRequestError as error:
            raise translate_error(error.code, error.message) from None
        except TimeoutError:
            raise VaultError("network", "A TDLib não confirmou a conta autenticada.") from None
        account_id = account.get("id")
        if account.get("@type") != "user" or type(account_id) is not int or account_id <= 0:
            raise VaultError("auth_required", "Não foi possível confirmar a conta autenticada.")
        yield TdlibProvisioningGateway(td, account_id, config_root, data_root)
    finally:
        td.close()
