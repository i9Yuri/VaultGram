"""Seleção explícita e preparação do conjunto a copiar, sem abrir os bytes dos volumes."""

import hashlib
import json
import re
from dataclasses import asdict

from vaultgram.poc.events import parse_caption

from .catalog import Catalog, encode, name_key
from .contracts import MAX_VOLUME, MessageRef, TelegramDocument, TelegramImportTransport, VaultError
from .remote import HEX, MAX_METADATA, UUID, RemoteStore, validate_manifest, volume_caption


def source_chat(chat_id: int) -> int:
    if type(chat_id) is not int or not 0 < abs(chat_id) < 2**53:
        raise VaultError("import_source", "Selecione uma conversa válida do Telegram.")
    return chat_id


def import_transport(remote: RemoteStore) -> TelegramImportTransport:
    if not isinstance(remote.transport, TelegramImportTransport):
        raise VaultError("import_unavailable", "A sessão atual não oferece importação do Telegram.")
    return remote.transport


def enqueue(catalog: Catalog, chat_id: int, entries, parent_id: str | None) -> list[int]:
    source_chat(chat_id)
    jobs = []
    with catalog.names(), catalog.mutation() as db:
        catalog.require_parent(db, parent_id)
        for doc in entries:
            ref = doc.ref
            if (
                ref.chat_id != chat_id
                or type(ref.message_id) is not int
                or not 0 < ref.message_id < 2**53
                or not isinstance(ref.unique_id, str)
                or not ref.unique_id
                or (
                    doc.date is not None and (type(doc.date) is not int or not 0 < doc.date < 2**31)
                )
            ):
                raise VaultError("import_source", "O documento não pertence à origem selecionada.")
            kind = doc.kind
            if kind == "protocol":
                raise VaultError("import_protocol", "Selecione o manifesto VaultGram do conjunto.")
            if type(doc.size) is not int or not 0 <= doc.size < 2**63:
                raise VaultError("import_size", "O Telegram não informou o tamanho do documento.")
            name_key(doc.name)
            key = hashlib.sha256(encode(asdict(ref)).encode()).hexdigest()
            if db.execute(
                "SELECT 1 FROM node WHERE json_extract(manifest,'$.import_key')=?", (key,)
            ).fetchone():
                continue
            previous = db.execute(
                """SELECT t.id,t.state FROM transfer t
                   WHERE json_extract(t.telegram_import,'$.key')=?""",
                (key,),
            ).fetchone()
            if previous:
                if previous["state"] == "cancelled":
                    # O plano e os recibos podem conter cópias já realizadas. Reutilize o mesmo job.
                    db.execute(
                        "UPDATE node SET parent_id=?,trashed_at=NULL WHERE id=(SELECT node_id FROM transfer WHERE id=?)",
                        (parent_id, previous["id"]),
                    )
                    db.execute(
                        """UPDATE transfer SET state='queued',command=NULL,pause_reason=NULL,
                           retry_at=0,attempts=0,error=NULL WHERE id=?""",
                        (previous["id"],),
                    )
                if previous["id"] not in jobs:
                    jobs.append(previous["id"])
                continue
            node_id = catalog.create(db, doc.name, parent_id, size=doc.size, mime=doc.mime)
            state = encode({"key": key, "entry": asdict(doc), "kind": kind})
            job = db.execute(
                """INSERT INTO transfer(node_id,direction,state,path,volume_size,telegram_import)
                   VALUES(?,'up','queued','',?,?)""",
                (node_id, MAX_VOLUME, state),
            )
            jobs.append(job.lastrowid)
    return jobs


def prepare(remote: RemoteStore, row, state: dict) -> dict:
    selected = dict(state["entry"])
    selected["ref"] = MessageRef(**selected["ref"])
    entry = TelegramDocument(**selected)
    if state["kind"] == "manifest":
        manifest = _read_protocol(remote, entry)
        volumes = [
            {**volume, "caption": volume_caption(manifest, index)}
            for index, volume in enumerate(manifest["volumes"])
        ]
        # Copie somente os campos do formato de arquivo reconhecido.
        manifest = {
            key: manifest[key] for key in ("v", "type", "name", "sha256", "size", "volume_size")
        } | {
            key: manifest_value
            for key in ("mime", "src_created_ns", "src_modified_ns", "storage")
            if (manifest_value := manifest.get(key)) is not None
        }
    else:
        manifest = {
            "v": 1,
            "type": "file",
            "storage": "telegram",
            "name": entry.name,
            "sha256": None,
            "size": entry.size,
            "mime": entry.mime,
            "volume_size": MAX_VOLUME,
        }
        volumes = [
            {
                "i": 0,
                "size": entry.size,
                "sha256": None,
                "chat": entry.ref.chat_id,
                "msg": entry.ref.message_id,
                "uid": entry.ref.unique_id,
                "caption": entry.caption,
            }
        ]
    manifest.update(
        id=row["node_id"],
        import_key=state["key"],
        import_ns=remote.config.namespace,
        telegram_date=entry.date,
        created=row["created_at"],
    )
    if not isinstance(manifest.get("mime"), (str, type(None))):
        raise VaultError("integrity", "Tipo de arquivo inválido no manifesto.")
    if len(encode(manifest | {"volumes": volumes}).encode()) > MAX_METADATA:
        raise VaultError("metadata_size", "O conjunto excede o limite de metadados de importação.")
    with remote.catalog.names(), remote.catalog.transaction() as db:
        current = remote.catalog.require(db, row["node_id"])
        remote.catalog.require_parent(db, current["parent_id"])
        manifest["parent"] = current["parent_id"]
        state.update(manifest=manifest, volumes=volumes)
        db.execute(
            """UPDATE node SET name=?,name_key=?,size=?,mime=?,source_created_at=?,
               source_modified_at=?,telegram_message_at=? WHERE id=?""",
            (
                manifest["name"],
                name_key(manifest["name"]),
                manifest["size"],
                manifest.get("mime"),
                manifest.get("src_created_ns"),
                manifest.get("src_modified_ns"),
                entry.date,
                row["node_id"],
            ),
        )
        db.execute(
            "UPDATE transfer SET telegram_import=?,volume_size=? WHERE id=?",
            (encode(state), manifest["volume_size"], row["id"]),
        )
    return state


def _read_protocol(remote: RemoteStore, entry: TelegramDocument) -> dict:
    cap = parse_caption(entry.caption)
    if not (
        isinstance(cap.get("ns"), str)
        and re.fullmatch(r"[a-z0-9_-]{1,40}", cap["ns"])
        and isinstance(cap.get("u"), str)
        and UUID.fullmatch(cap["u"])
        and isinstance(cap.get("h"), str)
        and HEX.fullmatch(cap["h"])
    ):
        raise VaultError("integrity", "Identificação inválida do manifesto VaultGram.")
    manifest = remote.read_import_manifest(import_transport(remote), entry, cap)
    validate_manifest(manifest, entry.ref.chat_id)
    if (
        manifest["id"] != cap["u"]
        or not isinstance(manifest.get("name"), str)
        or (manifest.get("import_ns", cap["ns"]) != cap["ns"])
        or any(volume["msg"] == entry.ref.message_id for volume in manifest["volumes"])
    ):
        raise VaultError("integrity", "O manifesto não corresponde à origem selecionada.")
    return manifest


def state_for(row) -> dict | None:
    return json.loads(row["telegram_import"]) if row["telegram_import"] is not None else None
