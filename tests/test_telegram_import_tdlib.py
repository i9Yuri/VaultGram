import hashlib
import json

import pytest

from test_core_tdlib import CHAT, message
from vaultgram.core.contracts import TransferControl, VaultError
from vaultgram.core.remote import copy_caption
from vaultgram.poc.policy import Forbidden
from vaultgram.transport.tdlib import SERVER_ID_UNIT, TdlibTransport, VaultTestPolicy

ORIGIN = -1009876
SOURCE_ID = 12 * SERVER_ID_UNIT
CAPTION = copy_caption("test", "a" * 32, 0, "b" * 64)


class StubImportTd:
    def __init__(self):
        self.policy = VaultTestPolicy(CHAT)
        self.requests = []
        self.protected = False
        self.manifest_path = None
        self.progress_observer = None

    def call(self, request, **_):
        self.policy.check(request)
        self.requests.append(request)
        match request["@type"]:
            case "getChat":
                result = {
                    "@type": "chat",
                    "id": ORIGIN,
                    "title": "Documentos",
                    "type": {"@type": "chatTypeSupergroup"},
                    "has_protected_content": False,
                }
            case "searchChatMessages":
                result = {
                    "@type": "foundChatMessages",
                    "messages": [self.source(), message(SOURCE_ID + SERVER_ID_UNIT)],
                    "next_from_message_id": SOURCE_ID,
                }
            case "getMessage":
                result = self.source()
            case "getMessageProperties":
                result = {
                    "can_be_forwarded": True,
                    "can_be_copied": True,
                    "can_be_saved": True,
                    "has_protected_content_by_other_user": self.protected,
                }
            case "downloadFile":
                result = {
                    "local": {"path": str(self.manifest_path), "is_downloading_completed": True}
                }
            case "sendMessage":
                result = message(20 * SERVER_ID_UNIT, pending=True)
                result["content"]["caption"]["text"] = CAPTION
            case _:
                raise AssertionError(request)
        self.policy.harvest(result)
        return result

    @staticmethod
    def source():
        original = message(SOURCE_ID)
        original.update(chat_id=ORIGIN, date=1234)
        original["content"]["caption"]["text"] = "caption"
        original["content"]["document"].update(file_name="arquivo.txt", mime_type="text/plain")
        return original

    def pump_until(self, predicate, **_):
        result = message(22 * SERVER_ID_UNIT)
        result["content"]["caption"]["text"] = CAPTION
        return predicate(
            {
                "@type": "updateMessageSendSucceeded",
                "old_message_id": 20 * SERVER_ID_UNIT,
                "message": result,
            }
        )


def test_document_search_and_native_copy_use_single_explicit_source():
    td = StubImportTd()
    transport = TdlibTransport(td, CHAT)
    assert transport.resolve_import_source(str(ORIGIN)).title == "Documentos"
    page = transport.import_documents(ORIGIN, "arquivo", 0)
    [entry] = page.documents
    assert (entry.name, entry.size, entry.date, page.next_cursor) == (
        "arquivo.txt",
        3,
        1234,
        SOURCE_ID,
    )
    events = []
    control = TransferControl(lambda *_: None, lambda: None, lambda: events.append("sent"))
    copied = transport.copy_document(entry.ref, entry.caption, entry.size, CAPTION, control)
    assert copied.ref.chat_id == CHAT
    assert copied.ref.message_id == 22 * SERVER_ID_UNIT
    assert events == ["sent"]
    send = td.requests[-1]
    assert send["chat_id"] == CHAT
    assert send["input_message_content"]["@type"] == "inputMessageForwarded"
    assert send["input_message_content"]["from_chat_id"] == ORIGIN
    assert send["input_message_content"]["copy_options"]["send_copy"] is True
    assert send["input_message_content"]["copy_options"]["new_caption"]["text"] == CAPTION
    assert all(
        req["@type"] not in {"downloadFile", "preliminaryUploadFile", "deleteMessages"}
        for req in td.requests
    )
    assert not td.policy.allowed_files
    assert td.policy.allowed_chats == {CHAT}
    for req in td.requests:
        with pytest.raises(Forbidden):
            td.policy.check(req)


def test_protected_content_is_rejected_before_publication():
    td = StubImportTd()
    td.protected = True
    transport = TdlibTransport(td, CHAT)
    [entry] = transport.import_documents(ORIGIN, "", 0).documents
    control = TransferControl(lambda *_: None, lambda: None, lambda: pytest.fail("published"))
    with pytest.raises(VaultError, match="protegido"):
        transport.copy_document(entry.ref, entry.caption, entry.size, CAPTION, control)
    assert all(req["@type"] != "sendMessage" for req in td.requests)


def test_only_selected_manifest_file_has_temporary_source_download_access(tmp_path):
    td = StubImportTd()
    cache = tmp_path / "cache"
    cache.mkdir()
    td.manifest_path = cache / "manifest.json"
    data = b'{"v":1}'
    td.manifest_path.write_bytes(data)
    msg = td.source()
    msg["content"]["caption"]["text"] = "VG1 " + json.dumps(
        {
            "v": 1,
            "t": "manifest",
            "ns": "test",
            "u": "a" * 32,
            "h": hashlib.sha256(data).hexdigest(),
        }
    )
    msg["content"]["document"]["document"]["size"] = len(data)
    td.source = lambda: msg
    transport = TdlibTransport(td, CHAT, cache_dir=cache)
    [expected] = transport.import_documents(ORIGIN, "", 0).documents
    dest = tmp_path / "copy.json"
    transport.read_import_manifest(expected, dest)
    assert dest.read_bytes() == td.manifest_path.read_bytes() == data
    assert [req["@type"] for req in td.requests].count("downloadFile") == 1
    assert not td.policy.allowed_files
    with pytest.raises(Forbidden):
        td.policy.check(td.requests[-1])
