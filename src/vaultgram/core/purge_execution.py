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
from .orphans import OrphanPlan, plan_orphans, require_no_remote_claim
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
    orphans: bool = False

    @property
    def blocks_catalog(self) -> bool:
        return self.state in {"reserved", "tombstone"}


# Antes do tombstone, falhas definitivas podem liberar a reserva sem perder itens.
_REJECTABLE = {"purge_stale", "remote_identity", "catalog_conflict", "integrity"}


class PurgeExecution:
    def __init__(self, catalog: Catalog, remote: RemoteStore, clock_ns: Callable[[], int]):
        self.catalog = catalog
        self.remote = remote
        self.clock_ns = clock_ns
        if remote.config.environment == "test":
            # Lotes antigos em andamento podiam aceitar ausência antes da primeira tentativa.
            with catalog.transaction() as db:
                db.execute(
                    "UPDATE purge_volume SET state='uncertain' "
                    "WHERE state='done' AND server_ack=0 "
                    "AND job_id IN (SELECT id FROM purge_job WHERE state='deleting')"
                )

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

    def orphan_transport(self) -> PurgeTransport:
        if self.remote.config.environment != "simulation" or isinstance(
            self.remote.transport, AuthorizedPurgeTransport
        ):
            raise VaultError(
                "purge_unsupported", "A limpeza de órfãos está disponível apenas em simulação."
            )
        return self._transport()

    @staticmethod
    def _job(db, job_id: int):
        row = db.execute("SELECT * FROM purge_job WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise VaultError("not_found", "Lote de exclusão inexistente.")
        return row

    @staticmethod
    def _status(db, row) -> PurgeStatus:
        plan = json.loads(row["plan"])
        orphans = plan.get("kind") == "orphans"
        counts = dict(
            db.execute(
                "SELECT state,count(*) FROM purge_volume WHERE job_id=? GROUP BY state",
                (row["id"],),
            ).fetchall()
        )
        return PurgeStatus(
            row["id"],
            row["state"],
            () if orphans else tuple(plan["node_ids"]),
            sum(counts.values()),
            counts.get("done", 0),
            counts.get("uncertain", 0),
            row["error_code"],
            row["error_message"],
            automatic=row["retention_checked_at_ns"] is not None,
            orphans=orphans,
        )

    def status(self, job_id: int) -> PurgeStatus:
        with self.catalog.transaction() as db:
            return self._status(db, self._job(db, job_id))

    def _require_sync_v2_disabled(self) -> None:
        """Trava D1/D4: bloqueia exclusão física e GC real enquanto sync v2 estiver ativo ou duvidoso."""
        with self.catalog.transaction() as db:
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if "sync_state" not in tables:
                return
            row = db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
            if row is not None and (
                row["fence_message_id"] is not None
                or row["mode"] == "multi"
                or row["read_only_reason"] is not None
            ):
                raise VaultError(
                    "purge_unsupported", "Exclusão física desabilitada com sync v2 ativo."
                )
            if (
                "sync_quarantine" in tables
                and db.execute("SELECT 1 FROM sync_quarantine LIMIT 1").fetchone()
            ):
                raise VaultError(
                    "purge_unsupported", "Exclusão física bloqueada por itens em quarentena."
                )

    def reserve_orphans(self, preview: OrphanPlan, *, confirm: bool) -> PurgeStatus:
        if confirm is not True:
            raise VaultError("confirmation_required", "Confirme a limpeza simulada de órfãos.")
        self._require_sync_v2_disabled()
        self.orphan_transport()
        config = self.remote.config
        with self.catalog.transaction() as db:
            self.catalog.require_purge_idle(db)
            fresh = plan_orphans(db, config)
            if (preview.chat_id, preview.namespace, preview.discardable) != (
                fresh.chat_id,
                fresh.namespace,
                fresh.discardable,
            ):
                raise VaultError("purge_stale", "Os volumes descartáveis mudaram. Revise o plano.")
            if fresh.issues or not fresh.discardable.volumes:
                raise VaultError("purge_blocked", "Nenhum volume tem descarte comprovado.")
            candidates = fresh.discardable.volumes
            plan = {
                "kind": "orphans",
                "chat_id": config.chat_id,
                "namespace": config.namespace,
                "identity": asdict(config.identity),
                "node_ids": sorted({node for vol in candidates for node in vol.node_ids}),
                "candidates": [asdict(vol.proof) for vol in candidates],
            }
            # Não há objeto publicado a remover do catálogo. A reserva não exige tombstone.
            job_id = db.execute(
                "INSERT INTO purge_job(state,plan) VALUES('deleting',?)", (encode(plan),)
            ).lastrowid
            db.executemany(
                "INSERT INTO purge_volume(job_id,message_id,state) VALUES(?,?,'pending')",
                ((job_id, vol.message_id) for vol in candidates),
            )
            return self._status(db, self._job(db, job_id))

    def _revalidate_orphan(self, job_id: int, volume: PurgeVolume) -> None:
        require_no_remote_claim(self.remote, volume)
        with self.catalog.transaction() as db:
            fresh = plan_orphans(db, self.remote.config, exclude_job=job_id)
        if fresh.issues or not any(item.proof == volume for item in fresh.discardable.volumes):
            raise VaultError("purge_stale", "O descarte deste volume deixou de ser comprovado.")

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
        self._require_sync_v2_disabled()
        self._transport()
        if not preview.node_ids or preview.blockers:
            raise VaultError(
                "purge_blocked", "Selecione itens da lixeira com um plano sem impedimentos."
            )
        expected = encode(asdict(preview))
        with self.catalog.transaction() as db:
            self.catalog.require_purge_idle(db)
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
        require_receipt: bool = False,
        acknowledged: bool = False,
    ) -> RemoteDocument | None:
        if volume.ref.chat_id != self.remote.config.chat_id:
            raise VaultError("remote_identity", "O volume pertence a outro canal.")
        if require_receipt and isinstance(transport, AuthorizedPurgeTransport):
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
        self, job_id: int, seq: int, transport: PurgeTransport, node_ids, *, confirmed: bool
    ) -> None:
        with self.catalog.transaction() as db:
            head = db.execute("SELECT MAX(seq) FROM journal").fetchone()[0]
            row = db.execute("SELECT * FROM journal WHERE seq=?", (seq,)).fetchone()
            if (
                row is None
                or (not confirmed and head != seq)
                or row["op"] != "purge"
                or json.loads(row["payload"]) != {"nodes": [], "deleted": list(node_ids)}
            ):
                raise VaultError("integrity", "Tombstone local do lote diverge do journal.")
        # Revisões posteriores do próprio catálogo podem existir após confirmar o tombstone.
        self.remote.recover(max_sequence=head)
        if not confirmed:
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
            # O journal pode ter recuperado o ID após perder a resposta do envio.
            db.execute(
                "UPDATE meta SET value=? WHERE key=?",
                (encode(asdict(doc.ref)), "send:" + doc.caption),
            )
            db.execute("DELETE FROM meta WHERE key=?", ("flight:" + doc.caption,))
            if not confirmed:
                db.execute("UPDATE purge_job SET state='deleting' WHERE id=?", (job_id,))

    def _remove_volumes(
        self, job_id: int, transport: PurgeTransport, candidates: list, *, orphans: bool = False
    ) -> None:
        authorized = isinstance(transport, AuthorizedPurgeTransport)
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
                require_receipt=True,
                acknowledged=bool(checkpoint["server_ack"]),
            )
            if orphans:
                self._revalidate_orphan(job_id, volume)
            if doc is not None:
                with self.catalog.transaction() as db:
                    db.execute(
                        "UPDATE purge_volume SET state='uncertain',server_ack=0 "
                        "WHERE job_id=? AND message_id=?",
                        (job_id, mid),
                    )
                if authorized:
                    with transport._authorize_purge_volume(
                        doc, partial(self._acknowledge, job_id, mid)
                    ):
                        self.remote.call(transport.delete_document, doc)
                else:
                    self.remote.call(transport.delete_document, doc)
                if self._volume(transport, volume, require_receipt=True) is not None:
                    raise VaultError(
                        "delete_unconfirmed",
                        "A mensagem ainda existe após a tentativa de exclusão.",
                    )
            with self.catalog.transaction() as db:
                completed = db.execute(
                    "UPDATE purge_volume SET state='done' WHERE job_id=? AND message_id=? "
                    "AND (server_ack=1 OR NOT ?)",
                    (job_id, mid, authorized),
                ).rowcount
                if not completed:
                    raise VaultError(
                        "delete_unconfirmed", "O recibo da exclusão ainda não foi gravado."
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
        self._require_sync_v2_disabled()
        with self.catalog.transaction() as db:
            row = self._job(db, job_id)
            plan = json.loads(row["plan"])
        orphans = plan.get("kind") == "orphans"
        transport = self.orphan_transport() if orphans else self._transport()
        if row["state"] in ("done", "rejected"):
            return self.status(job_id)
        try:
            if (plan["chat_id"], plan["namespace"]) != (
                self.remote.config.chat_id,
                self.remote.config.namespace,
            ):
                raise VaultError("remote_identity", "O lote pertence a outro armazenamento.")
            if orphans:
                if plan["identity"] != asdict(self.remote.config.identity):
                    raise VaultError("remote_identity", "O lote pertence a outro armazenamento.")
                with self.catalog.transaction() as db:
                    head = db.execute("SELECT COALESCE(MAX(seq),0) FROM journal").fetchone()[0]
                self.remote.recover(max_sequence=head)
            else:
                node_ids = tuple(plan["node_ids"])
                seq = row["tombstone_seq"]
                if row["state"] == "reserved":
                    selection = None if plan["selection"] is None else tuple(plan["selection"])
                    seq = self._stage_tombstone(row, transport, selection)
                self._confirm_tombstone(
                    job_id, seq, transport, node_ids, confirmed=row["state"] == "deleting"
                )
            self._remove_volumes(job_id, transport, plan["candidates"], orphans=orphans)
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
            untouched_orphans = (
                json.loads(row["plan"]).get("kind") == "orphans"
                and not db.execute(
                    "SELECT 1 FROM purge_volume WHERE job_id=? AND state!='pending'", (job_id,)
                ).fetchone()
            )
            reject = (row["state"] == "reserved" and error.code in _REJECTABLE) or (
                untouched_orphans
                and error.code in _REJECTABLE | {"orphan_scope", "orphan_protected"}
            )
            state = "rejected" if reject else row["state"]
            db.execute(
                "UPDATE purge_job SET state=?,error_code=?,error_message=? WHERE id=?",
                (state, error.code, str(error), job_id),
            )
