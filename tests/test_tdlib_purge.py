import json
from dataclasses import replace
from threading import Condition, Event, Thread

import pytest

from test_core_tdlib import message
from vaultgram.core.contracts import MessageRef, RemoteDocument, VaultError
from vaultgram.poc.events import build_caption
from vaultgram.poc.policy import Forbidden
from vaultgram.poc.tdlib_poc import Td, TdRequestError
from vaultgram.transport.tdlib import TdlibTransport, VaultTestPolicy

CHAT = -1000000001234
MID = 42 << 20
CAPTION = build_caption("1" * 32, 0, 1, "a" * 64)
DOC = RemoteDocument(MessageRef(CHAT, MID, "unique"), CAPTION, 3)


def volume_message():
    msg = message(MID)
    msg["chat_id"] = CHAT
    msg["content"]["caption"]["text"] = CAPTION
    return msg


class StubTd:
    multiplexed = True

    def __init__(self, *, enabled=True):
        self.policy = VaultTestPolicy(CHAT)
        self.policy.group_id = 1234
        if enabled:
            self.policy._enable_purge()
        self.requests = []
        self.responses = []

    def call(self, request, **kwargs):
        self.policy.check(request)
        self.requests.append(request)
        expected, reply = self.responses.pop(0)
        assert request["@type"] == expected
        if isinstance(reply, BaseException):
            raise reply
        return reply


def lookup(msg=None):
    return ("getMessages", {"@type": "messages", "messages": [msg]})


def permission(allowed=True):
    return (
        "getMessageProperties",
        {"@type": "messageProperties", "can_be_deleted_for_all_users": allowed},
    )


def delete_reply(reply=None):
    return ("deleteMessages", {"@type": "ok"} if reply is None else reply)


def execute(adapter, doc=DOC):
    with adapter._authorize_purge_volume(doc, lambda: None):
        adapter.delete_document(doc)


def assert_code(code, fn, *args):
    with pytest.raises(VaultError) as exc:
        fn(*args)
    assert exc.value.code == code


def test_exact_authorized_document_and_idempotent_confirmation():
    td = StubTd()
    transport = TdlibTransport(td, CHAT)
    td.responses = [lookup(volume_message()), permission(), delete_reply(), lookup(), lookup()]
    execute(transport)
    assert transport.get_document(CHAT, MID) is None
    execute(transport)
    assert [req for req in td.requests if req["@type"] == "deleteMessages"] == [
        {"@type": "deleteMessages", "chat_id": CHAT, "message_ids": [MID], "revoke": True}
    ]


def test_default_denies_and_lookup_does_not_authorize_deletion():
    td = StubTd(enabled=False)
    transport = TdlibTransport(td, CHAT)
    assert not transport.purge_enabled
    assert_code("purge_unsupported", execute, transport)
    assert not td.requests

    td.policy._enable_purge()
    td.responses = [lookup(volume_message())]
    assert transport.get_document(CHAT, MID) == DOC
    assert_code("forbidden", transport.delete_document, DOC)
    with pytest.raises(Forbidden):
        td.call({"@type": "deleteMessages", "chat_id": CHAT, "message_ids": [MID], "revoke": True})
    assert len(td.requests) == 1


@pytest.mark.parametrize(
    "ref", [MessageRef(CHAT - 1, MID, "unique"), MessageRef(CHAT, MID + 1, "unique")]
)
def test_invalid_and_foreign_refs_make_no_requests(ref):
    td = StubTd()
    transport = TdlibTransport(td, CHAT)
    assert_code("remote_identity", execute, transport, replace(DOC, ref=ref))
    assert_code("remote_identity", transport.get_document, ref.chat_id, ref.message_id)
    assert not td.requests


def test_metadata_and_mismatched_document_cannot_be_deleted():
    td = StubTd()
    transport = TdlibTransport(td, CHAT)
    metadata = replace(DOC, caption='VG1 {"v":1,"t":"ops","ns":"teste","u":"1-","h":"x"}')
    assert_code("remote_identity", execute, transport, metadata)
    assert not td.requests
    td.responses = [lookup(volume_message())]
    assert_code(
        "remote_identity", execute, transport, replace(DOC, ref=replace(DOC.ref, unique_id="other"))
    )
    assert len(td.requests) == 1


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (permission(False), "forbidden"),
        (
            (
                "getMessageProperties",
                TdRequestError("getMessageProperties", 403, "CHAT_ADMIN_REQUIRED"),
            ),
            "forbidden",
        ),
        (("getMessageProperties", TimeoutError()), "network"),
        (("getMessageProperties", {"@type": "ok"}), "delete_unconfirmed"),
    ],
)
def test_permission_or_network_cannot_authorize_delete(response, code):
    td = StubTd()
    transport = TdlibTransport(td, CHAT)
    td.responses = [lookup(volume_message()), response]
    assert_code(code, execute, transport)
    assert not any(req["@type"] == "deleteMessages" for req in td.requests)


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (TimeoutError(), "network"),
        ({"@type": "message"}, "delete_unconfirmed"),
        (TdRequestError("deleteMessages", 400, "MESSAGE_DELETE_FORBIDDEN"), "forbidden"),
    ],
)
def test_optimistic_cache_miss_after_uncertain_delete_is_not_confirmation(reply, code):
    td = StubTd()
    transport = TdlibTransport(td, CHAT)
    td.responses = [lookup(volume_message()), permission(), delete_reply(reply), lookup(), lookup()]
    assert_code(code, execute, transport)
    assert_code("delete_unconfirmed", transport.get_document, CHAT, MID)
    assert_code("delete_unconfirmed", execute, transport)
    assert sum(req["@type"] == "deleteMessages" for req in td.requests) == 1
    reopened = StubTd()
    reopened.responses = [lookup()]
    assert_code("delete_unconfirmed", TdlibTransport(reopened, CHAT).reconcile_document, CHAT, MID)


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (TdRequestError("getMessages", 404, "Message not found"), "delete_unconfirmed"),
        (TdRequestError("getMessages", 403, "CHANNEL_PRIVATE"), "forbidden"),
        (TdRequestError("getMessages", 500, "Network"), "network"),
        ({"@type": "messages", "messages": []}, "delete_unconfirmed"),
        ({"@type": "messages", "messages": [None, None]}, "delete_unconfirmed"),
    ],
)
def test_only_exact_null_from_clean_get_messages_confirms_absence(reply, code):
    td = StubTd()
    transport = TdlibTransport(td, CHAT)
    td.responses = [("getMessages", reply), lookup()]
    assert_code(code, transport.get_document, CHAT, MID)
    assert transport.get_document(CHAT, MID) is None


class WireStub:
    def __init__(self):
        self.responses = {}
        self.queue = []
        self.requests = []
        self.waiting = Event()
        self.chat_request = None
        self.condition = Condition()

    def td_execute(self, _):
        pass

    def td_create_client_id(self):
        return 1

    def td_send(self, _, raw):
        req = json.loads(raw)
        kind = req["@type"]
        if kind == "getOption":
            return
        with self.condition:
            self.requests.append(req)
            if kind == "getChat":
                self.chat_request = req
                self.waiting.set()
            else:
                self.queue.append({**self.responses[kind].pop(0), "@extra": req["@extra"]})
                if kind == "deleteMessages":
                    self.queue.append(
                        {"@type": "chat", "id": CHAT, "@extra": self.chat_request["@extra"]}
                    )
            self.condition.notify_all()

    def td_receive(self, timeout):
        with self.condition:
            self.condition.wait_for(lambda: self.queue, timeout)
            return json.dumps(self.queue.pop(0)).encode() if self.queue else None


def test_adapter_uses_multiplexed_client_and_correlated_ack():
    backend = WireStub()
    backend.responses = {
        "getMessages": [lookup(volume_message())[1], lookup()[1]],
        "getMessageProperties": [permission()[1]],
        "deleteMessages": [delete_reply()[1]],
    }
    policy = VaultTestPolicy(CHAT)
    policy.group_id = 1234
    policy._enable_purge()
    send = backend.td_send

    def check_file_scope(cid, raw):
        if json.loads(raw)["@type"] == "getMessageProperties":
            assert 5 not in policy.allowed_files
        send(cid, raw)

    backend.td_send = check_file_scope
    td = Td(backend=backend, policy=policy)
    transport = TdlibTransport(td, CHAT)
    received = []
    reader = Thread(
        target=lambda: received.append(td.call({"@type": "getChat", "chat_id": CHAT}, timeout=3))
    )
    reader.start()
    try:
        assert backend.waiting.wait(2)
        execute(transport)
        assert transport.get_document(CHAT, MID) is None
    finally:
        reader.join(4)
    assert [(reply["@type"], reply["id"]) for reply in received] == [("chat", CHAT)]
    assert len({req["@extra"] for req in backend.requests}) == 5


def test_after_interruption_positive_presence_can_be_revalidated_and_retried():
    td = StubTd()
    transport = TdlibTransport(td, CHAT)
    td.responses = [lookup(volume_message()), permission(), delete_reply(TimeoutError())]
    assert_code("network", execute, transport)
    td.responses = [
        lookup(volume_message()),
        lookup(volume_message()),
        permission(),
        delete_reply(),
        lookup(),
    ]
    assert transport.reconcile_document(CHAT, MID) == DOC
    execute(transport)
    assert transport.reconcile_document(CHAT, MID) is None


def test_scoped_policy_never_accepts_bulk_or_non_revoking_requests():
    td = StubTd()
    transport = TdlibTransport(td, CHAT)
    with transport._authorize_purge_volume(DOC, lambda: None):
        for args in (
            {"chat_id": CHAT - 1, "message_ids": [MID], "revoke": True},
            {"chat_id": CHAT, "message_ids": [MID, MID + (1 << 20)], "revoke": True},
            {"chat_id": CHAT, "message_ids": [MID + (1 << 20)], "revoke": True},
            {"chat_id": CHAT, "message_ids": [MID], "revoke": False},
        ):
            request = {"@type": "deleteMessages", **args}
            with td.policy._permit_purge_request(request), pytest.raises(Forbidden):
                td.call(request)
    assert not td.requests
