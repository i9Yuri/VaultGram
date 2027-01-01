package com.vaultgram.core

import com.ibm.icu.text.Normalizer2
import com.vaultgram.core.db.SqlConstraintException
import com.vaultgram.core.db.SqlCursor
import com.vaultgram.core.db.VaultSqlDatabase
import java.io.Closeable
import java.security.SecureRandom
import kotlin.math.abs

const val CATALOG_SCHEMA_VERSION: Int = 13
const val TRASH_RETENTION_NS: Long = 30L * 86_400L * 1_000_000_000L

private const val MAX_CHAT_ID_EXCLUSIVE: Long = 1L shl 53
private val VALID_ENVIRONMENTS = setOf("simulation", "test", "production")
private val FTS_TOKEN_REGEX = Regex("(?U)[^\\W_]+")
private val SECURE_RANDOM = SecureRandom()

private val CATALOG_MIGRATIONS: List<String> = listOf(
    """
    CREATE TABLE node(
        id TEXT PRIMARY KEY, parent_id TEXT REFERENCES node(id) DEFERRABLE INITIALLY DEFERRED,
        kind TEXT NOT NULL CHECK(kind IN ('folder','file')), name TEXT NOT NULL,
        name_key TEXT NOT NULL, size INTEGER CHECK(size >= 0), sha256 TEXT, mime TEXT,
        state TEXT NOT NULL CHECK(state IN ('uploading','ready')), manifest TEXT,
        favorite INTEGER NOT NULL DEFAULT 0 CHECK(favorite IN (0,1)), trashed_at INTEGER,
        created_at INTEGER NOT NULL, modified_at INTEGER NOT NULL, opened_at INTEGER
    );
    CREATE UNIQUE INDEX sibling ON node(COALESCE(parent_id,''), name_key) WHERE trashed_at IS NULL;
    CREATE INDEX node_parent ON node(parent_id);
    CREATE VIRTUAL TABLE node_fts USING fts5(name, tokenize='unicode61');
    CREATE TRIGGER node_insert AFTER INSERT ON node BEGIN
        INSERT INTO node_fts(rowid,name) VALUES(new.rowid,new.name);
    END;
    CREATE TRIGGER node_delete AFTER DELETE ON node BEGIN
        DELETE FROM node_fts WHERE rowid=old.rowid;
    END;
    CREATE TRIGGER node_rename AFTER UPDATE OF name ON node BEGIN
        UPDATE node_fts SET name=new.name WHERE rowid=new.rowid;
    END;
    CREATE VIEW visible AS
      WITH RECURSIVE tree(id) AS (
        SELECT id FROM node WHERE parent_id IS NULL AND trashed_at IS NULL
        UNION ALL
        SELECT n.id FROM node n JOIN tree t ON n.parent_id=t.id WHERE n.trashed_at IS NULL
      ) SELECT id FROM tree;
    CREATE TABLE journal(
        seq INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, prev TEXT NOT NULL,
        op TEXT NOT NULL, payload TEXT NOT NULL, remote_message_id INTEGER
    );
    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """,
    """
    CREATE TABLE transfer(
        id INTEGER PRIMARY KEY AUTOINCREMENT, node_id TEXT NOT NULL REFERENCES node(id)
            ON DELETE CASCADE,
        direction TEXT NOT NULL CHECK(direction IN ('up','down')),
        state TEXT NOT NULL CHECK(state IN ('queued','running','paused','retry','failed','done',
                                           'cancelled')),
        path TEXT NOT NULL, source_signature TEXT, volume_size INTEGER NOT NULL,
        checkpoint INTEGER NOT NULL DEFAULT 0, bytes_done INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
        active_seconds REAL NOT NULL DEFAULT 0, error TEXT, command TEXT
    );
    CREATE INDEX transfer_queue ON transfer(state,retry_at,id);
    CREATE UNIQUE INDEX transfer_dest ON transfer(path) WHERE direction='down'
      AND state IN ('queued','running','paused','retry');
    CREATE TABLE volume(
        node_id TEXT NOT NULL REFERENCES node(id) ON DELETE CASCADE,
        idx INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, ref TEXT,
        PRIMARY KEY(node_id,idx)
    );
    """,
    """
    CREATE VIEW orphan_volume AS
      SELECT t.id AS transfer_id, v.node_id, v.idx, v.size, v.sha256, v.ref,
             (n.size + t.volume_size - 1) / t.volume_size AS total_volumes
      FROM volume v
      JOIN node n ON n.id=v.node_id
      JOIN transfer t ON t.node_id=v.node_id
      WHERE t.direction='up' AND t.state='cancelled';
    """,
    """
    ALTER TABLE node ADD COLUMN source_created_at INTEGER;
    ALTER TABLE node ADD COLUMN source_modified_at INTEGER;
    """,
    """
    ALTER TABLE transfer ADD COLUMN dest_root TEXT;
    """,
    """
    ALTER TABLE transfer ADD COLUMN pause_reason TEXT;
    ALTER TABLE transfer ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE transfer ADD COLUMN defer_count INTEGER NOT NULL DEFAULT 0;
    UPDATE transfer SET pause_reason='user' WHERE state='paused' AND pause_reason IS NULL;
    """,
    """
    CREATE TABLE purge_job(
        id INTEGER PRIMARY KEY,
        state TEXT NOT NULL CHECK(state IN ('reserved','tombstone','deleting','done','rejected')),
        plan TEXT NOT NULL,
        tombstone_seq INTEGER REFERENCES journal(seq),
        error_code TEXT, error_message TEXT
    );
    CREATE UNIQUE INDEX purge_single_active ON purge_job((1))
        WHERE state NOT IN ('done','rejected');
    CREATE TABLE purge_volume(
        job_id INTEGER NOT NULL REFERENCES purge_job(id),
        message_id INTEGER NOT NULL CHECK(message_id > 0),
        state TEXT NOT NULL CHECK(state IN ('pending','uncertain','done')),
        PRIMARY KEY(job_id,message_id)
    );
    """,
    """
    ALTER TABLE purge_volume ADD COLUMN server_ack INTEGER NOT NULL DEFAULT 0
        CHECK(server_ack IN (0,1));
    """,
    """
    ALTER TABLE purge_job ADD COLUMN retention_checked_at_ns INTEGER;
    """,
    """
    ALTER TABLE transfer ADD COLUMN upload_fingerprint TEXT;
    ALTER TABLE transfer ADD COLUMN upload_manifest TEXT;
    """,
    """
    ALTER TABLE transfer ADD COLUMN dest_identity TEXT;
    ALTER TABLE transfer ADD COLUMN download_stage TEXT;
    """,
    """
    ALTER TABLE transfer ADD COLUMN telegram_import TEXT;
    ALTER TABLE transfer ADD COLUMN verified_sha256 INTEGER CHECK(verified_sha256 IN (0,1));
    ALTER TABLE node ADD COLUMN telegram_message_at INTEGER;
    ALTER TABLE node ADD COLUMN integrity TEXT CHECK(integrity IN ('unknown','recorded','known'));
    """,
    """
    DROP VIEW IF EXISTS orphan_volume;
    CREATE TABLE transfer_v2(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node_id TEXT NOT NULL CHECK(length(node_id) > 0),
        direction TEXT NOT NULL CHECK(direction IN ('up','down')),
        state TEXT NOT NULL CHECK(state IN ('queued','running','paused','retry','failed','done',
                                           'cancelled')),
        path TEXT NOT NULL, source_signature TEXT, volume_size INTEGER NOT NULL,
        checkpoint INTEGER NOT NULL DEFAULT 0, bytes_done INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
        active_seconds REAL NOT NULL DEFAULT 0, error TEXT, command TEXT,
        dest_root TEXT, pause_reason TEXT,
        priority INTEGER NOT NULL DEFAULT 0, defer_count INTEGER NOT NULL DEFAULT 0,
        upload_fingerprint TEXT, upload_manifest TEXT,
        dest_identity TEXT, download_stage TEXT,
        telegram_import TEXT, verified_sha256 INTEGER CHECK(verified_sha256 IN (0,1))
    );
    INSERT INTO transfer_v2(
        id, node_id, direction, state, path, source_signature, volume_size, checkpoint,
        bytes_done, attempts, retry_at, active_seconds, error, command, dest_root,
        pause_reason, priority, defer_count, upload_fingerprint, upload_manifest,
        dest_identity, download_stage, telegram_import, verified_sha256
    )
    SELECT
        id, node_id, direction, state, path, source_signature, volume_size, checkpoint,
        bytes_done, attempts, retry_at, active_seconds, error, command, dest_root,
        pause_reason, priority, defer_count, upload_fingerprint, upload_manifest,
        dest_identity, download_stage, telegram_import, verified_sha256
    FROM transfer;
    DROP TABLE transfer;
    ALTER TABLE transfer_v2 RENAME TO transfer;
    CREATE INDEX transfer_queue ON transfer(state,retry_at,id);
    CREATE UNIQUE INDEX transfer_dest ON transfer(path) WHERE direction='down'
      AND state IN ('queued','running','paused','retry');
    CREATE INDEX transfer_node ON transfer(node_id);
    CREATE TRIGGER transfer_node_fk_insert BEFORE INSERT ON transfer
    WHEN NOT EXISTS (SELECT 1 FROM node WHERE id = NEW.node_id)
    BEGIN
        SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed');
    END;
    CREATE TRIGGER transfer_node_fk_update BEFORE UPDATE OF node_id ON transfer
    WHEN NOT EXISTS (SELECT 1 FROM node WHERE id = NEW.node_id)
    BEGIN
        SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed');
    END;

    CREATE TABLE volume_v2(
        node_id TEXT NOT NULL CHECK(length(node_id) > 0),
        idx INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, ref TEXT,
        PRIMARY KEY(node_id,idx)
    );
    INSERT INTO volume_v2(node_id, idx, size, sha256, ref)
    SELECT node_id, idx, size, sha256, ref FROM volume;
    DROP TABLE volume;
    ALTER TABLE volume_v2 RENAME TO volume;
    CREATE TRIGGER volume_node_fk_insert BEFORE INSERT ON volume
    WHEN NOT EXISTS (SELECT 1 FROM node WHERE id = NEW.node_id)
    BEGIN
        SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed');
    END;
    CREATE TRIGGER volume_node_fk_update BEFORE UPDATE OF node_id ON volume
    WHEN NOT EXISTS (SELECT 1 FROM node WHERE id = NEW.node_id)
    BEGIN
        SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed');
    END;

    CREATE VIEW orphan_volume AS
      SELECT t.id AS transfer_id, v.node_id, v.idx, v.size, v.sha256, v.ref,
             (n.size + t.volume_size - 1) / t.volume_size AS total_volumes
      FROM volume v
      JOIN node n ON n.id=v.node_id
      JOIN transfer t ON t.node_id=v.node_id
      WHERE t.direction='up' AND t.state='cancelled';

    ALTER TABLE node ADD COLUMN rev TEXT NOT NULL DEFAULT '';
    ALTER TABLE node ADD COLUMN content_rev TEXT NOT NULL DEFAULT '';

    CREATE TABLE sync_state(
        id INTEGER PRIMARY KEY CHECK(id = 1),
        mode TEXT NOT NULL DEFAULT 'single' CHECK(mode IN ('single','multi')),
        writer_device TEXT,
        fence_message_id INTEGER CHECK(fence_message_id IS NULL OR fence_message_id > 0),
        fence_seq INTEGER CHECK(fence_seq IS NULL OR fence_seq > 0),
        genesis_hash TEXT,
        watermark_message_id INTEGER NOT NULL DEFAULT 0 CHECK(watermark_message_id >= 0),
        last_folded_message_id INTEGER NOT NULL DEFAULT 0 CHECK(last_folded_message_id >= 0),
        stable_horizon_message_id INTEGER NOT NULL DEFAULT 0 CHECK(stable_horizon_message_id >= 0),
        stable_horizon_at_ns INTEGER,
        read_only_reason TEXT,
        dseq INTEGER NOT NULL DEFAULT 0 CHECK(dseq >= 0),
        last_local_op_id TEXT NOT NULL DEFAULT ''
    );
    INSERT OR IGNORE INTO sync_state(id) VALUES(1);

    CREATE TABLE sync_event(
        message_id INTEGER PRIMARY KEY CHECK(message_id > 0),
        op_id TEXT NOT NULL,
        device TEXT NOT NULL,
        dseq INTEGER NOT NULL CHECK(dseq >= 1),
        dprev TEXT NOT NULL,
        base INTEGER NOT NULL CHECK(base >= 1),
        at INTEGER NOT NULL,
        body TEXT NOT NULL,
        caption TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'confirmed'
            CHECK(status IN ('confirmed','applied','duplicate','quarantined','invalid'))
    );
    CREATE INDEX sync_event_op_id ON sync_event(op_id);
    CREATE INDEX sync_event_device_dseq ON sync_event(device, dseq);

    CREATE TABLE sync_outbox(
        dseq INTEGER PRIMARY KEY CHECK(dseq >= 1),
        op_id TEXT UNIQUE NOT NULL,
        body TEXT NOT NULL,
        caption TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending'
            CHECK(state IN ('pending','in_flight','uncertain','confirmed')),
        message_id INTEGER CHECK(message_id IS NULL OR message_id > 0),
        created_at_ns INTEGER NOT NULL
    );
    CREATE INDEX sync_outbox_state ON sync_outbox(state, dseq);

    CREATE TABLE sync_device(
        device TEXT PRIMARY KEY,
        label TEXT NOT NULL DEFAULT '',
        hello_msg INTEGER NOT NULL CHECK(hello_msg > 0),
        dseq INTEGER NOT NULL CHECK(dseq >= 1),
        last_op TEXT NOT NULL,
        ack_base INTEGER NOT NULL DEFAULT 0 CHECK(ack_base >= 0),
        status TEXT NOT NULL DEFAULT 'active'
            CHECK(status IN ('active','quarantined','forked','retired'))
    );

    CREATE TABLE sync_quarantine(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id INTEGER NOT NULL CHECK(message_id > 0),
        device TEXT,
        dseq INTEGER,
        op_id TEXT,
        reason TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        body TEXT NOT NULL,
        caption TEXT NOT NULL,
        recorded_at_ns INTEGER NOT NULL
    );
    CREATE UNIQUE INDEX sync_quarantine_msg ON sync_quarantine(message_id, reason);

    CREATE TABLE sync_tombstone(
        node_id TEXT PRIMARY KEY,
        message_id INTEGER NOT NULL CHECK(message_id > 0),
        parent_id TEXT,
        volumes TEXT NOT NULL
    );

    CREATE TABLE sync_conflict(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id INTEGER NOT NULL CHECK(message_id > 0),
        op_index INTEGER NOT NULL CHECK(op_index >= 0),
        code TEXT NOT NULL,
        node_id TEXT,
        detail TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE sync_checkpoint(
        upto INTEGER PRIMARY KEY CHECK(upto > 0),
        op_id TEXT NOT NULL,
        device TEXT NOT NULL,
        fence INTEGER NOT NULL CHECK(fence > 0),
        state_hash TEXT NOT NULL,
        state_json TEXT NOT NULL,
        remote_message_id INTEGER CHECK(remote_message_id IS NULL OR remote_message_id > 0)
    );
    """,
)

data class StorageIdentity(
    val environment: String,
    val chatId: Long,
    val namespace: String,
    val protocolVersion: Int = STORAGE_PROTOCOL_VERSION,
) {
    init {
        if (environment !in VALID_ENVIRONMENTS ||
            chatId == 0L ||
            chatId == Long.MIN_VALUE ||
            abs(chatId) >= MAX_CHAT_ID_EXCLUSIVE ||
            (environment != "simulation" && chatId >= 0L) ||
            !isNamespace(namespace)
        ) {
            throw VaultError("config", "Identidade de armazenamento inválida.")
        }
        if (protocolVersion != STORAGE_PROTOCOL_VERSION) {
            throw VaultError("config", "Versão do protocolo de armazenamento não suportada.")
        }
    }

    fun toCanonicalJson(): JsonObject = JsonObject(
        mapOf(
            "chat_id" to JsonInt(chatId),
            "environment" to JsonString(environment),
            "namespace" to JsonString(namespace),
            "protocol_version" to JsonInt(protocolVersion.toLong()),
        ),
    )
}

data class CatalogNode(
    val id: String,
    val parentId: String?,
    val kind: String,
    val name: String,
    val size: Long?,
    val sha256: String?,
    val mime: String?,
    val state: String,
    val favorite: Boolean,
    val trashedAt: Long?,
    val createdAt: Long,
    val modifiedAt: Long,
    val openedAt: Long?,
    val sourceCreatedAt: Long? = null,
    val sourceModifiedAt: Long? = null,
    val telegramMessageAt: Long? = null,
    val integrity: String? = null,
    val rev: String = "",
    val contentRev: String = "",
)

data class SyncStateSummary(
    val deviceId: String,
    val mode: SyncMode,
    val writerDevice: String?,
    val fenceMessageId: Long?,
    val fenceSeq: Long?,
    val genesisHash: String?,
    val watermarkMessageId: Long,
    val lastFoldedMessageId: Long,
    val stableHorizonMessageId: Long,
    val stableHorizonAtNs: Long?,
    val readOnlyReason: String?,
    val dseq: Long,
    val lastLocalOpId: String,
)

data class TrashRetention(
    val nodeId: String,
    val expiresAtNs: Long,
    val remainingNs: Long,
) {
    val eligible: Boolean
        get() = remainingNs == 0L
}

data class CatalogChange(
    val nodeId: String,
    val action: String,
    val value: Any? = null,
)

data class FileFacts(
    val volumeCount: Int?,
    val verifiedDownload: Boolean,
)

data class SyncEventRow(
    val messageId: Long,
    val opId: String,
    val device: String,
    val dseq: Long,
    val dprev: String,
    val base: Long,
    val at: Long,
    val body: String,
    val caption: String,
    val status: String,
)

data class SyncDeviceRow(
    val device: String,
    val label: String,
    val helloMsg: Long,
    val dseq: Long,
    val lastOp: String,
    val ackBase: Long,
    val status: String,
)

data class SyncCheckpointRow(
    val upto: Long,
    val opId: String,
    val device: String,
    val fence: Long,
    val stateHash: String,
    val stateJson: String,
    val remoteMessageId: Long? = null,
)

class CatalogStore(
    val db: VaultSqlDatabase,
    identity: StorageIdentity? = null,
) : Closeable {
    init {
        try {
            if (identity != null) {
                checkStorageIdentity(db, identity, allowUnbound = true)
            }
            db.exec("PRAGMA foreign_keys = ON")
            db.exec("PRAGMA journal_mode = WAL")
            db.exec("PRAGMA synchronous = FULL")

            val currentVersion = db.queryOne("PRAGMA user_version") { it.getInt(0) } ?: 0
            if (currentVersion > CATALOG_SCHEMA_VERSION) {
                throw VaultError("schema_version", "Versão do catálogo não suportada.")
            }
            for (index in currentVersion until CATALOG_SCHEMA_VERSION) {
                val targetVersion = index + 1
                db.inTransaction { tx ->
                    tx.execScript(CATALOG_MIGRATIONS[index])
                    tx.exec("PRAGMA user_version = $targetVersion")
                }
            }

            db.inTransaction { tx ->
                if (identity != null) {
                    checkStorageIdentity(tx, identity, allowUnbound = true)
                    tx.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES('identity', ?)",
                        listOf(CanonicalJson.encode(identity.toCanonicalJson())),
                    )
                }
                ensureDeviceId(tx)
            }
        } catch (t: Throwable) {
            runCatching { db.close() }
            throw t
        }
    }

    override fun close() {
        db.close()
    }

    fun <T> transaction(block: (VaultSqlDatabase) -> T): T = db.inTransaction(block)

    fun deviceId(): String = db.inTransaction { tx -> ensureDeviceId(tx) }

    fun syncState(): SyncStateSummary = db.inTransaction { tx ->
        val devId = ensureDeviceId(tx)
        tx.queryOne("SELECT * FROM sync_state WHERE id = 1") { c ->
            SyncStateSummary(
                deviceId = devId,
                mode = c.getString("mode") ?: "single",
                writerDevice = c.getString("writer_device"),
                fenceMessageId = c.getLongOrNull("fence_message_id"),
                fenceSeq = c.getLongOrNull("fence_seq"),
                genesisHash = c.getString("genesis_hash"),
                watermarkMessageId = c.getLong("watermark_message_id"),
                lastFoldedMessageId = c.getLong("last_folded_message_id"),
                stableHorizonMessageId = c.getLong("stable_horizon_message_id"),
                stableHorizonAtNs = c.getLongOrNull("stable_horizon_at_ns"),
                readOnlyReason = c.getString("read_only_reason"),
                dseq = c.getLong("dseq"),
                lastLocalOpId = c.getString("last_local_op_id") ?: "",
            )
        } ?: throw VaultError("integrity", "Registro sync_state ausente.")
    }

    fun get(nodeId: String): CatalogNode = db.inTransaction { tx ->
        requireNode(tx, nodeId, visible = false)
    }

    fun getManifest(nodeId: String): JsonObject? = db.inTransaction { tx ->
        tx.queryOne("SELECT manifest FROM node WHERE id = ?", listOf(nodeId)) { c ->
            c.getString(0)?.let(CanonicalJson::decode)
        } ?: run {
            requireNode(tx, nodeId, visible = false)
            null
        }
    }

    fun fileFacts(nodeId: String): FileFacts = db.inTransaction { tx ->
        val manifestRaw = tx.queryOne("SELECT manifest FROM node WHERE id = ?", listOf(nodeId)) { c ->
            c.getString(0)
        }
        if (manifestRaw == null) {
            requireNode(tx, nodeId, visible = false)
            return@inTransaction FileFacts(volumeCount = null, verifiedDownload = false)
        }
        val volumeCount = CanonicalJson.decode(manifestRaw).requireArray("volumes").elements.size
        val verified = tx.queryOne(
            "SELECT 1 FROM transfer WHERE node_id = ? AND direction = 'down' AND state = 'done' " +
                "AND verified_sha256 IS NOT 0 LIMIT 1",
            listOf(nodeId),
        ) { it.getInt(0) } != null
        FileFacts(volumeCount = volumeCount, verifiedDownload = verified)
    }

    fun mkdirLocal(
        name: String,
        parentId: String? = null,
        id: String = randomHexId32(),
        nowNs: Long = currentTimeNs(),
    ): String = db.inTransaction { tx ->
        requirePurgeTombstoneInTx(tx)
        val nodeId = createNodeInTx(tx, name = name, parentId = parentId, id = id, nowNs = nowNs)
        recordJournalInTx(tx, "mkdir", listOf(nodeId))
        nodeId
    }

    fun changeLocal(
        changes: List<CatalogChange>,
        nowNs: Long = currentTimeNs(),
    ) {
        if (changes.isEmpty()) return
        db.inTransaction { tx ->
            requirePurgeTombstoneInTx(tx)
            for (change in changes) {
                applyChangeInTx(tx, change, nowNs)
            }
            recordJournalInTx(tx, "batch", changes.map { it.nodeId }.distinct())
        }
    }

    private fun applyChangeInTx(tx: VaultSqlDatabase, change: CatalogChange, nowNs: Long) {
        val action = change.action
        val row = requireNode(tx, change.nodeId, visible = action != "restore")
        try {
            when (action) {
                "rename" -> {
                    val newName = change.value as? String
                        ?: throw VaultError("invalid_name", "Nome inválido.")
                    tx.execute(
                        "UPDATE node SET name = ?, name_key = ?, modified_at = ? WHERE id = ?",
                        listOf(newName, nameKey(newName), nowNs, change.nodeId),
                    )
                }
                "move" -> {
                    val dest = change.value as? String
                    if (change.value != null && dest == null) {
                        throw VaultError("invalid_change", "Destino inválido.")
                    }
                    requireParent(tx, dest)
                    if (dest != null && dest in subtreeInTx(tx, change.nodeId)) {
                        throw VaultError("cycle", "Mover o objeto criaria um ciclo.")
                    }
                    tx.execute(
                        "UPDATE node SET parent_id = ?, modified_at = ? WHERE id = ?",
                        listOf(dest, nowNs, change.nodeId),
                    )
                }
                "trash" -> {
                    tx.execute(
                        "UPDATE node SET trashed_at = ?, modified_at = ? WHERE id = ?",
                        listOf(nowNs, nowNs, change.nodeId),
                    )
                }
                "restore" -> {
                    if (row.trashedAt == null || row.state != "ready") {
                        throw VaultError("invalid_state", "Objeto fora da lixeira.")
                    }
                    requireParent(tx, row.parentId)
                    tx.execute(
                        "UPDATE node SET trashed_at = NULL, modified_at = ? WHERE id = ?",
                        listOf(nowNs, change.nodeId),
                    )
                }
                "favorite" -> {
                    val fav = change.value as? Boolean
                        ?: throw VaultError("invalid_change", "Alteração inválida.")
                    tx.execute(
                        "UPDATE node SET favorite = ? WHERE id = ?",
                        listOf(if (fav) 1L else 0L, change.nodeId),
                    )
                }
                "open" -> {
                    tx.execute(
                        "UPDATE node SET opened_at = ? WHERE id = ?",
                        listOf(nowNs, change.nodeId),
                    )
                }
                else -> throw VaultError("invalid_change", "Alteração inválida.")
            }
        } catch (exc: SqlConstraintException) {
            if (isSiblingConflict(exc)) {
                throw VaultError("name_conflict", "Nome em conflito na pasta.")
            }
            throw exc
        }
    }

    fun list(parentId: String? = null): List<CatalogNode> = db.inTransaction { tx ->
        requireParent(tx, parentId)
        tx.query(
            "SELECT * FROM node WHERE parent_id IS ? AND trashed_at IS NULL " +
                "AND state = 'ready' ORDER BY kind DESC, name_key, id",
            listOf(parentId),
            ::nodeFromCursor,
        )
    }

    fun search(text: String, limit: Int = 100): List<CatalogNode> {
        val normalized = Normalizer2.getNFCInstance().normalize(text)
        val words = FTS_TOKEN_REGEX.findAll(normalized).map { it.value }.toList()
        if (words.isEmpty()) return emptyList()
        val ftsQuery = words.joinToString(" AND ") { "\"$it\"*" }
        val boundedLimit = limit.coerceIn(0, 1000)
        return db.inTransaction { tx ->
            tx.query(
                "SELECT n.* FROM node_fts f JOIN node n ON f.rowid = n.rowid " +
                    "WHERE node_fts MATCH ? AND n.state = 'ready' AND n.id IN (SELECT id FROM visible) " +
                    "ORDER BY rank, n.name_key, n.id LIMIT ?",
                listOf(ftsQuery, boundedLimit.toLong()),
                ::nodeFromCursor,
            )
        }
    }

    fun favorites(): List<CatalogNode> = db.inTransaction { tx ->
        tx.query(
            "SELECT * FROM node WHERE favorite = 1 AND state = 'ready' " +
                "AND id IN (SELECT id FROM visible) ORDER BY name_key, id",
            emptyList(),
            ::nodeFromCursor,
        )
    }

    fun recents(limit: Int = 50): List<CatalogNode> {
        val boundedLimit = limit.coerceIn(0, 1000)
        return db.inTransaction { tx ->
            tx.query(
                "SELECT * FROM node WHERE opened_at IS NOT NULL AND state = 'ready' " +
                    "AND id IN (SELECT id FROM visible) ORDER BY opened_at DESC, id LIMIT ?",
                listOf(boundedLimit.toLong()),
                ::nodeFromCursor,
            )
        }
    }

    fun trash(): List<CatalogNode> = db.inTransaction { tx ->
        tx.query(
            "SELECT * FROM node WHERE trashed_at IS NOT NULL AND state = 'ready' " +
                "AND (parent_id IS NULL OR parent_id IN (SELECT id FROM visible)) " +
                "ORDER BY trashed_at DESC, id",
            emptyList(),
            ::nodeFromCursor,
        )
    }

    fun trashRetention(nowNs: Long): List<TrashRetention> = db.inTransaction { tx ->
        data class NodeMeta(val id: String, val parentId: String?, val state: String, val trashedAt: Long?)

        val children = HashMap<String?, MutableList<String>>()
        val states = HashMap<String, NodeMeta>()
        tx.query("SELECT id, parent_id, state, trashed_at FROM node ORDER BY id") { c ->
            NodeMeta(
                id = c.getString("id")!!,
                parentId = c.getString("parent_id"),
                state = c.getString("state")!!,
                trashedAt = c.getLongOrNull("trashed_at"),
            )
        }.forEach { meta ->
            children.getOrPut(meta.parentId) { ArrayList() }.add(meta.id)
            states[meta.id] = meta
        }

        val entries = ArrayList<TrashRetention>()
        val stack = ArrayDeque<Pair<String, Long?>>()
        val roots = children[null].orEmpty()
        for (i in roots.indices.reversed()) {
            stack.addLast(roots[i] to null)
        }
        while (stack.isNotEmpty()) {
            val (nodeId, inherited) = stack.removeLast()
            val node = states.getValue(nodeId)
            val own = node.trashedAt
            val stamp = when {
                own == null -> inherited
                inherited == null -> own
                else -> maxOf(inherited, own)
            }
            if (stamp != null && node.state == "ready") {
                val deadline = stamp + TRASH_RETENTION_NS
                val remaining = if (deadline > nowNs) deadline - nowNs else 0L
                entries.add(TrashRetention(nodeId = nodeId, expiresAtNs = deadline, remainingNs = remaining))
            }
            val nodeChildren = children[nodeId].orEmpty()
            for (i in nodeChildren.indices.reversed()) {
                stack.addLast(nodeChildren[i] to stamp)
            }
        }
        entries
    }

    fun subtree(nodeId: String): List<String> = db.inTransaction { tx ->
        tx.query(
            "WITH RECURSIVE tree(id) AS (" +
                "SELECT ? UNION ALL " +
                "SELECT n.id FROM node n JOIN tree ON n.parent_id = tree.id" +
                ") SELECT id FROM tree",
            listOf(nodeId),
        ) { c -> c.getString(0)!! }
    }

    fun nextLocalDseq(): Pair<Long, String> = db.inTransaction { tx ->
        nextLocalDseqInTx(tx)
    }

    internal fun nextLocalDseqInTx(tx: VaultSqlDatabase): Pair<Long, String> =
        tx.queryOne("SELECT dseq, last_local_op_id FROM sync_state WHERE id = 1") { c ->
            (c.getLong("dseq") + 1L) to (c.getString("last_local_op_id") ?: "")
        } ?: throw VaultError("integrity", "Registro sync_state ausente.")

    internal fun ensureDeviceIdInTx(tx: VaultSqlDatabase): String = ensureDeviceId(tx)

    internal fun requireNodeInTx(tx: VaultSqlDatabase, nodeId: String, visible: Boolean = false): CatalogNode =
        requireNode(tx, nodeId, visible = visible)

    internal fun requireParentInTx(tx: VaultSqlDatabase, parentId: String?) =
        requireParent(tx, parentId)

    internal fun subtreeInTx(tx: VaultSqlDatabase, nodeId: String): List<String> =
        tx.query(
            "WITH RECURSIVE tree(id) AS (" +
                "SELECT ? UNION ALL " +
                "SELECT n.id FROM node n JOIN tree ON n.parent_id = tree.id" +
                ") SELECT id FROM tree",
            listOf(nodeId),
        ) { c -> c.getString(0)!! }

    internal fun requirePurgeTombstoneInTx(tx: VaultSqlDatabase) {
        val active = tx.queryOne(
            "SELECT 1 FROM purge_job WHERE state IN ('reserved', 'tombstone') LIMIT 1",
        ) { it.getInt(0) }
        if (active != null) {
            throw VaultError(
                "purge_pending",
                "Aguarde a confirmação da exclusão no catálogo remoto.",
            )
        }
    }

    internal fun createNodeInTx(
        tx: VaultSqlDatabase,
        name: String,
        parentId: String?,
        id: String = randomHexId32(),
        size: Long? = null,
        mime: String? = null,
        sourceCreatedAt: Long? = null,
        sourceModifiedAt: Long? = null,
        nowNs: Long = currentTimeNs(),
    ): String {
        requireParent(tx, parentId)
        val key = nameKey(name)
        val isFile = size != null
        try {
            tx.execute(
                "INSERT INTO node(" +
                    "id, parent_id, kind, name, name_key, size, sha256, mime, state, manifest, " +
                    "favorite, trashed_at, created_at, modified_at, opened_at, " +
                    "source_created_at, source_modified_at" +
                    ") VALUES(?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, 0, NULL, ?, ?, NULL, ?, ?)",
                listOf(
                    id,
                    parentId,
                    if (isFile) "file" else "folder",
                    name,
                    key,
                    size,
                    mime,
                    if (isFile) "uploading" else "ready",
                    nowNs,
                    nowNs,
                    sourceCreatedAt,
                    sourceModifiedAt,
                ),
            )
        } catch (exc: SqlConstraintException) {
            if (isSiblingConflict(exc)) {
                throw VaultError("name_conflict", "Nome em conflito na pasta.")
            }
            throw exc
        }
        return id
    }

    internal fun recordJournalInTx(
        tx: VaultSqlDatabase,
        op: String,
        nodeIds: List<String>,
        deleted: List<String> = emptyList(),
        tokenGenerator: () -> String = ::randomHexId32,
    ) {
        val nodeObjects = nodeIds.distinct().map { nid ->
            tx.queryOne("SELECT * FROM node WHERE id = ?", listOf(nid)) { c ->
                val manifestRaw = c.getString("manifest")
                JsonObject(
                    mapOf(
                        "created_at" to JsonInt(c.getLong("created_at")),
                        "favorite" to JsonBool(c.getInt("favorite") != 0),
                        "id" to JsonString(c.getString("id")!!),
                        "integrity" to (c.getString("integrity")?.let(::JsonString) ?: JsonNull),
                        "kind" to JsonString(c.getString("kind")!!),
                        "manifest" to (manifestRaw?.let(::JsonString) ?: JsonNull),
                        "mime" to (c.getString("mime")?.let(::JsonString) ?: JsonNull),
                        "modified_at" to JsonInt(c.getLong("modified_at")),
                        "name" to JsonString(c.getString("name")!!),
                        "opened_at" to (c.getLongOrNull("opened_at")?.let(::JsonInt) ?: JsonNull),
                        "parent_id" to (c.getString("parent_id")?.let(::JsonString) ?: JsonNull),
                        "sha256" to (c.getString("sha256")?.let(::JsonString) ?: JsonNull),
                        "size" to (c.getLongOrNull("size")?.let(::JsonInt) ?: JsonNull),
                        "source_created_at" to (c.getLongOrNull("source_created_at")?.let(::JsonInt) ?: JsonNull),
                        "source_modified_at" to (c.getLongOrNull("source_modified_at")?.let(::JsonInt) ?: JsonNull),
                        "state" to JsonString(c.getString("state")!!),
                        "telegram_message_at" to (c.getLongOrNull("telegram_message_at")?.let(::JsonInt) ?: JsonNull),
                        "trashed_at" to (c.getLongOrNull("trashed_at")?.let(::JsonInt) ?: JsonNull),
                    ),
                )
            } ?: throw VaultError("not_found", "Objeto não encontrado.")
        }
        val payload = CanonicalJson.encode(
            JsonObject(
                mapOf(
                    "deleted" to JsonArray(deleted.map(::JsonString)),
                    "nodes" to JsonArray(nodeObjects),
                ),
            ),
        )
        val head = tx.queryOne("SELECT seq, token FROM journal ORDER BY seq DESC LIMIT 1") { c ->
            c.getLong(0) to (c.getString(1) ?: "")
        }
        val seq = (head?.first ?: 0L) + 1L
        val prev = head?.second ?: ""
        tx.execute(
            "INSERT INTO journal(seq, token, prev, op, payload) VALUES(?, ?, ?, ?, ?)",
            listOf(seq, tokenGenerator(), prev, op, payload),
        )
    }

    internal fun requirePurgeIdleInTx(tx: VaultSqlDatabase) {
        val active = tx.queryOne(
            "SELECT 1 FROM purge_job WHERE state NOT IN ('done', 'rejected') LIMIT 1",
        ) { it.getInt(0) }
        if (active != null) {
            throw VaultError(
                "purge_pending",
                "Conclua o lote pendente antes de excluir ou recuperar itens.",
            )
        }
    }

    fun enqueueOutbox(
        opId: String,
        body: String,
        caption: String,
        expectedDseq: Long? = null,
        createdAtNs: Long = currentTimeNs(),
    ): OutboxEntry = db.inTransaction { tx ->
        enqueueOutboxInTx(
            tx = tx,
            opId = opId,
            body = body,
            caption = caption,
            expectedDseq = expectedDseq,
            createdAtNs = createdAtNs,
        )
    }

    internal fun enqueueOutboxInTx(
        tx: VaultSqlDatabase,
        opId: String,
        body: String,
        caption: String,
        expectedDseq: Long? = null,
        createdAtNs: Long = currentTimeNs(),
    ): OutboxEntry {
        if (!isId(opId)) {
            throw VaultError("integrity", "op_id inválido para outbox.")
        }
        if (body.isEmpty() || caption.isEmpty()) {
            throw VaultError("integrity", "Corpo ou legenda inválidos para outbox.")
        }
        val currentDseq = tx.queryOne("SELECT dseq FROM sync_state WHERE id = 1") { it.getLong(0) }
            ?: throw VaultError("integrity", "Registro sync_state ausente.")
        val nextDseq = currentDseq + 1L
        if (expectedDseq != null && expectedDseq != nextDseq) {
            throw VaultError("integrity", "Sequência local dseq divergente.")
        }
        tx.execute(
            "UPDATE sync_state SET dseq = ?, last_local_op_id = ? WHERE id = 1",
            listOf(nextDseq, opId),
        )
        try {
            tx.execute(
                "INSERT INTO sync_outbox(dseq, op_id, body, caption, state, message_id, created_at_ns) " +
                    "VALUES(?, ?, ?, ?, 'pending', NULL, ?)",
                listOf(nextDseq, opId, body, caption, createdAtNs),
            )
        } catch (exc: SqlConstraintException) {
            throw VaultError("integrity", "Conflito ao inserir na outbox: ${exc.message}")
        }
        return OutboxEntry(
            dseq = nextDseq,
            opId = opId,
            body = body,
            caption = caption,
            state = "pending",
            messageId = null,
            createdAtNs = createdAtNs,
        )
    }

    fun outboxEntries(state: String? = null): List<OutboxEntry> = db.inTransaction { tx ->
        if (state == null) {
            tx.query("SELECT * FROM sync_outbox ORDER BY dseq", emptyList(), ::outboxFromCursor)
        } else {
            tx.query(
                "SELECT * FROM sync_outbox WHERE state = ? ORDER BY dseq",
                listOf(state),
                ::outboxFromCursor,
            )
        }
    }

    fun updateOutboxState(dseq: Long, state: String, messageId: Long? = null) {
        db.inTransaction { tx ->
            val updated = tx.execute(
                "UPDATE sync_outbox SET state = ?, message_id = COALESCE(?, message_id) WHERE dseq = ?",
                listOf(state, messageId, dseq),
            )
            if (updated == 0) {
                throw VaultError("not_found", "Entrada de outbox dseq=$dseq não encontrada.")
            }
        }
    }

    fun recordConfirmedEvents(events: List<RawConfirmedEvent>, canonical: FoldState) {
        db.inTransaction { tx ->
            recordConfirmedEventsInternal(tx, events, canonical)
        }
    }

    fun syncEvents(status: String? = null): List<SyncEventRow> = db.inTransaction { tx ->
        val mapper: (SqlCursor) -> SyncEventRow = { c ->
            SyncEventRow(
                messageId = c.getLong("message_id"),
                opId = c.getString("op_id")!!,
                device = c.getString("device")!!,
                dseq = c.getLong("dseq"),
                dprev = c.getString("dprev")!!,
                base = c.getLong("base"),
                at = c.getLong("at"),
                body = c.getString("body")!!,
                caption = c.getString("caption")!!,
                status = c.getString("status")!!,
            )
        }
        if (status == null) {
            tx.query("SELECT * FROM sync_event ORDER BY message_id", emptyList(), mapper)
        } else {
            tx.query("SELECT * FROM sync_event WHERE status = ? ORDER BY message_id", listOf(status), mapper)
        }
    }

    fun syncDevices(): List<SyncDeviceRow> = db.inTransaction { tx ->
        tx.query("SELECT * FROM sync_device ORDER BY device") { c ->
            SyncDeviceRow(
                device = c.getString("device")!!,
                label = c.getString("label") ?: "",
                helloMsg = c.getLong("hello_msg"),
                dseq = c.getLong("dseq"),
                lastOp = c.getString("last_op")!!,
                ackBase = c.getLong("ack_base"),
                status = c.getString("status")!!,
            )
        }
    }

    fun syncQuarantine(): List<QuarantineRecord> = db.inTransaction { tx ->
        tx.query("SELECT * FROM sync_quarantine ORDER BY message_id, id") { c ->
            QuarantineRecord(
                messageId = c.getLong("message_id"),
                device = c.getString("device"),
                dseq = c.getLongOrNull("dseq"),
                opId = c.getString("op_id"),
                reason = c.getString("reason")!!,
                detail = c.getString("detail") ?: "",
                body = c.getString("body")!!,
                caption = c.getString("caption")!!,
                recordedAtNs = c.getLong("recorded_at_ns"),
            )
        }
    }

    fun syncTombstones(): Map<String, TombstoneRecord> = db.inTransaction { tx ->
        val map = LinkedHashMap<String, TombstoneRecord>()
        tx.query("SELECT * FROM sync_tombstone ORDER BY node_id") { c ->
            val nodeId = c.getString("node_id")!!
            val rawVolumes = c.getString("volumes") ?: "[]"
            val volumes = parseVolumesJsonArray(rawVolumes)
            map[nodeId] = TombstoneRecord(
                msg = c.getLong("message_id"),
                parent = c.getString("parent_id"),
                volumes = volumes,
            )
        }
        map
    }

    fun syncConflicts(): List<ConflictRecord> = db.inTransaction { tx ->
        tx.query("SELECT * FROM sync_conflict ORDER BY id") { c ->
            ConflictRecord(
                msg = c.getLong("message_id"),
                index = c.getLong("op_index"),
                code = c.getString("code")!!,
                node = c.getString("node_id"),
                detail = c.getString("detail") ?: "",
            )
        }
    }

    fun saveCheckpoint(row: SyncCheckpointRow) {
        db.inTransaction { tx ->
            tx.execute(
                "INSERT OR REPLACE INTO sync_checkpoint(" +
                    "upto, op_id, device, fence, state_hash, state_json, remote_message_id" +
                    ") VALUES(?, ?, ?, ?, ?, ?, ?)",
                listOf(
                    row.upto,
                    row.opId,
                    row.device,
                    row.fence,
                    row.stateHash,
                    row.stateJson,
                    row.remoteMessageId,
                ),
            )
        }
    }

    fun syncCheckpoints(): List<SyncCheckpointRow> = db.inTransaction { tx ->
        tx.query("SELECT * FROM sync_checkpoint ORDER BY upto", emptyList(), ::checkpointFromCursor)
    }

    fun latestCheckpoint(): SyncCheckpointRow? = db.inTransaction { tx ->
        tx.queryOne(
            "SELECT * FROM sync_checkpoint ORDER BY upto DESC LIMIT 1",
            emptyList(),
            ::checkpointFromCursor,
        )
    }

    fun updateSyncFence(fenceMessageId: Long?, fenceSeq: Long?, genesisHash: String?) {
        db.inTransaction { tx ->
            tx.execute(
                "UPDATE sync_state SET fence_message_id = ?, fence_seq = ?, genesis_hash = ? WHERE id = 1",
                listOf(fenceMessageId, fenceSeq, genesisHash),
            )
        }
    }

    fun updateStableHorizon(messageId: Long, atNs: Long?) {
        db.inTransaction { tx ->
            tx.execute(
                "UPDATE sync_state SET stable_horizon_message_id = ?, stable_horizon_at_ns = ? WHERE id = 1",
                listOf(messageId, atNs),
            )
        }
    }

    fun genesisFromDb(): FoldState = db.inTransaction { tx ->
        val state = FoldState()
        tx.queryOne("SELECT * FROM sync_state WHERE id = 1") { c ->
            state.mode = c.getString("mode") ?: "single"
            state.writer = c.getString("writer_device")
            state.lastFoldedMessageId = c.getLong("last_folded_message_id")
            state.readOnlyReason = c.getString("read_only_reason")
        }

        tx.query("SELECT * FROM node WHERE state = 'ready' ORDER BY id") { c ->
            val manifestRaw = c.getString("manifest")
            val manifest = manifestRaw?.let(CanonicalJson::decode)
            val id = c.getString("id")!!
            state.nodes[id] = NodeState(
                id = id,
                parentId = c.getString("parent_id"),
                kind = c.getString("kind")!!,
                name = c.getString("name")!!,
                size = c.getLongOrNull("size"),
                sha256 = c.getString("sha256"),
                mime = c.getString("mime"),
                favorite = c.getInt("favorite") != 0,
                trashedAt = c.getLongOrNull("trashed_at"),
                createdAt = c.getLong("created_at"),
                modifiedAt = c.getLong("modified_at"),
                openedAt = c.getLongOrNull("opened_at"),
                sourceCreatedAt = c.getLongOrNull("source_created_at"),
                sourceModifiedAt = c.getLongOrNull("source_modified_at"),
                telegramMessageAt = c.getLongOrNull("telegram_message_at"),
                integrity = c.getString("integrity"),
                manifest = manifest,
                rev = c.getString("rev") ?: "",
                contentRev = c.getString("content_rev") ?: "",
            )
        }

        tx.query("SELECT * FROM sync_tombstone ORDER BY node_id") { c ->
            val nodeId = c.getString("node_id")!!
            val volumes = parseVolumesJsonArray(c.getString("volumes") ?: "[]")
            state.tombstones[nodeId] = TombstoneRecord(
                msg = c.getLong("message_id"),
                parent = c.getString("parent_id"),
                volumes = volumes,
            )
        }

        tx.query("SELECT * FROM sync_device ORDER BY device") { c ->
            val device = c.getString("device")!!
            val dseq = c.getLong("dseq")
            val lastOp = c.getString("last_op")!!
            state.devices[device] = DeviceRecord(
                helloMsg = c.getLong("hello_msg"),
                dseq = dseq,
                lastOp = lastOp,
                ackBase = c.getLong("ack_base"),
                status = c.getString("status")!!,
            )
            state.deviceLabels[device] = c.getString("label") ?: ""
            state.deviceOpHistory[device to dseq] = lastOp
            state.consumedOpIds.add(lastOp)
        }

        tx.query(
            "SELECT op_id, device, dseq FROM sync_event WHERE status = 'applied' ORDER BY message_id",
        ) { c ->
            val opId = c.getString("op_id")!!
            val device = c.getString("device")!!
            val dseq = c.getLong("dseq")
            state.deviceOpHistory[device to dseq] = opId
            state.consumedOpIds.add(opId)
        }

        tx.query("SELECT * FROM sync_conflict ORDER BY id") { c ->
            state.conflicts.add(
                ConflictRecord(
                    msg = c.getLong("message_id"),
                    index = c.getLong("op_index"),
                    code = c.getString("code")!!,
                    node = c.getString("node_id"),
                    detail = c.getString("detail") ?: "",
                ),
            )
        }

        state
    }

    fun applySyncProjection(
        canonical: FoldState,
        namespace: String,
        chatId: Long,
        fenceMessageId: Long = 1L,
    ): FoldState = db.inTransaction { tx ->
        applySyncProjectionInTx(tx, canonical, namespace, chatId, fenceMessageId)
    }

    fun foldAndMaterialize(
        events: List<RawConfirmedEvent>,
        namespace: String,
        chatId: Long,
        fenceMessageId: Long = 1L,
        genesis: FoldState? = null,
        recordEvents: Boolean = true,
    ): Pair<FoldState, FoldState> {
        val canonical = foldEvents(
            events = events,
            namespace = namespace,
            chatId = chatId,
            fenceMessageId = fenceMessageId,
            genesis = genesis,
        )
        val speculative = db.inTransaction { tx ->
            if (recordEvents) {
                recordConfirmedEventsInternal(tx, events, canonical)
            }
            applySyncProjectionInTx(
                tx = tx,
                canonical = canonical,
                namespace = namespace,
                chatId = chatId,
                fenceMessageId = fenceMessageId,
            )
        }
        return canonical to speculative
    }

    private fun applySyncProjectionInTx(
        tx: VaultSqlDatabase,
        canonical: FoldState,
        namespace: String,
        chatId: Long,
        fenceMessageId: Long,
    ): FoldState {
        val pending = tx.query(
            "SELECT * FROM sync_outbox WHERE state != 'confirmed' ORDER BY dseq",
            emptyList(),
            ::outboxFromCursor,
        )
        val speculative = projectWithOutbox(
            canonical = canonical,
            outbox = pending,
            namespace = namespace,
            chatId = chatId,
            fenceMessageId = fenceMessageId,
        )
        materializeProjection(tx, canonical, speculative)
        return speculative
    }

    internal fun recordConfirmedEventsInTx(
        tx: VaultSqlDatabase,
        events: List<RawConfirmedEvent>,
        canonical: FoldState,
    ) = recordConfirmedEventsInternal(tx, events, canonical)

    internal fun materializeProjectionInTx(
        tx: VaultSqlDatabase,
        canonical: FoldState,
        speculative: FoldState,
    ) = materializeProjection(tx, canonical, speculative)

    internal fun outboxEntryFromCursor(c: SqlCursor): OutboxEntry = outboxFromCursor(c)

    private fun recordConfirmedEventsInternal(
        tx: VaultSqlDatabase,
        events: List<RawConfirmedEvent>,
        canonical: FoldState,
    ) {
        for (ev in events) {
            val disp = canonical.dispositions[ev.messageId] ?: continue
            val parsed = try {
                CanonicalJson.decode(ev.body)
            } catch (_: VaultError) {
                continue
            }
            val opId = (parsed["op_id"] as? JsonString)?.value ?: continue
            val device = (parsed["device"] as? JsonString)?.value ?: continue
            val dseq = (parsed["dseq"] as? JsonInt)?.value?.takeIf { it >= 1L } ?: continue
            val dprev = (parsed["dprev"] as? JsonString)?.value ?: continue
            val base = (parsed["base"] as? JsonInt)?.value?.takeIf { it >= 1L } ?: continue
            val at = (parsed["at"] as? JsonInt)?.value?.takeIf { it != Long.MIN_VALUE } ?: continue
            val bodyText = ev.body.toString(Charsets.UTF_8)
            tx.execute(
                "INSERT OR REPLACE INTO sync_event(" +
                    "message_id, op_id, device, dseq, dprev, base, at, body, caption, status" +
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                listOf(ev.messageId, opId, device, dseq, dprev, base, at, bodyText, ev.caption, disp.status),
            )
        }
    }

    private fun materializeProjection(
        tx: VaultSqlDatabase,
        canonical: FoldState,
        speculative: FoldState,
    ) {
        // Remove apenas nós ready; transfer/volume permanecem preservados sem cascata (ponto A4).
        tx.execute("DELETE FROM node WHERE state = 'ready'")

        // Reconcilia nós uploading remanescentes para evitar conflito de FK ou índice sibling.
        val activeKeysByParent = HashMap<String?, MutableSet<String>>()
        for (node in speculative.nodes.values) {
            if (node.trashedAt == null) {
                activeKeysByParent.getOrPut(node.parentId) { HashSet() }.add(nameKey(node.name))
            }
        }

        data class UploadingRow(val id: String, val parentId: String?, val name: String, val trashedAt: Long?)

        val uploadingRows = tx.query(
            "SELECT id, parent_id, name, trashed_at FROM node WHERE state = 'uploading' ORDER BY id",
        ) { c ->
            UploadingRow(
                id = c.getString("id")!!,
                parentId = c.getString("parent_id"),
                name = c.getString("name")!!,
                trashedAt = c.getLongOrNull("trashed_at"),
            )
        }

        for (row in uploadingRows) {
            if (row.id in speculative.nodes || row.id in speculative.tombstones) {
                tx.execute("DELETE FROM node WHERE id = ?", listOf(row.id))
                continue
            }
            var newParent = row.parentId
            if (newParent != null && newParent !in speculative.nodes) {
                newParent = speculative.rescue(newParent)
            }
            var newName = row.name
            if (row.trashedAt == null) {
                val used = activeKeysByParent.getOrPut(newParent) { HashSet() }
                if (nameKey(newName) in used) {
                    var k = 2
                    while (true) {
                        val candidate = collisionCandidateName(row.name, k)
                        if (nameKey(candidate) !in used) {
                            newName = candidate
                            break
                        }
                        k++
                    }
                }
                used.add(nameKey(newName))
            }
            if (newParent != row.parentId || newName != row.name) {
                tx.execute(
                    "UPDATE node SET parent_id = ?, name = ?, name_key = ? WHERE id = ?",
                    listOf(newParent, newName, nameKey(newName), row.id),
                )
            }
        }

        // Insere nós ready em ordem topológica; triggers node_insert atualizam node_fts.
        for (node in topologicalNodeOrder(speculative.nodes)) {
            val manifestJson = node.manifest?.let(CanonicalJson::encode)
            tx.execute(
                "INSERT INTO node(" +
                    "id, parent_id, kind, name, name_key, size, sha256, mime, state, manifest, " +
                    "favorite, trashed_at, created_at, modified_at, opened_at, " +
                    "source_created_at, source_modified_at, telegram_message_at, integrity, " +
                    "rev, content_rev" +
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                listOf(
                    node.id,
                    node.parentId,
                    node.kind,
                    node.name,
                    nameKey(node.name),
                    node.size,
                    node.sha256,
                    node.mime,
                    manifestJson,
                    if (node.favorite) 1L else 0L,
                    node.trashedAt,
                    node.createdAt,
                    node.modifiedAt,
                    node.openedAt,
                    node.sourceCreatedAt,
                    node.sourceModifiedAt,
                    node.telegramMessageAt,
                    node.integrity,
                    node.rev,
                    node.contentRev,
                ),
            )
        }

        tx.execute("DELETE FROM sync_tombstone")
        for (nodeId in speculative.tombstones.keys.sorted()) {
            val tomb = speculative.tombstones.getValue(nodeId)
            val volumesJson = CanonicalJson.encode(JsonObject(mapOf("v" to JsonArray(tomb.volumes))))
                .removePrefix("{\"v\":")
                .removeSuffix("}")
            tx.execute(
                "INSERT INTO sync_tombstone(node_id, message_id, parent_id, volumes) VALUES(?, ?, ?, ?)",
                listOf(nodeId, tomb.msg, tomb.parent, volumesJson),
            )
        }

        tx.execute("DELETE FROM sync_conflict")
        for (conflict in speculative.conflicts) {
            tx.execute(
                "INSERT INTO sync_conflict(message_id, op_index, code, node_id, detail) VALUES(?, ?, ?, ?, ?)",
                listOf(conflict.msg, conflict.index, conflict.code, conflict.node, conflict.detail),
            )
        }

        tx.execute("DELETE FROM sync_device")
        for (devId in canonical.devices.keys.sorted()) {
            val dev = canonical.devices.getValue(devId)
            tx.execute(
                "INSERT INTO sync_device(device, label, hello_msg, dseq, last_op, ack_base, status) " +
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                listOf(
                    devId,
                    canonical.deviceLabels[devId] ?: "",
                    dev.helloMsg,
                    dev.dseq,
                    dev.lastOp,
                    dev.ackBase,
                    dev.status,
                ),
            )
        }

        tx.execute("DELETE FROM sync_quarantine")
        for (rec in canonical.quarantine) {
            tx.execute(
                "INSERT OR REPLACE INTO sync_quarantine(" +
                    "message_id, device, dseq, op_id, reason, detail, body, caption, recorded_at_ns" +
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                listOf(
                    rec.messageId,
                    rec.device,
                    rec.dseq,
                    rec.opId,
                    rec.reason,
                    rec.detail,
                    rec.body,
                    rec.caption,
                    rec.recordedAtNs,
                ),
            )
        }

        tx.execute(
            "UPDATE sync_state SET " +
                "mode = ?, writer_device = ?, last_folded_message_id = ?, " +
                "watermark_message_id = MAX(watermark_message_id, ?), " +
                "read_only_reason = ? " +
                "WHERE id = 1",
            listOf(
                canonical.mode,
                canonical.writer,
                canonical.lastFoldedMessageId,
                canonical.lastFoldedMessageId,
                canonical.readOnlyReason,
            ),
        )
    }

    companion object {
        private val CORE_TABLES = listOf("node", "transfer", "volume", "journal", "purge_job", "meta")

        fun checkStorageIdentity(
            db: VaultSqlDatabase,
            identity: StorageIdentity,
            allowUnbound: Boolean = false,
        ) {
            val tables = db.query(
                "SELECT name FROM sqlite_master WHERE type = 'table'",
            ) { it.getString(0)!! }.toSet()

            val storedRaw = if ("meta" in tables) {
                db.queryOne("SELECT value FROM meta WHERE key = 'identity'") { it.getString(0) }
            } else {
                null
            }

            if (storedRaw != null) {
                val expectedJson = CanonicalJson.encode(identity.toCanonicalJson())
                val storedCanonical = try {
                    CanonicalJson.encode(CanonicalJson.decode(storedRaw))
                } catch (_: VaultError) {
                    null
                }
                if (storedCanonical == expectedJson) {
                    return
                }
                throw VaultError(
                    "config",
                    "O catálogo pertence a outro armazenamento ou tem identidade inválida.",
                )
            }

            if (allowUnbound) {
                if (identity.environment == "simulation") return
                val hasData = CORE_TABLES.any { table ->
                    table in tables && db.queryOne("SELECT 1 FROM $table LIMIT 1") { it.getInt(0) } != null
                }
                if (!hasData) return
            }

            throw VaultError("config", "O catálogo não tem identidade de armazenamento comprovada.")
        }

        private fun ensureDeviceId(db: VaultSqlDatabase): String {
            val existing = db.queryOne("SELECT value FROM meta WHERE key = 'device_id'") { it.getString(0) }
            if (existing != null) {
                if (isId(existing)) return existing
                throw VaultError("integrity", "Identificador device_id local inválido.")
            }
            val bytes = ByteArray(16)
            SECURE_RANDOM.nextBytes(bytes)
            val generated = bytesToHex(bytes)
            db.execute("INSERT INTO meta(key, value) VALUES('device_id', ?)", listOf(generated))
            return generated
        }

        private fun requireNode(db: VaultSqlDatabase, nodeId: String, visible: Boolean): CatalogNode {
            val sql = if (visible) {
                "SELECT * FROM node WHERE id = ? AND id IN (SELECT id FROM visible) AND state = 'ready'"
            } else {
                "SELECT * FROM node WHERE id = ?"
            }
            return db.queryOne(sql, listOf(nodeId), ::nodeFromCursor)
                ?: throw VaultError("not_found", "Objeto não encontrado.")
        }

        private fun requireParent(db: VaultSqlDatabase, parentId: String?) {
            if (parentId != null && requireNode(db, parentId, visible = true).kind != "folder") {
                throw VaultError("invalid_parent", "O destino precisa ser uma pasta ativa.")
            }
        }

        private fun nodeFromCursor(c: SqlCursor): CatalogNode {
            val sha = c.getString("sha256")
            val rawIntegrity = c.getString("integrity")
            return CatalogNode(
                id = c.getString("id")!!,
                parentId = c.getString("parent_id"),
                kind = c.getString("kind")!!,
                name = c.getString("name")!!,
                size = c.getLongOrNull("size"),
                sha256 = sha,
                mime = c.getString("mime"),
                state = c.getString("state")!!,
                favorite = c.getInt("favorite") != 0,
                trashedAt = c.getLongOrNull("trashed_at"),
                createdAt = c.getLong("created_at"),
                modifiedAt = c.getLong("modified_at"),
                openedAt = c.getLongOrNull("opened_at"),
                sourceCreatedAt = c.getLongOrNull("source_created_at"),
                sourceModifiedAt = c.getLongOrNull("source_modified_at"),
                telegramMessageAt = c.getLongOrNull("telegram_message_at"),
                integrity = if (rawIntegrity == null && sha != null) "known" else rawIntegrity,
                rev = c.getString("rev") ?: "",
                contentRev = c.getString("content_rev") ?: "",
            )
        }

        private fun outboxFromCursor(c: SqlCursor): OutboxEntry = OutboxEntry(
            dseq = c.getLong("dseq"),
            opId = c.getString("op_id")!!,
            body = c.getString("body")!!,
            caption = c.getString("caption")!!,
            state = c.getString("state")!!,
            messageId = c.getLongOrNull("message_id"),
            createdAtNs = c.getLong("created_at_ns"),
        )

        private fun checkpointFromCursor(c: SqlCursor): SyncCheckpointRow = SyncCheckpointRow(
            upto = c.getLong("upto"),
            opId = c.getString("op_id")!!,
            device = c.getString("device")!!,
            fence = c.getLong("fence"),
            stateHash = c.getString("state_hash")!!,
            stateJson = c.getString("state_json")!!,
            remoteMessageId = c.getLongOrNull("remote_message_id"),
        )

        private fun parseVolumesJsonArray(raw: String): List<JsonValue> {
            val wrapped = CanonicalJson.decode("{\"v\":$raw}")
            return wrapped.requireArray("v").elements.toList()
        }

        private fun topologicalNodeOrder(nodes: Map<String, NodeState>): List<NodeState> {
            val ordered = ArrayList<NodeState>(nodes.size)
            val visited = HashSet<String>(nodes.size)
            fun visit(nodeId: String) {
                if (!visited.add(nodeId)) return
                val node = nodes.getValue(nodeId)
                val parentId = node.parentId
                if (parentId != null && parentId in nodes) {
                    visit(parentId)
                }
                ordered.add(node)
            }
            for (nodeId in nodes.keys.sorted()) {
                visit(nodeId)
            }
            return ordered
        }

        private fun currentTimeNs(): Long = System.currentTimeMillis() * 1_000_000L

        private fun isSiblingConflict(exc: SqlConstraintException): Boolean {
            val msg = exc.message ?: return false
            return msg.contains("sibling", ignoreCase = true) ||
                (msg.contains("UNIQUE", ignoreCase = true) && msg.contains("parent_id", ignoreCase = true))
        }

        private fun randomHexId32(): String {
            val bytes = ByteArray(16)
            SECURE_RANDOM.nextBytes(bytes)
            return bytesToHex(bytes)
        }
    }
}
