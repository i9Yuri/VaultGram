import json

from vaultgram.poc.events import build_caption, document_ref, parse_caption, send_outcome


def test_send_succeeded_maps_pending_to_final_id():
    upd = {"@type": "updateMessageSendSucceeded", "old_message_id": 7, "message": {"id": 9000}}
    assert send_outcome(upd, pending_id=7) == ("ok", 9000)


def test_send_failed_carries_error():
    upd = {
        "@type": "updateMessageSendFailed",
        "old_message_id": 7,
        "error": {"code": 400, "message": "FILE_PARTS_INVALID"},
        "message": {"id": 7},
    }
    assert send_outcome(upd, pending_id=7) == ("fail", "400 FILE_PARTS_INVALID")


def test_send_outcome_ignores_other_messages_and_types():
    other = {"@type": "updateMessageSendSucceeded", "old_message_id": 8, "message": {"id": 1}}
    assert send_outcome(other, pending_id=7) is None
    assert send_outcome({"@type": "updateFile"}, pending_id=7) is None


def test_document_ref_extracts_persistent_ids():
    msg = {
        "id": 9000,
        "chat_id": 42,
        "content": {
            "@type": "messageDocument",
            "document": {
                "file_name": "a.bin",
                "document": {
                    "id": 5,
                    "size": 10,
                    "remote": {"id": "REMOTE", "unique_id": "UNIQ", "is_uploading_completed": True},
                },
            },
        },
    }
    assert document_ref(msg) == {
        "chat_id": 42,
        "message_id": 9000,
        "file_name": "a.bin",
        "size": 10,
        "remote_id": "REMOTE",
        "unique_id": "UNIQ",
        "uploaded": True,
    }


def test_document_ref_none_for_non_document():
    assert document_ref({"id": 1, "chat_id": 1, "content": {"@type": "messageText"}}) is None


def test_caption_roundtrip_and_foreign_caption():
    cap = build_caption("0f" * 16, 1, 3, "ab" * 32)
    assert len(cap) <= 1024
    assert parse_caption(cap) == {"v": 1, "u": "0f" * 16, "i": 1, "n": 3, "h": "ab" * 32}
    assert parse_caption("minha foto") is None
    assert parse_caption("VG1 {quebrado") is None
    assert json.loads(cap[4:])["v"] == 1


def test_manifest_caption_roundtrip():
    from vaultgram.poc.events import build_manifest_caption

    cap = build_manifest_caption("ab" * 16)
    assert parse_caption(cap) == {"v": 1, "t": "m", "u": "ab" * 16}
