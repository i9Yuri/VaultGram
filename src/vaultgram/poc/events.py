"""Funções puras para interpretar eventos e mensagens do TDLib (sem I/O)."""

from __future__ import annotations

import json

CAPTION_PREFIX = "VG1 "


def send_outcome(update: dict, pending_id: int) -> tuple[str, int | str] | None:
    """Resultado do envio de uma mensagem pendente: ("ok", id_final) | ("fail", erro)."""
    if update.get("old_message_id") != pending_id:
        return None
    kind = update.get("@type")
    if kind == "updateMessageSendSucceeded":
        return "ok", update["message"]["id"]
    if kind == "updateMessageSendFailed":
        err = update.get("error", {})
        return "fail", f"{err.get('code')} {err.get('message')}"
    return None


def document_ref(message: dict) -> dict | None:
    """Referência persistente de um documento; None se a mensagem não for documento."""
    content = message.get("content", {})
    if content.get("@type") != "messageDocument":
        return None
    doc = content["document"]
    f = doc["document"]
    remote = f.get("remote", {})
    return {
        "chat_id": message["chat_id"],
        "message_id": message["id"],
        "file_name": doc.get("file_name", ""),
        "size": f.get("size", 0),
        "remote_id": remote.get("id", ""),
        "unique_id": remote.get("unique_id", ""),
        "uploaded": bool(remote.get("is_uploading_completed")),
    }


def build_caption(upload_uuid: str, index: int, total: int, sha256_hex: str) -> str:
    payload = {"v": 1, "u": upload_uuid, "i": index, "n": total, "h": sha256_hex}
    return CAPTION_PREFIX + json.dumps(payload, separators=(",", ":"))


def parse_caption(text: str) -> dict | None:
    if not text.startswith(CAPTION_PREFIX):
        return None
    try:
        data = json.loads(text[len(CAPTION_PREFIX) :])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) and data.get("v") == 1 else None


def build_manifest_caption(upload_uuid: str) -> str:
    return CAPTION_PREFIX + json.dumps({"v": 1, "t": "m", "u": upload_uuid}, separators=(",", ":"))
