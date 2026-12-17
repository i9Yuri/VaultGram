"""Política de transporte: nega por padrão e restringe a conta a um conjunto fechado de chats.

Toda requisição ao TDLib passa por `Policy.check` antes de `td_send`. Operações de escrita
só valem para chats na lista permitida. Esta política base nega exclusão, edição e encaminhamento.
"""

from __future__ import annotations

AUTH = {
    "setTdlibParameters",
    "setAuthenticationPhoneNumber",
    "checkAuthenticationCode",
    "setAuthenticationEmailAddress",
    "checkAuthenticationEmailCode",
    "checkAuthenticationPassword",
    "close",
    "getOption",
}
CHAT_BOUND = {"getChat", "getMessage", "getChatHistory", "searchChatMessages", "sendMessage"}
FILE_OPS = {"downloadFile", "deleteFile"}  # deleteFile só apaga cópia local do cache do TDLib
# Continuam negadas aqui. O perfil VaultGram Test tem autorização pontual independente.
PURGE_REQUESTS = {"getMessages", "getMessageProperties", "deleteMessages"}
OTHER = {"getRemoteFile", "getSupergroup"}
CHAT_KEYS = ("chat_id", "from_chat_id")


class Forbidden(Exception):
    pass


class Policy:
    def __init__(
        self,
        allowed_chats: set[int] | None = None,
        allow_logout: bool = False,
        allow_create_channel: bool = False,
    ) -> None:
        self.allowed_chats: set[int] = set(allowed_chats or ())
        self.allowed_files: set[int] = set()
        self.allow_logout = allow_logout
        self.allow_create_channel = allow_create_channel

    def allow_chat(self, chat_id: int) -> None:
        self.allowed_chats.add(chat_id)

    def check(self, req: dict) -> None:
        kind = req["@type"]
        if kind in CHAT_BOUND and "chat_id" not in req:
            raise Forbidden(f"{kind}: chat_id obrigatório")
        self._check_chat_ids(kind, req)
        if kind in AUTH or kind in CHAT_BOUND or kind in OTHER:
            return
        if kind in FILE_OPS:
            if req.get("file_id") not in self.allowed_files:
                raise Forbidden(f"{kind}: arquivo não veio de um chat permitido")
            return
        if kind == "logOut" and self.allow_logout:
            return
        if kind == "createNewSupergroupChat" and self.allow_create_channel:
            return
        raise Forbidden(f"operação não permitida: {kind}")

    def _check_chat_ids(self, kind: str, node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                ids = value if key == "chat_ids" else [value] if key in CHAT_KEYS else []
                for cid in ids:
                    if cid not in self.allowed_chats:
                        raise Forbidden(f"{kind}: chat fora da lista permitida")
                if isinstance(value, dict | list):
                    self._check_chat_ids(kind, value)
        elif isinstance(node, list):
            for item in node:
                self._check_chat_ids(kind, item)

    def harvest(self, response) -> None:
        """Registra ids de arquivos vistos em respostas de chats permitidos."""
        if isinstance(response, dict):
            if response.get("@type") == "file" and "id" in response:
                self.allowed_files.add(response["id"])
            for value in response.values():
                self.harvest(value)
        elif isinstance(response, list):
            for item in response:
                self.harvest(item)
