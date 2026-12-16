import pytest

from vaultgram.core.contracts import StorageIdentity, VaultError
from vaultgram.poc.policy import Forbidden
from vaultgram.transport import provisioning

CHAT = -1_000_000_000_012
MARKER = "VaultGram storage setup v1 " + "a" * 32


class StubTd:
    def __init__(self, policy):
        self.policy = policy
        self.requests = []
        self.group_status = "chatMemberStatusCreator"
        self.public = False
        self.ttl = 0

    def call(self, request, **_):
        self.policy.check(request)
        self.requests.append(request)
        kind = request["@type"]
        if kind == "getMe":
            return {"@type": "user", "id": 98}
        if kind in {"createNewSupergroupChat", "getChat"}:
            return {
                "@type": "chat",
                "id": CHAT,
                "message_auto_delete_time": self.ttl,
                "type": {"@type": "chatTypeSupergroup", "supergroup_id": 12, "is_channel": True},
            }
        if kind == "getSupergroup":
            return {
                "@type": "supergroup",
                "id": 12,
                "is_channel": True,
                "has_linked_chat": False,
                "usernames": {"active_usernames": ["public"] if self.public else []},
                "status": {"@type": self.group_status, "is_member": True},
            }
        if kind == "getSupergroupFullInfo":
            return {"@type": "supergroupFullInfo", "description": MARKER}
        if kind == "getChatHistory":
            return {"messages": []}
        raise AssertionError(request)

    def close(self):
        pass


def test_tdlib_setup_scopes_creation_and_channel_requests(tmp_path, monkeypatch):
    client = []

    def authenticated(_config, _data, policy, **_):
        td = StubTd(policy)
        client.append(td)
        return td

    monkeypatch.setattr(provisioning, "_authenticated_td", authenticated)
    with provisioning.open_provisioning_gateway(tmp_path / "config", tmp_path / "data") as gateway:
        td = client[0]
        assert gateway.account_id == 98
        with pytest.raises(Forbidden):
            td.call({"@type": "getChats"})
        with pytest.raises(Forbidden):
            td.call({"@type": "createNewSupergroupChat", "title": "fora"})
        assert gateway.create_channel("Dados", MARKER) == CHAT
        assert td.requests[-1]["message_auto_delete_time"] == 0
        identity = StorageIdentity("production", CHAT, "files")
        with gateway.open_channel(identity) as (access, transport):
            assert access.description == MARKER
            assert not transport.purge_enabled
            assert not list(transport.documents())
            for request in (
                {"@type": "getChat", "chat_id": CHAT - 1},
                {"@type": "sendMessage", "chat_id": CHAT},
                {"@type": "deleteMessages", "chat_id": CHAT},
                {"@type": "createNewSupergroupChat", "title": "fora"},
            ):
                with pytest.raises(Forbidden):
                    td.call(request)
        with pytest.raises(Forbidden):
            td.call({"@type": "getChat", "chat_id": CHAT})


@pytest.mark.parametrize("flag", ["public", "ttl", "owner"])
def test_tdlib_incompatible_channel_stops_before_reading_history(tmp_path, monkeypatch, flag):
    def authenticated(_config, _data, policy, **_):
        td = StubTd(policy)
        if flag == "public":
            td.public = True
        elif flag == "ttl":
            td.ttl = 86400
        else:
            td.group_status = "chatMemberStatusAdministrator"
        return td

    monkeypatch.setattr(provisioning, "_authenticated_td", authenticated)
    with (
        provisioning.open_provisioning_gateway(tmp_path / "config", tmp_path / "data") as gateway,
        pytest.raises(VaultError) as error,
        gateway.open_channel(StorageIdentity("production", CHAT, "files")),
    ):
        pytest.fail("Canal incompatível foi aberto")
    assert error.value.code == "forbidden"
