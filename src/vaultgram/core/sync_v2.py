"""Fundação de sincronização multidispositivo v2: identidade, JSON canônico, legendas e codec."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any

from vaultgram.poc.events import parse_caption

from .contracts import (
    MAX_VOLUME,
    STORAGE_PROTOCOL_VERSION,
    SYNC_PROTOCOL_VERSION,
    SyncCheckpoint,
    SyncEvent,
    SyncFence,
    VaultError,
)

MAX_METADATA_BYTES = 16 << 20
MAX_OPS_PER_EVENT = 512
MAX_NAME_CODEPOINTS = 255
MAX_LABEL_CODEPOINTS = 64
MAX_EXTENSION_CODEPOINTS = 16
INT64_BOUND = 2**63

NAMESPACE_RE = re.compile(r"^[a-z0-9_-]{1,40}$")
ID_RE = re.compile(r"^[0-9a-f]{32}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

SYNC_MODES = frozenset({"single", "multi"})
DEVICE_STATUSES = frozenset({"active", "quarantined", "forked", "retired"})
SIMPLE_NODE_OPS = frozenset({"trash", "restore", "open", "abandon_upload"})
DEVICE_TARGET_OPS = frozenset({"writer", "retire"})
STATE_KEYS = frozenset({"conflicts", "devices", "mode", "nodes", "tombstones", "writer"})
STATE_NODE_KEYS = frozenset(
    {
        "id",
        "parent_id",
        "kind",
        "name",
        "size",
        "sha256",
        "mime",
        "favorite",
        "trashed_at",
        "created_at",
        "modified_at",
        "opened_at",
        "source_created_at",
        "source_modified_at",
        "telegram_message_at",
        "integrity",
        "manifest",
        "rev",
        "content_rev",
    }
)
TOMBSTONE_KEYS = frozenset({"msg", "parent", "volumes"})
DEVICE_RECORD_KEYS = frozenset({"hello_msg", "dseq", "last_op", "ack_base", "status"})
CONFLICT_KEYS = frozenset({"msg", "index", "code", "node", "detail"})
EVENT_KEYS = frozenset({"v", "t", "ns", "op_id", "device", "dseq", "dprev", "base", "at", "ops"})
CHECKPOINT_KEYS = frozenset(
    {"v", "t", "ns", "op_id", "device", "upto", "fence", "state", "state_hash"}
)
FENCE_KEYS = frozenset({"v", "seq", "prev", "token", "op", "device", "genesis_hash"})


def _has_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _is_int64(value: object) -> bool:
    return type(value) is int and abs(value) < INT64_BOUND


def _is_positive_int64(value: object) -> bool:
    return type(value) is int and 1 <= value < INT64_BOUND


def _is_nonneg_int64(value: object) -> bool:
    return type(value) is int and 0 <= value < INT64_BOUND


def _is_id(value: object) -> bool:
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and HEX64_RE.fullmatch(value) is not None


def _is_namespace(value: object) -> bool:
    return isinstance(value, str) and NAMESPACE_RE.fullmatch(value) is not None


def _is_optional_id(value: object) -> bool:
    return value is None or _is_id(value)


def _require_exact_keys(obj: Mapping[str, Any], expected: frozenset[str], label: str) -> None:
    if set(obj.keys()) != expected:
        raise VaultError("integrity", f"Campos inválidos em {label}.")


def validate_name(name: str) -> str:
    """Valida nome de nó por pontos de código Unicode (NFC/Android compatível)."""
    if (
        not isinstance(name, str)
        or not name.strip()
        or name in {".", ".."}
        or any(ch in name for ch in ("/", "\\", "\0"))
        or _has_surrogate(name)
        or len(name) > MAX_NAME_CODEPOINTS
    ):
        raise VaultError("invalid_name", "Nome inválido.")
    return name


def name_key(name: str) -> str:
    """Chave de colisão determinística: NFC + full Unicode casefold."""
    return unicodedata.normalize("NFC", validate_name(name)).casefold()


def split_name(name: str) -> tuple[str, str]:
    """Separa stem e extensão segundo §7.4 (contagem por pontos de código Unicode)."""
    validate_name(name)
    idx = name.rfind(".")
    if idx > 0 and len(name) - idx <= MAX_EXTENSION_CODEPOINTS:
        return name[:idx], name[idx:]
    return name, ""


def collision_candidate_name(name: str, k: int) -> str:
    """Gera o candidato k (>= 2) para resolução de colisão de nome na mesma pasta (§7.4)."""
    if type(k) is not int or k < 2:
        raise VaultError("invalid_name", "Índice de colisão inválido.")
    stem, ext = split_name(name)
    suffix = f" ({k})"
    max_stem = MAX_NAME_CODEPOINTS - len(suffix) - len(ext)
    if max_stem < 0:
        raise VaultError("invalid_name", "Extensão excede limite para sufixo de colisão.")
    return stem[:max_stem] + suffix + ext


def conflict_copy_name(name: str, device_id: str) -> str:
    """Gera o nome de cópia de conflito de conteúdo (§7.2)."""
    if not _is_id(device_id):
        raise VaultError("integrity", "Identificador de dispositivo inválido.")
    stem, ext = split_name(name)
    suffix = f" (conflito {device_id[:6]})"
    max_stem = MAX_NAME_CODEPOINTS - len(suffix) - len(ext)
    if max_stem < 0:
        raise VaultError("invalid_name", "Extensão excede limite para nome de conflito.")
    return stem[:max_stem] + suffix + ext


def derive(tag: str, op_id: str, k: int) -> str:
    """Derivação determinística de ID de 32 hex (§5.6)."""
    if (
        not isinstance(tag, str)
        or not tag
        or not tag.isascii()
        or ":" in tag
        or _has_surrogate(tag)
    ):
        raise VaultError("integrity", "Tag de derivação inválida.")
    if not _is_id(op_id):
        raise VaultError("integrity", "op_id inválido para derivação.")
    if type(k) is not int or k < 0:
        raise VaultError("integrity", "Índice k inválido para derivação.")
    raw = f"vaultgram:{tag}:{op_id}:{k}".encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def derive_collision_id(op_id: str, k: int) -> str:
    """ID derivado para colisão de ID na criação (§7.1)."""
    return derive("collision", op_id, k)


def derive_conflict_id(op_id: str, k: int) -> str:
    """ID derivado para cópia de conflito de conteúdo (§7.2)."""
    return derive("conflict", op_id, k)


def _validate_canonical_value(value: Any) -> None:
    if value is None or type(value) is bool:
        return
    if type(value) is int:
        if abs(value) >= INT64_BOUND:
            raise VaultError("integrity", "Inteiro fora do intervalo de 64 bits.")
        return
    if type(value) is str:
        if _has_surrogate(value):
            raise VaultError("integrity", "Surrogate isolado proibido em JSON canônico.")
        return
    if type(value) is list:
        for item in value:
            _validate_canonical_value(item)
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str or not key.isascii() or _has_surrogate(key):
                raise VaultError("integrity", "Chave JSON não ASCII proibida.")
            _validate_canonical_value(item)
        return
    raise VaultError("integrity", f"Tipo não permitido em JSON canônico: {type(value).__name__}.")


def encode_canonical(value: Mapping[str, Any]) -> str:
    """Serializa objeto JSON na forma canônica de §5.1."""
    if type(value) is not dict:
        raise VaultError("integrity", "A raiz do JSON canônico deve ser um objeto.")
    _validate_canonical_value(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def encode_canonical_bytes(value: Mapping[str, Any]) -> bytes:
    """Retorna bytes UTF-8 sem BOM do JSON canônico, validando o limite de 16 MiB."""
    raw = encode_canonical(value).encode("utf-8")
    if len(raw) > MAX_METADATA_BYTES:
        raise VaultError("metadata_size", "Documento canônico excede o limite de 16 MiB.")
    return raw


def decode_canonical_json(raw: bytes | str) -> dict[str, Any]:
    """Desserializa e valida estritamente um objeto JSON conforme §5.1."""
    if isinstance(raw, bytes):
        if len(raw) == 0 or len(raw) > MAX_METADATA_BYTES:
            raise VaultError("integrity", "Tamanho do documento JSON fora dos limites.")
        if raw.startswith(b"\xef\xbb\xbf"):
            raise VaultError("integrity", "BOM UTF-8 não permitido em JSON canônico.")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise VaultError("integrity", "UTF-8 inválido no documento JSON.") from None
    elif isinstance(raw, str):
        encoded = raw.encode("utf-8", errors="surrogatepass")
        if len(encoded) == 0 or len(encoded) > MAX_METADATA_BYTES:
            raise VaultError("integrity", "Tamanho do documento JSON fora dos limites.")
        if raw.startswith("\ufeff"):
            raise VaultError("integrity", "BOM UTF-8 não permitido em JSON canônico.")
        text = raw
    else:
        raise VaultError("integrity", "Entrada inválida para JSON canônico.")

    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, val in pairs:
            if not key.isascii() or _has_surrogate(key):
                raise VaultError("integrity", "Chave JSON não ASCII proibida.")
            if key in result:
                raise VaultError("integrity", f"Chave JSON duplicada: {key}.")
            result[key] = val
        return result

    def _parse_int(token: str) -> int:
        if token == "-0":
            raise VaultError("integrity", "Número -0 proibido em JSON canônico.")
        val = int(token)
        if abs(val) >= INT64_BOUND:
            raise VaultError("integrity", "Inteiro fora do intervalo de 64 bits.")
        return val

    def _reject_float(_token: str) -> Any:
        raise VaultError("integrity", "Números decimais ou com expoente são proibidos.")

    def _reject_constant(_token: str) -> Any:
        raise VaultError("integrity", "Constantes numéricas não finitas são proibidas.")

    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_pairs_hook,
            parse_int=_parse_int,
            parse_float=_reject_float,
            parse_constant=_reject_constant,
        )
    except VaultError:
        raise
    except (ValueError, RecursionError):
        raise VaultError("integrity", "JSON inválido.") from None

    if type(parsed) is not dict:
        raise VaultError("integrity", "A raiz do JSON canônico deve ser um objeto.")
    _validate_canonical_value(parsed)
    return parsed


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def event_caption(namespace: str, op_id: str, digest: str) -> str:
    """Gera legenda VG1 determinística para evento v2 (§5.2)."""
    if not _is_namespace(namespace) or not _is_id(op_id) or not _is_hex64(digest):
        raise VaultError("integrity", "Parâmetros inválidos para legenda de evento.")
    return "VG1 " + encode_canonical(
        {
            "v": STORAGE_PROTOCOL_VERSION,
            "t": "ev",
            "ns": namespace,
            "u": op_id,
            "h": digest,
        }
    )


def checkpoint_caption(namespace: str, upto: int, op_id: str, digest: str) -> str:
    """Gera legenda VG1 determinística para checkpoint v2 (§5.2)."""
    if (
        not _is_namespace(namespace)
        or not _is_positive_int64(upto)
        or not _is_id(op_id)
        or not _is_hex64(digest)
    ):
        raise VaultError("integrity", "Parâmetros inválidos para legenda de checkpoint.")
    return "VG1 " + encode_canonical(
        {
            "v": STORAGE_PROTOCOL_VERSION,
            "t": "ckpt",
            "ns": namespace,
            "u": f"{upto}-{op_id}",
            "h": digest,
        }
    )


def fence_caption(namespace: str, seq: int, token: str, digest: str) -> str:
    """Gera legenda VG1 determinística para barreira v1→v2 (§10.1)."""
    if (
        not _is_namespace(namespace)
        or not _is_positive_int64(seq)
        or not _is_id(token)
        or not _is_hex64(digest)
    ):
        raise VaultError("integrity", "Parâmetros inválidos para legenda de barreira.")
    return "VG1 " + encode_canonical(
        {
            "v": STORAGE_PROTOCOL_VERSION,
            "t": "ops",
            "ns": namespace,
            "u": f"{seq}-{token}",
            "h": digest,
        }
    )


def verify_caption(
    caption: str,
    raw_body: bytes,
    *,
    expected_kind: str,
    expected_ns: str,
) -> dict[str, Any]:
    """Valida e recompõe a legenda VG1 byte a byte a partir do corpo (§5.2)."""
    if not isinstance(caption, str) or not isinstance(raw_body, bytes):
        raise VaultError("integrity", "Legenda ou corpo inválido.")
    if not 0 < len(raw_body) <= MAX_METADATA_BYTES:
        raise VaultError("integrity", "Tamanho do corpo fora dos limites.")
    cap = parse_caption(caption)
    if cap is None:
        raise VaultError("integrity", "Legenda VG1 inválida.")
    if set(cap.keys()) != {"v", "t", "ns", "u", "h"}:
        raise VaultError("integrity", "Chaves inesperadas na legenda VG1.")
    if cap["v"] != STORAGE_PROTOCOL_VERSION or cap["t"] != expected_kind:
        raise VaultError("integrity", "Tipo ou versão da legenda divergente.")
    if cap["ns"] != expected_ns or not _is_namespace(expected_ns):
        raise VaultError("integrity", "Namespace da legenda divergente.")
    digest = sha256_hex(raw_body)
    if cap["h"] != digest:
        raise VaultError("integrity", "Hash do corpo diverge da legenda.")
    u = cap["u"]
    if not isinstance(u, str):
        raise VaultError("integrity", "Identificador u da legenda inválido.")
    if expected_kind == "ev":
        recomposed = event_caption(expected_ns, u, digest)
    elif expected_kind == "ckpt":
        parts = u.split("-", 1)
        if len(parts) != 2 or not parts[0].isdigit():
            raise VaultError("integrity", "Identificador u de checkpoint inválido.")
        upto = int(parts[0])
        recomposed = checkpoint_caption(expected_ns, upto, parts[1], digest)
    elif expected_kind == "ops":
        parts = u.split("-", 1)
        if len(parts) != 2 or not parts[0].isdigit():
            raise VaultError("integrity", "Identificador u de barreira inválido.")
        seq = int(parts[0])
        recomposed = fence_caption(expected_ns, seq, parts[1], digest)
    else:
        raise VaultError("integrity", "Tipo de legenda não suportado.")
    if caption != recomposed:
        raise VaultError("integrity", "Legenda não está na forma canônica esperada.")
    return cap


def _validate_manifest_structure(raw: Any, *, chat_id: int | None = None) -> None:
    """Valida a estrutura do manifesto v1 embutido (§1.1 e §5.5)."""
    if type(raw) is not dict or raw.get("v") != 1 or raw.get("type") != "file":
        raise VaultError("integrity", "Versão ou tipo de manifesto inválido.")
    required = ("v", "type", "id", "size", "sha256", "volume_size", "volumes")
    if any(k not in raw for k in required):
        raise VaultError("integrity", "Campos obrigatórios ausentes no manifesto.")
    node_id = raw["id"]
    size = raw["size"]
    digest = raw["sha256"]
    limit = raw["volume_size"]
    volumes = raw["volumes"]
    single = raw.get("storage") == "telegram"
    imported = "import_key" in raw
    if not (
        _is_id(node_id)
        and (digest is None if single else _is_hex64(digest))
        and _is_nonneg_int64(size)
        and type(limit) is int
        and 0 < limit <= MAX_VOLUME
        and type(volumes) is list
        and len(volumes) == (1 if single else (size + limit - 1) // limit)
        and ("storage" not in raw or (single and imported))
    ):
        raise VaultError("integrity", "Estrutura do manifesto inválida.")
    if imported:
        tg_date = raw.get("telegram_date")
        if not (
            _is_hex64(raw.get("import_key"))
            and _is_namespace(raw.get("import_ns"))
            and (tg_date is None or (type(tg_date) is int and 0 < tg_date < 2**31))
        ):
            raise VaultError("integrity", "Metadados de importação do manifesto inválidos.")
    seen_msgs: set[int] = set()
    for index, volume in enumerate(volumes):
        if type(volume) is not dict:
            raise VaultError("integrity", "Volume de manifesto inválido.")
        vol_chat = volume.get("chat")
        if not (
            type(volume.get("i")) is int
            and volume["i"] == index
            and type(volume.get("size")) is int
            and volume["size"] == (size if single else min(limit, size - index * limit))
            and (volume.get("sha256") is None if single else _is_hex64(volume.get("sha256")))
            and _is_int64(vol_chat)
            and vol_chat != 0
            and (chat_id is None or vol_chat == chat_id)
            and _is_positive_int64(volume.get("msg"))
            and volume["msg"] not in seen_msgs
            and isinstance(volume.get("uid"), str)
            and bool(volume["uid"])
        ):
            raise VaultError("integrity", "Referência de volume no manifesto inválida.")
        seen_msgs.add(volume["msg"])
    for key in ("src_created_ns", "src_modified_ns"):
        val = raw.get(key)
        if val is not None and not _is_int64(val):
            raise VaultError("integrity", "Timestamp de origem no manifesto inválido.")


def validate_operation(raw: Any, *, chat_id: int | None = None) -> dict[str, Any]:
    """Valida uma operação individual segundo o esquema de §5.4 e §5.5."""
    if type(raw) is not dict or not isinstance(raw.get("op"), str):
        raise VaultError("integrity", "Operação inválida.")
    op = raw["op"]
    if op == "hello":
        _require_exact_keys(raw, frozenset({"op", "label"}), "op hello")
        label = raw["label"]
        if not isinstance(label, str) or _has_surrogate(label) or len(label) > MAX_LABEL_CODEPOINTS:
            raise VaultError("integrity", "Label de hello inválido.")
    elif op == "mkdir":
        _require_exact_keys(raw, frozenset({"op", "node", "parent", "name"}), "op mkdir")
        if not _is_id(raw["node"]) or not _is_optional_id(raw["parent"]):
            raise VaultError("integrity", "Identificadores inválidos em mkdir.")
        validate_name(raw["name"])
    elif op == "put_file":
        _require_exact_keys(
            raw,
            frozenset(
                {
                    "op",
                    "node",
                    "parent",
                    "name",
                    "mime",
                    "manifest",
                    "integrity",
                    "telegram_message_at",
                }
            ),
            "op put_file",
        )
        if not _is_id(raw["node"]) or not _is_optional_id(raw["parent"]):
            raise VaultError("integrity", "Identificadores inválidos em put_file.")
        validate_name(raw["name"])
        if raw["mime"] is not None and (
            not isinstance(raw["mime"], str) or _has_surrogate(raw["mime"])
        ):
            raise VaultError("integrity", "MIME inválido em put_file.")
        if raw["integrity"] not in {"known", "unknown"}:
            raise VaultError("integrity", "Integridade inválida em put_file.")
        tg_at = raw["telegram_message_at"]
        if tg_at is not None and not _is_int64(tg_at):
            raise VaultError("integrity", "telegram_message_at inválido em put_file.")
        _validate_manifest_structure(raw["manifest"], chat_id=chat_id)
    elif op == "set_content":
        _require_exact_keys(raw, frozenset({"op", "node", "expect", "manifest"}), "op set_content")
        if not _is_id(raw["node"]) or not isinstance(raw["expect"], str):
            raise VaultError("integrity", "Campos inválidos em set_content.")
        _validate_manifest_structure(raw["manifest"], chat_id=chat_id)
    elif op == "rename":
        _require_exact_keys(raw, frozenset({"op", "node", "name"}), "op rename")
        if not _is_id(raw["node"]):
            raise VaultError("integrity", "Identificador inválido em rename.")
        validate_name(raw["name"])
    elif op == "move":
        _require_exact_keys(raw, frozenset({"op", "node", "parent"}), "op move")
        if not _is_id(raw["node"]) or not _is_optional_id(raw["parent"]):
            raise VaultError("integrity", "Identificadores inválidos em move.")
    elif op in SIMPLE_NODE_OPS:
        _require_exact_keys(raw, frozenset({"op", "node"}), f"op {op}")
        if not _is_id(raw["node"]):
            raise VaultError("integrity", f"Identificador inválido em {op}.")
    elif op == "favorite":
        _require_exact_keys(raw, frozenset({"op", "node", "value"}), "op favorite")
        if not _is_id(raw["node"]) or type(raw["value"]) is not bool:
            raise VaultError("integrity", "Campos inválidos em favorite.")
    elif op == "record_hash":
        _require_exact_keys(raw, frozenset({"op", "node", "expect", "sha256"}), "op record_hash")
        if (
            not _is_id(raw["node"])
            or not isinstance(raw["expect"], str)
            or not _is_hex64(raw["sha256"])
        ):
            raise VaultError("integrity", "Campos inválidos em record_hash.")
    elif op == "purge":
        _require_exact_keys(raw, frozenset({"op", "nodes", "expect"}), "op purge")
        nodes = raw["nodes"]
        expect = raw["expect"]
        if type(nodes) is not list or not nodes or type(expect) is not dict:
            raise VaultError("integrity", "Campos inválidos em purge.")
        if not all(_is_id(item) for item in nodes):
            raise VaultError("integrity", "IDs inválidos em purge.nodes.")
        if len(set(nodes)) != len(nodes) or nodes != sorted(nodes):
            raise VaultError("integrity", "purge.nodes deve conter IDs únicos em ordem crescente.")
        if set(expect.keys()) != set(nodes) or not all(
            isinstance(val, str) for val in expect.values()
        ):
            raise VaultError(
                "integrity", "purge.expect deve corresponder exatamente a purge.nodes."
            )
    elif op == "ack":
        _require_exact_keys(raw, frozenset({"op"}), "op ack")
    elif op in DEVICE_TARGET_OPS:
        _require_exact_keys(raw, frozenset({"op", "device"}), f"op {op}")
        if not _is_id(raw["device"]):
            raise VaultError("integrity", f"Dispositivo inválido em {op}.")
    elif op == "mode":
        _require_exact_keys(raw, frozenset({"op", "value"}), "op mode")
        if raw["value"] not in SYNC_MODES:
            raise VaultError("integrity", "Modo de sincronização inválido.")
    else:
        raise VaultError("unsupported_op", f"Operação desconhecida: {op}.")
    return dict(raw)


def validate_event_dict(raw: Mapping[str, Any], *, chat_id: int | None = None) -> SyncEvent:
    """Valida um envelope de evento v2 segundo §5.3–§5.5."""
    if not isinstance(raw, Mapping):
        raise VaultError("integrity", "Envelope de evento deve ser um objeto.")
    _require_exact_keys(raw, EVENT_KEYS, "evento v2")
    if raw["v"] != SYNC_PROTOCOL_VERSION or raw["t"] != "ev":
        raise VaultError("integrity", "Versão ou tipo de evento v2 inválido.")
    if not _is_namespace(raw["ns"]):
        raise VaultError("integrity", "Namespace de evento inválido.")
    if not _is_id(raw["op_id"]) or not _is_id(raw["device"]):
        raise VaultError("integrity", "op_id ou device inválido no evento.")
    if not _is_positive_int64(raw["dseq"]):
        raise VaultError("integrity", "dseq inválido no evento.")
    dprev = raw["dprev"]
    if not (dprev == "" or _is_id(dprev)):
        raise VaultError("integrity", "dprev inválido no evento.")
    if not _is_positive_int64(raw["base"]):
        raise VaultError("integrity", "base inválida no evento.")
    if not _is_int64(raw["at"]):
        raise VaultError("integrity", "Timestamp at inválido no evento.")
    ops = raw["ops"]
    if type(ops) is not list or not (1 <= len(ops) <= MAX_OPS_PER_EVENT):
        raise VaultError("integrity", "Lista ops inválida no evento.")
    validated_ops = tuple(validate_operation(item, chat_id=chat_id) for item in ops)
    op_names = [item["op"] for item in validated_ops]
    if "purge" in op_names and len(validated_ops) != 1:
        raise VaultError("integrity", "purge deve ser a única operação do evento.")
    if "hello" in op_names and (len(validated_ops) != 1 or raw["dseq"] != 1 or dprev != ""):
        raise VaultError("integrity", "hello deve ser a única operação do evento dseq=1.")
    return SyncEvent(
        v=2,
        t="ev",
        ns=raw["ns"],
        op_id=raw["op_id"],
        device=raw["device"],
        dseq=raw["dseq"],
        dprev=dprev,
        base=raw["base"],
        at=raw["at"],
        ops=validated_ops,
    )


def event_to_dict(event: SyncEvent | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(event, SyncEvent):
        data = asdict(event)
        data["ops"] = [dict(op) for op in event.ops]
        return data
    if isinstance(event, Mapping):
        return dict(event)
    raise VaultError("integrity", "Evento inválido.")


def encode_event(
    event: SyncEvent | Mapping[str, Any], *, chat_id: int | None = None
) -> tuple[bytes, str]:
    """Valida e serializa evento v2 em (bytes_canonicos, legenda_vg1)."""
    validated = validate_event_dict(event_to_dict(event), chat_id=chat_id)
    payload = event_to_dict(validated)
    raw = encode_canonical_bytes(payload)
    caption = event_caption(validated.ns, validated.op_id, sha256_hex(raw))
    return raw, caption


def decode_event(
    raw_body: bytes | str,
    *,
    caption: str | None = None,
    expected_ns: str | None = None,
    chat_id: int | None = None,
) -> SyncEvent:
    """Desserializa e valida um evento v2, conferindo legenda VG1 quando fornecida."""
    raw_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    parsed = decode_canonical_json(raw_body)
    event = validate_event_dict(parsed, chat_id=chat_id)
    if expected_ns is not None and event.ns != expected_ns:
        raise VaultError("integrity", "Namespace do evento diverge do esperado.")
    if caption is not None:
        cap = verify_caption(
            caption,
            raw_bytes,
            expected_kind="ev",
            expected_ns=expected_ns or event.ns,
        )
        if cap["u"] != event.op_id:
            raise VaultError("integrity", "op_id do evento diverge da legenda.")
    return event


def canonical_state_payload(state: Mapping[str, Any]) -> dict[str, Any]:
    """Valida e normaliza a estrutura de estado de §5.6 para cálculo determinístico de hash."""
    if not isinstance(state, Mapping):
        raise VaultError("integrity", "Estado deve ser um objeto.")
    _require_exact_keys(state, STATE_KEYS, "estado v2")

    mode = state["mode"]
    if mode not in SYNC_MODES:
        raise VaultError("integrity", "Modo inválido no estado.")
    writer = state["writer"]
    if writer is not None and not _is_id(writer):
        raise VaultError("integrity", "Writer inválido no estado.")

    raw_nodes = state["nodes"]
    if not isinstance(raw_nodes, Sequence) or isinstance(raw_nodes, (str, bytes)):
        raise VaultError("integrity", "Lista de nós inválida no estado.")
    nodes: list[dict[str, Any]] = []
    seen_node_ids: set[str] = set()
    for node in raw_nodes:
        if type(node) is not dict:
            raise VaultError("integrity", "Nó inválido no estado.")
        _require_exact_keys(node, STATE_NODE_KEYS, "nó de estado")
        node_id = node["id"]
        if not _is_id(node_id) or node_id in seen_node_ids:
            raise VaultError("integrity", "ID de nó inválido ou duplicado no estado.")
        seen_node_ids.add(node_id)
        if not _is_optional_id(node["parent_id"]):
            raise VaultError("integrity", "parent_id inválido no estado.")
        if node["kind"] not in {"folder", "file"}:
            raise VaultError("integrity", "kind inválido no estado.")
        validate_name(node["name"])
        if type(node["favorite"]) is not bool:
            raise VaultError("integrity", "favorite deve ser booleano no estado.")
        if not isinstance(node["rev"], str) or not isinstance(node["content_rev"], str):
            raise VaultError("integrity", "rev/content_rev inválidos no estado.")
        if node["manifest"] is not None:
            _validate_manifest_structure(node["manifest"])
        nodes.append(dict(node))
    nodes.sort(key=lambda item: item["id"])

    raw_tombstones = state["tombstones"]
    if type(raw_tombstones) is not dict:
        raise VaultError("integrity", "Tombstones inválidos no estado.")
    tombstones: dict[str, dict[str, Any]] = {}
    for node_id in sorted(raw_tombstones.keys()):
        if not _is_id(node_id):
            raise VaultError("integrity", "ID de tombstone inválido.")
        entry = raw_tombstones[node_id]
        if type(entry) is not dict:
            raise VaultError("integrity", "Entrada de tombstone inválida.")
        _require_exact_keys(entry, TOMBSTONE_KEYS, "tombstone")
        if (
            not _is_positive_int64(entry["msg"])
            or not _is_optional_id(entry["parent"])
            or type(entry["volumes"]) is not list
        ):
            raise VaultError("integrity", "Campos de tombstone inválidos.")
        tombstones[node_id] = {
            "msg": entry["msg"],
            "parent": entry["parent"],
            "volumes": list(entry["volumes"]),
        }

    raw_devices = state["devices"]
    if type(raw_devices) is not dict:
        raise VaultError("integrity", "Dispositivos inválidos no estado.")
    devices: dict[str, dict[str, Any]] = {}
    for dev_id in sorted(raw_devices.keys()):
        if not _is_id(dev_id):
            raise VaultError("integrity", "ID de dispositivo inválido.")
        entry = raw_devices[dev_id]
        if type(entry) is not dict:
            raise VaultError("integrity", "Registro de dispositivo inválido.")
        _require_exact_keys(entry, DEVICE_RECORD_KEYS, "device")
        if (
            not _is_positive_int64(entry["hello_msg"])
            or not _is_positive_int64(entry["dseq"])
            or not _is_id(entry["last_op"])
            or not _is_nonneg_int64(entry["ack_base"])
            or entry["status"] not in DEVICE_STATUSES
        ):
            raise VaultError("integrity", "Campos de dispositivo inválidos.")
        devices[dev_id] = dict(entry)

    raw_conflicts = state["conflicts"]
    if type(raw_conflicts) is not list:
        raise VaultError("integrity", "Conflitos inválidos no estado.")
    conflicts: list[dict[str, Any]] = []
    for conflict in raw_conflicts:
        if type(conflict) is not dict:
            raise VaultError("integrity", "Registro de conflito inválido.")
        _require_exact_keys(conflict, CONFLICT_KEYS, "conflict")
        if (
            not _is_positive_int64(conflict["msg"])
            or not _is_nonneg_int64(conflict["index"])
            or not isinstance(conflict["code"], str)
            or not conflict["code"]
            or not _is_optional_id(conflict["node"])
            or not isinstance(conflict["detail"], str)
        ):
            raise VaultError("integrity", "Campos de conflito inválidos.")
        conflicts.append(dict(conflict))

    normalized = {
        "conflicts": conflicts,
        "devices": devices,
        "mode": mode,
        "nodes": nodes,
        "tombstones": tombstones,
        "writer": writer,
    }
    _validate_canonical_value(normalized)
    return normalized


def compute_state_hash(state: Mapping[str, Any]) -> str:
    """Calcula o SHA-256 canônico do estado conforme §5.6."""
    normalized = canonical_state_payload(state)
    return sha256_hex(encode_canonical(normalized).encode("utf-8"))


def validate_checkpoint_dict(raw: Mapping[str, Any]) -> SyncCheckpoint:
    """Valida um checkpoint v2 segundo §9."""
    if not isinstance(raw, Mapping):
        raise VaultError("integrity", "Checkpoint deve ser um objeto.")
    _require_exact_keys(raw, CHECKPOINT_KEYS, "checkpoint v2")
    if raw["v"] != SYNC_PROTOCOL_VERSION or raw["t"] != "ckpt":
        raise VaultError("integrity", "Versão ou tipo de checkpoint inválido.")
    if not _is_namespace(raw["ns"]):
        raise VaultError("integrity", "Namespace de checkpoint inválido.")
    if not _is_id(raw["op_id"]) or not _is_id(raw["device"]):
        raise VaultError("integrity", "op_id ou device inválido no checkpoint.")
    if not _is_positive_int64(raw["upto"]) or not _is_positive_int64(raw["fence"]):
        raise VaultError("integrity", "upto ou fence inválido no checkpoint.")
    if raw["upto"] < raw["fence"]:
        raise VaultError("integrity", "upto do checkpoint não pode ser menor que fence.")
    if not _is_hex64(raw["state_hash"]):
        raise VaultError("integrity", "state_hash inválido no checkpoint.")
    normalized_state = canonical_state_payload(raw["state"])
    expected_hash = sha256_hex(encode_canonical(normalized_state).encode("utf-8"))
    if raw["state_hash"] != expected_hash:
        raise VaultError("checkpoint_mismatch", "state_hash do checkpoint diverge do estado.")
    return SyncCheckpoint(
        v=2,
        t="ckpt",
        ns=raw["ns"],
        op_id=raw["op_id"],
        device=raw["device"],
        upto=raw["upto"],
        fence=raw["fence"],
        state=normalized_state,
        state_hash=raw["state_hash"],
    )


def encode_checkpoint(checkpoint: SyncCheckpoint | Mapping[str, Any]) -> tuple[bytes, str]:
    """Valida e serializa checkpoint v2 em (bytes_canonicos, legenda_vg1)."""
    raw_dict = asdict(checkpoint) if isinstance(checkpoint, SyncCheckpoint) else dict(checkpoint)
    validated = validate_checkpoint_dict(raw_dict)
    payload = asdict(validated)
    raw = encode_canonical_bytes(payload)
    caption = checkpoint_caption(validated.ns, validated.upto, validated.op_id, sha256_hex(raw))
    return raw, caption


def decode_checkpoint(
    raw_body: bytes | str,
    *,
    caption: str | None = None,
    expected_ns: str | None = None,
) -> SyncCheckpoint:
    """Desserializa e valida um checkpoint v2, conferindo legenda VG1 quando fornecida."""
    raw_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    parsed = decode_canonical_json(raw_body)
    ckpt = validate_checkpoint_dict(parsed)
    if expected_ns is not None and ckpt.ns != expected_ns:
        raise VaultError("integrity", "Namespace do checkpoint diverge do esperado.")
    if caption is not None:
        cap = verify_caption(
            caption,
            raw_bytes,
            expected_kind="ckpt",
            expected_ns=expected_ns or ckpt.ns,
        )
        if cap["u"] != f"{ckpt.upto}-{ckpt.op_id}":
            raise VaultError("integrity", "Identificador do checkpoint diverge da legenda.")
    return ckpt


def validate_fence_dict(raw: Mapping[str, Any]) -> SyncFence:
    """Valida o corpo da barreira v1→v2 segundo §10.1."""
    if not isinstance(raw, Mapping):
        raise VaultError("integrity", "Barreira v1→v2 deve ser um objeto.")
    _require_exact_keys(raw, FENCE_KEYS, "barreira v1→v2")
    if raw["v"] != SYNC_PROTOCOL_VERSION or raw["op"] != "sync_v2_fence":
        raise VaultError("integrity", "Versão ou operação de barreira inválida.")
    if not _is_positive_int64(raw["seq"]):
        raise VaultError("integrity", "seq inválido na barreira.")
    prev = raw["prev"]
    if not (prev == "" or _is_id(prev)):
        raise VaultError("integrity", "prev inválido na barreira.")
    if raw["seq"] == 1 and prev != "":
        raise VaultError("integrity", "prev deve ser vazio quando seq=1 na barreira.")
    if raw["seq"] > 1 and not _is_id(prev):
        raise VaultError("integrity", "prev deve ser um token válido quando seq>1 na barreira.")
    if not _is_id(raw["token"]) or not _is_id(raw["device"]) or not _is_hex64(raw["genesis_hash"]):
        raise VaultError("integrity", "token, device ou genesis_hash inválido na barreira.")
    return SyncFence(
        v=2,
        seq=raw["seq"],
        prev=prev,
        token=raw["token"],
        op="sync_v2_fence",
        device=raw["device"],
        genesis_hash=raw["genesis_hash"],
    )


def encode_fence(fence: SyncFence | Mapping[str, Any], namespace: str) -> tuple[bytes, str]:
    """Valida e serializa a barreira v1→v2 em (bytes_canonicos, legenda_vg1)."""
    if not _is_namespace(namespace):
        raise VaultError("integrity", "Namespace inválido para barreira.")
    raw_dict = asdict(fence) if isinstance(fence, SyncFence) else dict(fence)
    validated = validate_fence_dict(raw_dict)
    raw = encode_canonical_bytes(asdict(validated))
    caption = fence_caption(namespace, validated.seq, validated.token, sha256_hex(raw))
    return raw, caption


def decode_fence(
    raw_body: bytes | str,
    *,
    caption: str | None = None,
    expected_ns: str | None = None,
) -> SyncFence:
    """Desserializa e valida uma barreira v1→v2, conferindo legenda VG1 quando fornecida."""
    raw_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    parsed = decode_canonical_json(raw_body)
    fence = validate_fence_dict(parsed)
    if caption is not None:
        if expected_ns is None:
            raise VaultError(
                "integrity", "expected_ns é obrigatório ao verificar legenda de barreira."
            )
        cap = verify_caption(
            caption,
            raw_bytes,
            expected_kind="ops",
            expected_ns=expected_ns,
        )
        if cap["u"] != f"{fence.seq}-{fence.token}":
            raise VaultError("integrity", "Identificador da barreira diverge da legenda.")
    return fence
