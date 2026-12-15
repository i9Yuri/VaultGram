import json
from pathlib import Path

import pytest

from vaultgram.poc.policy import Policy
from vaultgram.poc.tdlib_poc import Td
from vaultgram.poc.validate import Report, StepSkipped, upload_doc


class _UploadFakeBackend:
    def __init__(self) -> None:
        self.q: list[dict] = []
        self.sent: list[dict] = []

    def td_execute(self, raw):
        return None

    def td_create_client_id(self):
        return 1

    def td_send(self, cid, raw):
        req = json.loads(raw)
        self.sent.append(req)
        extra, kind = req.get("@extra"), req["@type"]
        if kind == "sendMessage":
            self.q.append(
                {
                    "@type": "message",
                    "@extra": extra,
                    "id": 1001,
                    "chat_id": req["chat_id"],
                    "sending_state": {"@type": "messageSendingStatePending"},
                    "content": {
                        "@type": "messageDocument",
                        "document": {
                            "file_name": "a.bin",
                            "document": {"@type": "file", "id": 55, "size": 4},
                        },
                    },
                }
            )
            self.q.append(
                {
                    "@type": "updateMessageSendSucceeded",
                    "old_message_id": 1001,
                    "message": {"id": 2002, "chat_id": req["chat_id"]},
                }
            )
        elif kind == "getMessage":
            self.q.append(
                {
                    "@type": "message",
                    "@extra": extra,
                    "id": req["message_id"],
                    "chat_id": req["chat_id"],
                    "content": {
                        "@type": "messageDocument",
                        "document": {
                            "file_name": "a.bin",
                            "document": {
                                "@type": "file",
                                "id": 55,
                                "size": 4,
                                "remote": {
                                    "id": "REM",
                                    "unique_id": "UNIQ",
                                    "is_uploading_completed": True,
                                },
                            },
                        },
                    },
                }
            )
        else:
            self.q.append({"@type": "ok", "@extra": extra})

    def td_receive(self, timeout):
        return json.dumps(self.q.pop(0)).encode() if self.q else None


def test_upload_doc_uses_official_input_document_schema(tmp_path):
    f = tmp_path / "sample.bin"
    f.write_bytes(b"abcd")
    fake = _UploadFakeBackend()
    td = Td(backend=fake, policy=Policy(allowed_chats={-1001}))

    res = upload_doc(td, -1001, f, "VG1 test")

    assert res["final_id"] == 2002
    send_req = next(r for r in fake.sent if r["@type"] == "sendMessage")
    imc = send_req["input_message_content"]
    assert imc["@type"] == "inputMessageDocument"
    doc = imc["document"]
    assert doc["@type"] == "inputDocument"
    assert doc["disable_content_type_detection"] is True
    assert doc["document"] == {"@type": "inputFileLocal", "path": str(f.resolve())}
    assert Path(doc["document"]["path"]).is_absolute()
    assert imc["caption"] == {"@type": "formattedText", "text": "VG1 test"}


def test_upload_doc_missing_file_raises_before_tdlib(tmp_path):
    fake = _UploadFakeBackend()
    td = Td(backend=fake, policy=Policy(allowed_chats={-1001}))
    with pytest.raises(FileNotFoundError):
        upload_doc(td, -1001, tmp_path / "nope.bin", "cap")
    assert not any(r["@type"] == "sendMessage" for r in fake.sent)


def test_report_marks_dependent_step_skipped_without_keyerror():
    rep = Report()
    state: dict = {}

    def dependent():
        if "single" not in state:
            raise StepSkipped("pré-requisito ausente")
        return {"id": state["single"]["id"]}

    assert rep.run("step_b", dependent) is None
    assert rep.steps["step_b"]["ok"] is False
    assert rep.steps["step_b"]["skipped"] is True
    assert "pré-requisito" in rep.steps["step_b"]["reason"]
