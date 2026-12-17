from pathlib import Path

import pytest

from vaultgram.core.contracts import MessageRef, VaultError
from vaultgram.poc.policy import Forbidden
from vaultgram.transport.tdlib import TdlibTransport, VaultTestPolicy, translate_error

CHAT = -1001234
CAPTION = 'VG1 {"v":1,"u":"teste","i":0,"n":1,"h":"abc"}'


def message(mid=100, *, pending=False):
    return {
        "@type": "message",
        "id": mid,
        "chat_id": CHAT,
        "sending_state": {"@type": "messageSendingStatePending"} if pending else None,
        "content": {
            "@type": "messageDocument",
            "caption": {"text": CAPTION},
            "document": {
                "document": {
                    "@type": "file",
                    "id": 5,
                    "size": 3,
                    "local": {"is_downloading_completed": True},
                    "remote": {"unique_id": "unique", "is_uploading_completed": not pending},
                }
            },
        },
    }


class StubTd:
    policy = VaultTestPolicy(CHAT)

    def __init__(self):
        self.requests = []
        self.pages = []
        self.result = message()
        self.progress_observer = None

    def call(self, request, **_):
        self.policy.check(request)
        self.requests.append(request)
        if request["@type"] == "getChatHistory":
            return {"messages": self.pages.pop(0)}
        if request["@type"] == "getMessage":
            return self.result
        if request["@type"] == "sendMessage":
            self.policy.harvest(message(99, pending=True))
            return message(99, pending=True)
        raise AssertionError(request)

    def pump_until(self, predicate, **_):
        assert (
            predicate(
                {
                    "@type": "updateMessageSendSucceeded",
                    "old_message_id": 98,
                    "message": message(101),
                }
            )
            is None
        )
        return predicate(
            {"@type": "updateMessageSendSucceeded", "old_message_id": 99, "message": message()}
        )


def test_tdlib_returns_only_the_final_reference(tmp_path):
    td = StubTd()
    adapter = TdlibTransport(td, CHAT)
    path = tmp_path / "x"
    path.write_bytes(b"abc")
    doc = adapter.send(path, CAPTION, lambda *_: None)
    assert doc.ref.message_id == 100
    assert td.requests[0]["input_message_content"]["document"]["@type"] == "inputDocument"


def test_tdlib_history_pages_are_scoped_and_pending_is_not_resent():
    td = StubTd()
    td.pages = [
        [message(110, pending=True), message(100)],
        [message(100), message(90)],
        [message(90)],
    ]
    adapter = TdlibTransport(td, CHAT)
    assert [doc.ref.message_id for doc in adapter.documents()] == [100, 90]
    assert all(req["chat_id"] == CHAT for req in td.requests)
    td.pages = [[message(110, pending=True)], []]
    with pytest.raises(VaultError) as exc:
        adapter.find(CAPTION)
    assert exc.value.code == "network"


def test_history_failure_by_caption_is_not_a_receipt_for_the_current_send():
    td = StubTd()
    old = message(110, pending=True)
    old["sending_state"] = {"@type": "messageSendingStateFailed"}
    td.pages = [[old], []]
    adapter = TdlibTransport(td, CHAT)
    assert adapter.find(CAPTION) is None


def test_tdlib_rejects_foreign_and_mismatched_refs_before_downloading():
    td = StubTd()
    adapter = TdlibTransport(td, CHAT)
    for ref in (MessageRef(CHAT + 1, 100, "unique"), MessageRef(CHAT, 100, "wrong")):
        with pytest.raises(VaultError):
            adapter.download(ref, CAPTION, Path("unused"), lambda *_: None)
    assert [req["@type"] for req in td.requests] == ["getMessage"]


@pytest.mark.parametrize(
    "req",
    [
        {"@type": "getChat", "chat_id": CHAT + 1},
        {"@type": "deleteMessages", "chat_id": CHAT, "message_ids": [100]},
        {"@type": "createNewSupergroupChat"},
        {"@type": "getSupergroup", "supergroup_id": 999},
        {"@type": "getRemoteFile", "remote_file_id": "x"},
        {"@type": "logOut"},
    ],
)
def test_new_policy_never_grants_remote_destructive_or_global_requests(req):
    with pytest.raises(Forbidden):
        VaultTestPolicy(CHAT).check(req)


def test_flood_wait_structured_and_sanitized():
    error = translate_error(429, "FLOOD_WAIT_42 dados inesperados")
    assert (error.code, error.retry_after) == ("flood_wait", 42)
    assert "dados" not in str(error)
