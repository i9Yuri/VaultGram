"""Reserva, tombstone e confirmação durável de cada remoção simulada."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import partial

from .catalog import Catalog, encode
from .contracts import (
    AuthorizedPurgeTransport,
    MessageRef,
    PurgeTransport,
    RemoteDocument,
    VaultError,
)
from .purge import PurgePlan, PurgeVolume, plan_purge
from .remote import RemoteStore
from .retention import require_expired


@dataclass(frozen=True)
class PurgeStatus:
    id: int
    state: str
    node_ids: tuple[str, ...]
    total_volumes: int
    confirmed_volumes: int
    uncertain_volumes: int
    error_code: str | None
    error_message: str | None
    automatic: bool = False


# Antes do tombstone, falhas definitivas podem liberar a reserva sem perder itens.
_REJECTABLE = {"purge_stale", "remote_identity", "catalog_conflict", "integrity"}


class PurgeExecution:
    def __init__(self, catalog: Catalog, remote: RemoteStore, clock_ns: Callable[[], int]):
        self.catalog = catalog
        self.remote = remote
        self.clock_ns = clock_ns

    def _transport(self) -> PurgeTransport:
        transport = self.remote.transport
        config = self.remote.config
        if (
            config.environment == "production"
            or not isinstance(transport, PurgeTransport)
            or transport.environment != config.environment
            or transport.chat_id != config.chat_id
            or (
                config.environment == "test"
                and (
                    not isinstance(transport, AuthorizedPurgeTransport)
                    or transport.purge_enabled is not True
                )
            )
        ):
            raise VaultError(
                "purge_unsupported", "O transporte não está habilitado para exclusão física."
            )
        return transport

    @staticmethod
    def _job(db, job_id: int):
        row = db.execute("SELECT * FROM purge_job WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise VaultError("not_found", "Lote de exclusão inexistente.")
        return row

    @staticmethod
    def _status(db, row) -> PurgeStatus:
        counts = dict(
            db.execute(
                "SELECT state,count(*) FROM purge_volume WHERE job_id=? GROUP BY state",
                (row["id"],),
            ).fetchall()
        )
        return PurgeStatus(
            row["id"],
            row["state"],
            tuple(json.loads(row["plan"])["node_ids"]),
            sum(counts.values()),
            counts.get("done", 0),
            counts.get("uncertain", 0),
            row["error_code"],
            row["error_message"],
            automatic=row["retention_checked_at_ns"] is not None,
        )

    def status(self, job_id: int) -> PurgeStatus:
        with self.catalog.transaction() as db:
            return self._status(db, self._job(db, job_id))

    def operations(self) -> tuple[PurgeStatus, ...]:
        with self.catalog.transaction() as db:
            return tuple(
                self._status(db, row) for row in db.execute("SELECT * FROM purge_job ORDER BY id")
            )

    def _revalidate(self, db, expected: str, selection: tuple[str, ...] | None) -> PurgePlan:
        fresh = plan_purge(db, self.remote.config, selection)
        if fresh.blockers or encode(asdict(fresh)) != expected:
            raise VaultError(
                "purge_stale", "A seleção ou suas proteções mudaram. Revise o novo plano."
            )
        return fresh

    def pending(self) -> PurgeStatus | None:
        with self.catalog.transaction() as db:
            row = db.execute(
                "SELECT * FROM purge_job WHERE state NOT IN ('done','rejected')"
            ).fetchone()
            return self._status(db, row) if row is not None else None

    def reserve(
        self, preview: PurgePlan, *, confirm: bool, retention_checked_at_ns: int | None = None
    ) -> PurgeStatus:
        if confirm is not True:
            raise VaultError(
                "confirmation_required", "A exclusão definitiva exige confirmação explícita."
            )
        self._transport()
        if not preview.node_ids or preview.blockers:
            raise VaultError(
                "purge_blocked", "Selecione itens da lixeira com um plano sem impedimentos."
            )
        expected = encode(asdict(preview))
        with self.catalog.mutation() as db:
            fresh = self._revalidate(db, expected, preview.selection)
            if retention_checked_at_ns is not None:
                require_expired(db, min(retention_checked_at_ns, self.clock_ns()), fresh.node_ids)
            job_id = db.execute(
                "INSERT INTO purge_job(state,plan,retention_checked_at_ns) VALUES('reserved',?,?)",
                (expected, retention_checked_at_ns),
            ).lastrowid
            db.executemany(
                "INSERT INTO purge_volume(job_id,message_id,state) VALUES(?,?,'pending')",
                ((job_id, vol.ref.message_id) for vol in fresh.candidates),
            )
            return self._status(db, self._job(db, job_id))

    def _lookup(self, transport: PurgeTransport, message_id: int) -> RemoteDocument | None:
        if type(message_id) is not int or message_id <= 0:
            raise VaultError("integrity", "ID remoto inválido no lote de exclusão.")
        chat_id = self.remote.config.chat_id
        doc = self.remote.call(transport.get_document, chat_id, message_id)
        if doc is not None and (doc.ref.chat_id, doc.ref.message_id) != (chat_id, message_id):
            raise VaultError(
                "remote_identity", "A consulta retornou uma mensagem fora da referência autorizada."
            )
        return doc

    def _volume(
        self,
        transport: PurgeTransport,
        volume: PurgeVolume,
        *,
        uncertain: bool = False,
        acknowledged: bool = False,
    ) -> RemoteDocument | None:
        if volume.ref.chat_id != self.remote.config.chat_id:
            raise VaultError("remote_identity", "O volume pertence a outro canal.")
        if uncertain and isinstance(transport, AuthorizedPurgeTransport):
            doc = self.remote.call(
                lambda: transport.reconcile_document(
                    volume.ref.chat_id, volume.ref.message_id, acknowledged=acknowledged
                )
            )
        else:
            doc = self._lookup(transport, volume.ref.message_id)
        if doc is not None and self.remote.check(doc, volume.caption, volume.size) != volume.ref:
            raise VaultError(
                "remote_identity", "A identidade do volume diverge da confirmação local."
            )
        return doc

    def _stage_tombstone(
        self, row, transport: PurgeTransport, selection: tuple[str, ...] | None
    ) -> int:
        self.remote.recover()
        with self.catalog.transaction() as db:
            fresh = self._revalidate(db, row["plan"], selection)
            if (checked_at := row["retention_checked_at_ns"]) is not None:
                require_expired(db, min(checked_at, self.clock_ns()), fresh.node_ids)
        for volume in fresh.candidates:
            self._volume(transport, volume)

        node_ids = fresh.node_ids
        with self.catalog.transaction() as db:
            self.catalog.record(db, "purge", [], node_ids)
            seq = db.execute("SELECT MAX(seq) FROM journal").fetchone()[0]
            db.executemany("DELETE FROM node WHERE id=?", ((node_id,) for node_id in node_ids))
            db.execute(
                "UPDATE purge_job SET state='tombstone',tombstone_seq=? WHERE id=?",
                (seq, row["id"]),
            )
        return seq

    def _confirm_tombstone(
        self, job_id: int, seq: int, transport: PurgeTransport, node_ids
    ) -> None:
        self.remote.recover(max_sequence=seq)
        with self.catalog.transaction() as db:
            row = db.execute("SELECT * FROM journal ORDER BY seq DESC LIMIT 1").fetchone()
            if (
                row is None
                or row["seq"] != seq
                or row["op"] != "purge"
                or json.loads(row["payload"]) != {"nodes": [], "deleted": list(node_ids)}
            ):
                raise VaultError("integrity", "Tombstone local do lote diverge do journal.")
        self.remote.sync()
        with self.catalog.transaction() as db:
            message_id = db.execute(
                "SELECT remote_message_id FROM journal WHERE seq=?", (seq,)
            ).fetchone()[0]
        if message_id is None or (doc := self._lookup(transport, message_id)) is None:
            raise VaultError(
                "tombstone_unconfirmed", "O tombstone ainda não foi confirmado no canal."
            )

        payload = {
            "v": 1,
            "seq": seq,
            "prev": row["prev"],
            "token": row["token"],
            "op": "purge",
            **json.loads(row["payload"]),
        }
        digest = hashlib.sha256(encode(payload).encode()).hexdigest()
        cap = {"t": "ops", "u": f"{seq}-{row['token']}", "h": digest}
        if self.remote.read(doc, cap) != payload:
            raise VaultError("integrity", "O tombstone remoto diverge da intenção local.")
        with self.catalog.transaction() as db:
            db.execute("UPDATE purge_job SET state='deleting' WHERE id=?", (job_id,))

    def _remove_volumes(self, job_id: int, transport: PurgeTransport, candidates: list) -> None:
        with self.catalog.transaction() as db:
            checkpoints = {
                row["message_id"]: row
                for row in db.execute(
                    "SELECT message_id,state,server_ack FROM purge_volume "
                    "WHERE job_id=? ORDER BY message_id",
                    (job_id,),
                )
            }
        volumes = [
            PurgeVolume(MessageRef(**item["ref"]), item["caption"], item["size"], item["sha256"])
            for item in candidates
        ]
        if [vol.ref.message_id for vol in volumes] != list(checkpoints):
            raise VaultError(
                "integrity", "Referências persistidas do lote divergem dos checkpoints."
            )
        for volume in volumes:
            mid = volume.ref.message_id
            checkpoint = checkpoints[mid]
            if checkpoint["state"] == "done":
                continue
            doc = self._volume(
                transport,
                volume,
                uncertain=checkpoint["state"] == "uncertain",
                acknowledged=bool(checkpoint["server_ack"]),
            )
            if doc is not None:
                with self.catalog.transaction() as db:
                    db.execute(
                        "UPDATE purge_volume SET state='uncertain',server_ack=0 "
                        "WHERE job_id=? AND message_id=?",
                        (job_id, mid),
                    )
                if isinstance(transport, AuthorizedPurgeTransport):
                    with transport._authorize_purge_volume(
                        doc, partial(self._acknowledge, job_id, mid)
                    ):
                        self.remote.call(transport.delete_document, doc)
                else:
                    self.remote.call(transport.delete_document, doc)
                if self._volume(transport, volume, uncertain=True) is not None:
                    raise VaultError(
                        "delete_unconfirmed",
                        "A mensagem ainda existe após a tentativa de exclusão.",
                    )
            with self.catalog.transaction() as db:
                db.execute(
                    "UPDATE purge_volume SET state='done' WHERE job_id=? AND message_id=?",
                    (job_id, mid),
                )
        with self.catalog.transaction() as db:
            completed = db.execute(
                "UPDATE purge_job SET state='done',error_code=NULL,error_message=NULL WHERE id=? "
                "AND NOT EXISTS (SELECT 1 FROM purge_volume WHERE job_id=? AND state!='done')",
                (job_id, job_id),
            ).rowcount
            if not completed:
                raise VaultError(
                    "delete_unconfirmed", "Há volumes do lote sem confirmação de ausência."
                )

    def _acknowledge(self, job_id: int, message_id: int) -> None:
        with self.catalog.transaction() as db:
            db.execute(
                "UPDATE purge_volume SET server_ack=1 "
                "WHERE job_id=? AND message_id=? AND state='uncertain'",
                (job_id, message_id),
            )

    def run(self, job_id: int) -> PurgeStatus:
        transport = self._transport()
        with self.catalog.transaction() as db:
            row = self._job(db, job_id)
            if row["state"] in ("done", "rejected"):
                return self._status(db, row)
        try:
            plan = json.loads(row["plan"])
            if (plan["chat_id"], plan["namespace"]) != (
                self.remote.config.chat_id,
                self.remote.config.namespace,
            ):
                raise VaultError("remote_identity", "O lote pertence a outro armazenamento.")
            node_ids = tuple(plan["node_ids"])
            seq = row["tombstone_seq"]
            if row["state"] == "reserved":
                selection = None if plan["selection"] is None else tuple(plan["selection"])
                seq = self._stage_tombstone(row, transport, selection)
            self._confirm_tombstone(job_id, seq, transport, node_ids)
            self._remove_volumes(job_id, transport, plan["candidates"])
        except VaultError as error:
            self._error(job_id, error)
        except OSError:
            self._error(
                job_id,
                VaultError("purge_io", "A exclusão parou por uma falha de entrada ou saída."),
            )
        return self.status(job_id)

    def _error(self, job_id: int, error: VaultError) -> None:
        with self.catalog.transaction() as db:
            row = self._job(db, job_id)
            state = (
                "rejected"
                if row["state"] == "reserved" and error.code in _REJECTABLE
                else row["state"]
            )
            db.execute(
                "UPDATE purge_job SET state=?,error_code=?,error_message=? WHERE id=?",
                (state, error.code, str(error), job_id),
            )
