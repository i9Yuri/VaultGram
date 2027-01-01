package com.vaultgram.core

import com.vaultgram.core.db.SqlConstraintException
import com.vaultgram.core.db.SqlCursor
import com.vaultgram.core.db.VaultSqlDatabase
import com.vaultgram.core.transport.MessageRef
import com.vaultgram.core.transport.TransferControl
import java.io.InputStream
import java.io.OutputStream
import java.nio.channels.FileChannel
import java.nio.file.Files
import java.nio.file.LinkOption
import java.nio.file.Path
import java.nio.file.StandardCopyOption
import java.nio.file.StandardOpenOption
import java.nio.file.attribute.FileTime
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.ArrayDeque
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock
import kotlin.math.min
import kotlin.math.pow

const val MAX_DEFERRALS: Int = 3
const val PREEMPT_FACTOR: Int = 2
const val FAST_LANE_LIMIT: Long = 64L * 1024L * 1024L
const val PRIORITY_BACKGROUND: Int = 8
const val PRIORITY_NORMAL: Int = 16
const val PRIORITY_FAST: Int = 24
const val PRIORITY_MANUAL: Int = 28

private val ACTIVE_STATES = setOf("queued", "running", "paused", "retry")
private val STOPPING_STATES = mapOf("paused" to "pausing", "cancelled" to "cancelling")
private val VALID_QUEUE_MODES = setOf("smart", "fifo")
private val TRANSFER_UUID_GEN = SecureRandom()

private const val TRANSFER_ROWS_SQL =
    "SELECT t.*, n.id AS node_present, n.size, n.manifest, n.parent_id, n.name, n.mime, n.created_at, " +
        "n.source_created_at, n.source_modified_at, n.sha256 AS node_sha256, " +
        "n.integrity AS node_integrity, n.content_rev AS node_content_rev " +
        "FROM transfer t LEFT JOIN node n ON n.id = t.node_id"

data class TransferConfig(
    val volumeSize: Long = MAX_VOLUME,
    val concurrency: Int = 1,
    val attempts: Int = 5,
    val queueMode: String = "smart",
) {
    init {
        if (volumeSize !in 1L..MAX_VOLUME) {
            throw VaultError("config", "volumeSize inválido.")
        }
        if (concurrency !in 1..4) {
            throw VaultError("config", "concurrency inválida.")
        }
        if (attempts !in 1..20) {
            throw VaultError("config", "attempts inválido.")
        }
        if (queueMode !in VALID_QUEUE_MODES) {
            throw VaultError("config", "Modo de escalonamento inválido.")
        }
    }
}

data class TransferStatus(
    val id: Long,
    val nodeId: String,
    val direction: String,
    val state: String,
    val bytesDone: Long,
    val total: Long,
    val currentSpeed: Double,
    val averageSpeed: Double,
    val eta: Double?,
    val error: String?,
    val nextRetryAt: Double,
    val name: String = "",
    val volumesDone: Long = 0L,
    val totalVolumes: Int = 0,
    val stage: String = "",
    val stageDetail: String = "",
    val stageDeterminate: Boolean = true,
    val pauseReason: String? = null,
    val priority: Int = 0,
    val autoResumed: Boolean = false,
    val downloadPath: String? = null,
)

data class QueueProgress(
    val transfers: List<TransferStatus>,
    val bytesDone: Long,
    val total: Long,
    val currentSpeed: Double,
    val averageSpeed: Double,
    val eta: Double?,
    val blockedUntil: Double,
    val pendingChanges: Int = 0,
)

private data class TransferRow(
    val id: Long,
    val nodeId: String,
    val direction: String,
    val state: String,
    val path: String,
    val sourceSignature: String?,
    val volumeSize: Long,
    val checkpoint: Long,
    val bytesDone: Long,
    val attempts: Int,
    val retryAt: Double,
    val activeSeconds: Double,
    val error: String?,
    val command: String?,
    val destRoot: String?,
    val pauseReason: String?,
    val priority: Int,
    val deferCount: Int,
    val uploadFingerprint: String?,
    val uploadManifest: String?,
    val destIdentity: String?,
    val downloadStage: String?,
    val telegramImport: String?,
    val verifiedSha256: Int?,
    val nodePresent: String?,
    val size: Long?,
    val manifest: String?,
    val parentId: String?,
    val name: String?,
    val mime: String?,
    val createdAt: Long?,
    val sourceCreatedAt: Long?,
    val sourceModifiedAt: Long?,
    val nodeSha256: String?,
    val nodeIntegrity: String?,
    val nodeContentRev: String?,
)

private data class LiveSample(
    val done: Long,
    val timestampSec: Double,
    val sampledBytes: Long,
    val rate: Double,
    val startedSec: Double,
)

private data class StageInfo(
    val stage: String,
    val detail: String,
    val determinate: Boolean,
)

private data class VolumeRow(
    val idx: Int,
    val size: Long,
    val sha256: String,
    val ref: String?,
)

private data class RankKey(
    val notPrioritized: Int,
    val negPriority: Int,
    val notPromoted: Int,
    val secondary: Long,
    val id: Long,
) : Comparable<RankKey> {
    override fun compareTo(other: RankKey): Int {
        var cmp = notPrioritized.compareTo(other.notPrioritized)
        if (cmp != 0) return cmp
        cmp = negPriority.compareTo(other.negPriority)
        if (cmp != 0) return cmp
        cmp = notPromoted.compareTo(other.notPromoted)
        if (cmp != 0) return cmp
        cmp = secondary.compareTo(other.secondary)
        if (cmp != 0) return cmp
        return id.compareTo(other.id)
    }
}

/**
 * Fila persistente inteligente em streaming (buffer fixo de 1 MiB, SHA-256 por volume e integral).
 * Suporta modos `"smart"` e `"fifo"`, faixa expressa, preempção cooperativa entre volumes,
 * anti-inanição (`MAX_DEFERRALS = 3`), reconciliação `send:`/`flight:`/`find(VG1)`,
 * `reconcileRemoteRemoved()` e publicação atômica de `put_file` quando Sync v2 está ativo.
 */
class TransferService(
    val catalog: CatalogStore,
    val remote: RemoteSyncService,
    val importService: TelegramImportService,
    val config: TransferConfig = TransferConfig(),
    private val workDir: Path? = null,
    private val idGenerator: () -> String = ::randomTransferHexId,
) {
    private val runLock = ReentrantLock()
    private val progressLock = ReentrantLock()
    private val queueLock = ReentrantLock()
    private val queueCond = queueLock.newCondition()

    private val live = HashMap<Long, LiveSample>()
    private val stages = HashMap<Long, StageInfo>()
    private val autoResumed = HashSet<Long>()
    private val fastRunning = HashSet<Long>()
    private val eventBuffer = ArrayDeque<TransferStatus>()

    @Volatile
    private var currentQueueMode: String = config.queueMode

    init {
        recoverWorkers()
        val interruptedDownloads = catalog.transaction { tx ->
            tx.execute(
                "UPDATE node SET trashed_at = ? WHERE state = 'uploading' AND trashed_at IS NULL " +
                    "AND id IN (SELECT node_id FROM transfer WHERE direction = 'up' AND state = 'cancelled')",
                listOf(nowNs()),
            )
            tx.query("SELECT id FROM transfer WHERE direction = 'down' AND state IN ('cancelled', 'done')") {
                it.getLong(0)
            }.map { selectInTx(tx, it) }
        }
        for (row in interruptedDownloads) {
            runCatching { removeDownloadStage(row) }
        }
    }

    private fun nowNs(): Long = remote.clockNsProvider()
    private fun nowSec(): Double = nowNs().toDouble() / 1_000_000_000.0
    private fun monoSec(): Double = System.nanoTime().toDouble() / 1_000_000_000.0

    private fun fastLimit(volumeSize: Long): Long = minOf(volumeSize, FAST_LANE_LIMIT)

    private fun wakeQueue() {
        queueLock.withLock {
            queueCond.signalAll()
        }
    }

    private fun recoverWorkers() {
        catalog.transaction { tx ->
            val rows = tx.query(
                "SELECT t.*, n.id AS node_present, n.size FROM transfer t " +
                    "LEFT JOIN node n ON n.id = t.node_id " +
                    "WHERE t.state = 'running' OR (t.state = 'failed' AND t.error = 'interrupt_unconfirmed')",
            ) { c ->
                data class RecRow(
                    val id: Long,
                    val nodeId: String,
                    val direction: String,
                    val command: String?,
                    val nodePresent: String?,
                )
                RecRow(
                    id = c.getLong("id"),
                    nodeId = c.getString("node_id")!!,
                    direction = c.getString("direction")!!,
                    command = c.getString("command"),
                    nodePresent = c.getString("node_present"),
                )
            }
            for (row in rows) {
                if (row.nodePresent == null) {
                    tx.execute(
                        "UPDATE transfer SET state = 'paused', pause_reason = 'remote_removed', " +
                            "command = NULL, error = 'remote_removed', retry_at = 0 WHERE id = ?",
                        listOf(row.id),
                    )
                    continue
                }
                val pending = row.direction == "up" && hasPublicationInTx(tx, row.nodeId)
                val nextState = if (pending) "retry" else (row.command ?: "queued")
                val pauseReason = if (nextState == "paused") "user" else null
                val nextCmd = if (pending) row.command else null
                tx.execute(
                    "UPDATE transfer SET state = ?, pause_reason = ?, command = ?, error = NULL, retry_at = 0 " +
                        "WHERE id = ?",
                    listOf(nextState, pauseReason, nextCmd, row.id),
                )
                if (!pending && row.direction == "up" && row.command == "cancelled") {
                    tx.execute(
                        "UPDATE node SET trashed_at = ? WHERE id = ? AND state = 'uploading'",
                        listOf(nowNs(), row.nodeId),
                    )
                }
            }
        }
    }

    private fun hasPublicationInTx(tx: VaultSqlDatabase, nodeId: String): Boolean =
        tx.queryOne(
            "SELECT 1 FROM meta WHERE value = ? AND key GLOB 'flight:*' LIMIT 1",
            listOf(nodeId),
        ) { it.getInt(0) } != null

    fun setQueueMode(mode: String) {
        if (mode !in VALID_QUEUE_MODES) {
            throw VaultError("config", "Modo de escalonamento inválido.")
        }
        currentQueueMode = mode
        wakeQueue()
    }

    fun queueMode(): String = currentQueueMode

    fun enqueueUpload(path: Path, parentId: String? = null, name: String? = null): Long {
        val absolutePath = path.toAbsolutePath().normalize()
        if (Files.isSymbolicLink(absolutePath)) {
            throw VaultError("invalid_source", "Links simbólicos não são aceitos no upload.")
        }
        if (!Files.isRegularFile(absolutePath, LinkOption.NOFOLLOW_LINKS)) {
            throw VaultError("invalid_source", "A origem precisa ser um arquivo regular.")
        }
        val size = Files.size(absolutePath)
        if (size <= 0L) {
            throw VaultError("invalid_source", "Arquivo vazio não é suportado no upload.")
        }
        val mtimeNs = fileTimeToNs(Files.getLastModifiedTime(absolutePath, LinkOption.NOFOLLOW_LINKS))
        val signature = encodeSourceSignature(size, mtimeNs)
        val mime = runCatching { Files.probeContentType(absolutePath) }.getOrNull()
        val displayName = name ?: absolutePath.fileName.toString()

        val tid = catalog.transaction { tx ->
            catalog.requirePurgeTombstoneInTx(tx)
            val nodeId = catalog.createNodeInTx(
                tx = tx,
                name = displayName,
                parentId = parentId,
                id = idGenerator(),
                size = size,
                mime = mime,
                sourceCreatedAt = null,
                sourceModifiedAt = mtimeNs,
                nowNs = nowNs(),
            )
            tx.execute(
                "INSERT INTO transfer(node_id, direction, state, path, source_signature, volume_size) " +
                    "VALUES(?, 'up', 'queued', ?, ?, ?)",
                listOf(nodeId, absolutePath.toString(), signature, config.volumeSize),
            )
            tx.queryOne("SELECT last_insert_rowid()") { it.getLong(0) }
                ?: throw VaultError("integrity", "Falha ao registrar upload na fila.")
        }
        wakeQueue()
        return tid
    }

    fun enqueueDownload(nodeId: String, dest: Path): Long {
        val absoluteDest = dest.toAbsolutePath().normalize()
        val parent = absoluteDest.parent
            ?: throw VaultError("invalid_destination", "Destino de download inválido.")
        if (!Files.isDirectory(parent)) {
            throw VaultError("invalid_destination", "Escolha uma pasta de destino existente.")
        }
        if (Files.exists(absoluteDest, LinkOption.NOFOLLOW_LINKS)) {
            throw VaultError("destination_exists", "Destino já existe.")
        }
        val tid = try {
            catalog.transaction { tx ->
                catalog.requirePurgeTombstoneInTx(tx)
                val node = catalog.requireNodeInTx(tx, nodeId, visible = true)
                val kind = tx.queryOne("SELECT kind, manifest FROM node WHERE id = ?", listOf(nodeId)) { c ->
                    c.getString(0) to c.getString(1)
                } ?: throw VaultError("not_found", "Objeto não encontrado.")
                if (kind.first != "file" || kind.second == null) {
                    throw VaultError("invalid_source", "Selecione um arquivo para baixar.")
                }
                val manifest = CanonicalJson.decode(kind.second!!)
                val volumeSize = manifest.requireLong("volume_size")
                tx.execute(
                    "INSERT INTO transfer(node_id, direction, state, path, volume_size) " +
                        "VALUES(?, 'down', 'queued', ?, ?)",
                    listOf(node.id, absoluteDest.toString(), volumeSize),
                )
                tx.queryOne("SELECT last_insert_rowid()") { it.getLong(0) }
                    ?: throw VaultError("integrity", "Falha ao registrar download na fila.")
            }
        } catch (exc: SqlConstraintException) {
            throw VaultError("destination_busy", "Destino já está na fila.")
        }
        wakeQueue()
        return tid
    }

    fun enqueueTelegramImport(
        chatId: Long,
        documents: List<com.vaultgram.core.transport.TelegramDocument>,
        parentId: String? = null,
    ): List<Long> {
        val jobs = importService.enqueue(chatId, documents, parentId)
        for (tid in jobs) {
            emit(tid)
        }
        if (jobs.isNotEmpty()) {
            wakeQueue()
        }
        return jobs
    }

    fun status(tid: Long): TransferStatus = catalog.transaction { tx ->
        buildStatus(selectInTx(tx, tid))
    }

    fun progress(): QueueProgress {
        val (statuses, blocked, pendingChanges) = catalog.transaction { tx ->
            val list = tx.query("$TRANSFER_ROWS_SQL ORDER BY t.id", emptyList(), ::rowFromCursor)
                .map(::buildStatus)
            val blockedUntil = remote.blockedUntilSeconds(tx)
            val v1Pending = tx.queryOne("SELECT COUNT(*) FROM journal WHERE remote_message_id IS NULL") {
                it.getInt(0)
            } ?: 0
            val v2Pending = tx.queryOne("SELECT COUNT(*) FROM sync_outbox WHERE state != 'confirmed'") {
                it.getInt(0)
            } ?: 0
            Triple(list, blockedUntil, v1Pending + v2Pending)
        }
        val relevant = statuses.filter { it.state in ACTIVE_STATES || it.state in STOPPING_STATES.values }
        val done = relevant.sumOf { it.bytesDone }
        val total = relevant.sumOf { it.total }
        val speed = relevant.sumOf { it.currentSpeed }
        val avgSpeed = relevant.sumOf { it.averageSpeed }
        val eta = if (speed > 0.0) maxOf(0L, total - done).toDouble() / speed else null
        return QueueProgress(
            transfers = statuses,
            bytesDone = done,
            total = total,
            currentSpeed = speed,
            averageSpeed = avgSpeed,
            eta = eta,
            blockedUntil = blocked,
            pendingChanges = pendingChanges,
        )
    }

    fun events(): List<TransferStatus> = progressLock.withLock {
        val snapshot = eventBuffer.toList()
        eventBuffer.clear()
        snapshot
    }

    private fun emit(tid: Long) {
        val st = runCatching { status(tid) }.getOrNull() ?: return
        progressLock.withLock {
            if (eventBuffer.size >= 1024) {
                eventBuffer.removeFirst()
            }
            eventBuffer.addLast(st)
        }
    }

    private fun setStage(tid: Long, stage: String, detail: String, determinate: Boolean = false) {
        val changed = progressLock.withLock {
            val prev = stages[tid]
            val next = StageInfo(stage, detail, determinate)
            if (prev == next) {
                false
            } else {
                stages[tid] = next
                true
            }
        }
        if (changed) emit(tid)
    }

    private fun sample(tid: Long, value: Long) {
        val now = monoSec()
        val shouldEmit = progressLock.withLock {
            val current = live[tid] ?: return@withLock false
            val delta = now - current.timestampSec
            if (delta >= 0.25) {
                val rate = maxOf(0L, value - current.sampledBytes).toDouble() / delta
                live[tid] = LiveSample(value, now, value, rate, current.startedSec)
                true
            } else {
                live[tid] = current.copy(done = value)
                false
            }
        }
        if (shouldEmit) emit(tid)
    }

    fun prioritize(tid: Long) {
        catalog.transaction { tx ->
            catalog.requirePurgeTombstoneInTx(tx)
            val row = selectInTx(tx, tid)
            if (row.error == "interrupt_unconfirmed" || row.command == "cancelled") {
                throw VaultError("invalid_state", "Transferência não pode ser priorizada agora.")
            }
            val eligible = row.state in setOf("queued", "retry") ||
                (row.state == "paused" && row.pauseReason == "auto")
            if (!eligible) {
                throw VaultError("invalid_state", "Selecione uma transferência aguardando na fila.")
            }
            val nextPriority = (tx.queryOne("SELECT COALESCE(MAX(priority), 0) + 1 FROM transfer") {
                it.getInt(0)
            } ?: 1)
            tx.execute(
                "UPDATE transfer SET priority = ?, " +
                    "state = CASE WHEN state = 'paused' THEN 'queued' ELSE state END, " +
                    "pause_reason = NULL, retry_at = 0 WHERE id = ?",
                listOf(nextPriority, tid),
            )
        }
        emit(tid)
        wakeQueue()
    }

    /**
     * Pausa transferências ativas cujo nó foi removido remotamente (tombstone/purge),
     * sem apagar registros de `transfer` ou `volume` (preservando integridade A4).
     */
    fun reconcileRemoteRemoved(): List<Long> {
        val affected = catalog.transaction { tx ->
            val ids = tx.query(
                "SELECT t.id FROM transfer t " +
                    "WHERE t.state IN ('queued', 'running', 'paused', 'retry') " +
                    "AND NOT EXISTS (SELECT 1 FROM node n WHERE n.id = t.node_id) " +
                    "AND NOT (t.state = 'paused' AND t.pause_reason = 'remote_removed' AND t.error = 'remote_removed')",
            ) { it.getLong(0) }
            for (tid in ids) {
                tx.execute(
                    "UPDATE transfer SET state = 'paused', pause_reason = 'remote_removed', " +
                        "error = 'remote_removed', retry_at = 0, command = NULL WHERE id = ?",
                    listOf(tid),
                )
            }
            ids
        }
        for (tid in affected) {
            emit(tid)
        }
        if (affected.isNotEmpty()) {
            wakeQueue()
        }
        return affected
    }

    fun command(tid: Long, action: String) {
        var cleanupRow: TransferRow? = null
        catalog.transaction { tx ->
            catalog.requirePurgeTombstoneInTx(tx)
            val row = selectInTx(tx, tid)
            val state = row.state
            if (row.error == "interrupt_unconfirmed") {
                throw VaultError("invalid_state", "Reabra a sessão para concluir a interrupção.")
            }
            if (action == "queued" && row.nodePresent == null) {
                throw VaultError("remote_removed", "Objeto removido remotamente não pode ser retomado.")
            }
            when {
                action == "queued" && state in setOf("paused", "retry", "failed") -> {
                    if (row.command == "cancelled") {
                        throw VaultError("invalid_state", "O cancelamento ainda está em reconciliação.")
                    }
                    tx.execute(
                        "UPDATE transfer SET state = 'queued', pause_reason = NULL, command = NULL, " +
                            "retry_at = 0, attempts = 0, error = NULL WHERE id = ?",
                        listOf(tid),
                    )
                }
                (action == "paused" || action == "cancelled") && state == "running" -> {
                    tx.execute(
                        "UPDATE transfer SET command = ? WHERE id = ? AND command IS NOT 'cancelled'",
                        listOf(action, tid),
                    )
                }
                action == "paused" && state == "paused" && row.pauseReason == "auto" -> {
                    tx.execute(
                        "UPDATE transfer SET pause_reason = 'user', command = NULL, retry_at = 0 WHERE id = ?",
                        listOf(tid),
                    )
                }
                (action == "cancelled" && (state in ACTIVE_STATES || state == "failed")) ||
                    (action == "paused" && state in setOf("queued", "retry")) -> {
                    val pending = row.direction == "up" && hasPublicationInTx(tx, row.nodeId)
                    val cmd = if (row.command == "cancelled") "cancelled" else action
                    val nextState = if (pending) "retry" else cmd
                    val pauseReason = if (nextState == "paused") "user" else null
                    val nextCmd = if (pending) cmd else null
                    tx.execute(
                        "UPDATE transfer SET state = ?, pause_reason = ?, command = ?, retry_at = 0 WHERE id = ?",
                        listOf(nextState, pauseReason, nextCmd, tid),
                    )
                    if (cmd == "cancelled" && !pending) {
                        if (row.direction == "up") {
                            if (row.nodePresent != null) {
                                trashCancelledUploadInTx(tx, row.nodeId)
                            }
                        } else {
                            cleanupRow = row
                        }
                    }
                }
                else -> throw VaultError("invalid_state", "Comando fora do estado permitido.")
            }
        }
        cleanupRow?.let { cleanCancelled(it) }
        emit(tid)
        wakeQueue()
    }

    private fun cleanCancelled(row: TransferRow) {
        if (row.direction == "down") {
            val fresh = catalog.transaction { tx -> runCatching { selectInTx(tx, row.id) }.getOrNull() } ?: row
            runCatching { removeDownloadStage(fresh) }
        } else {
            catalog.transaction { tx -> trashCancelledUploadInTx(tx, row.nodeId) }
        }
    }

    private fun trashCancelledUploadInTx(tx: VaultSqlDatabase, nodeId: String) {
        tx.execute(
            "UPDATE node SET trashed_at = ? WHERE id = ? AND state = 'uploading'",
            listOf(nowNs(), nodeId),
        )
    }

    private fun checkStop(tid: Long) {
        val cmd = catalog.transaction { tx ->
            tx.queryOne("SELECT command FROM transfer WHERE id = ?", listOf(tid)) { it.getString(0) }
        }
        if (cmd != null) {
            throw VaultError(cmd, "Transferência interrompida pelo usuário.")
        }
    }

    private fun eligibleRowsInTx(tx: VaultSqlDatabase, now: Double): List<TransferRow> =
        tx.query(
            "$TRANSFER_ROWS_SQL " +
                "WHERE n.id IS NOT NULL AND (" +
                "(t.state IN ('queued', 'retry') AND t.retry_at <= ?) " +
                "OR (t.state = 'paused' AND t.pause_reason = 'auto')" +
                ") ORDER BY t.id",
            listOf(now),
            ::rowFromCursor,
        )

    private fun rankKey(row: TransferRow, mode: String): RankKey {
        val notPri = if (row.priority > 0) 0 else 1
        if (mode == "fifo") {
            return RankKey(notPri, -row.priority, 0, row.id, row.id)
        }
        val size = row.size ?: 0L
        val remaining = maxOf(0L, size - row.bytesDone)
        val promoted = row.deferCount >= MAX_DEFERRALS
        return RankKey(
            notPrioritized = notPri,
            negPriority = -row.priority,
            notPromoted = if (promoted) 0 else 1,
            secondary = if (promoted) row.id else remaining,
            id = row.id,
        )
    }

    private fun nextJobInTx(tx: VaultSqlDatabase, now: Double): TransferRow? {
        val eligible = eligibleRowsInTx(tx, now)
        if (eligible.isEmpty()) return null
        val mode = currentQueueMode
        val chosen = eligible.minBy { rankKey(it, mode) }
        if (mode == "smart" && chosen.priority == 0) {
            for (row in eligible) {
                if (row.id < chosen.id && row.priority == 0) {
                    tx.execute("UPDATE transfer SET defer_count = defer_count + 1 WHERE id = ?", listOf(row.id))
                }
            }
        }
        return chosen
    }

    private fun nextFastJobInTx(tx: VaultSqlDatabase, now: Double): TransferRow? {
        if (currentQueueMode != "smart") return null
        val running = tx.query(
            "$TRANSFER_ROWS_SQL WHERE t.state = 'running' AND n.id IS NOT NULL",
            emptyList(),
            ::rowFromCursor,
        )
        if (running.isEmpty()) return null
        if (running.any { maxOf(0L, (it.size ?: 0L) - it.bytesDone) <= fastLimit(it.volumeSize) }) {
            return null
        }
        val minRunningRem = running.minOf { maxOf(0L, (it.size ?: 0L) - it.bytesDone) }
        val maxRunningPri = running.maxOf { it.priority }
        val eligible = eligibleRowsInTx(tx, now)
        val fast = eligible.filter { row ->
            val rem = maxOf(0L, (row.size ?: 0L) - row.bytesDone)
            rem <= fastLimit(row.volumeSize) &&
                (row.priority > maxRunningPri || rem * PREEMPT_FACTOR <= minRunningRem)
        }
        if (fast.isEmpty()) return null
        val chosen = fast.minBy { rankKey(it, "smart") }
        if (chosen.priority == 0) {
            for (row in eligible) {
                if (row.id < chosen.id && row.priority == 0) {
                    tx.execute("UPDATE transfer SET defer_count = defer_count + 1 WHERE id = ?", listOf(row.id))
                }
            }
        }
        return chosen
    }

    private fun shouldPreemptInTx(tx: VaultSqlDatabase, running: TransferRow, now: Double): Boolean {
        if (running.command != null) return false
        if (running.direction == "up" && hasPublicationInTx(tx, running.nodeId)) return false
        val eligible = eligibleRowsInTx(tx, now)
        if (eligible.isEmpty()) return false
        val mode = currentQueueMode
        val best = eligible.minBy { rankKey(it, mode) }
        if (best.priority > running.priority) return true
        if (mode != "smart" || best.priority < running.priority) return false
        if (running.deferCount >= MAX_DEFERRALS) return false
        val runningRem = maxOf(0L, (running.size ?: 0L) - running.bytesDone)
        val bestRem = maxOf(0L, (best.size ?: 0L) - best.bytesDone)
        val hasMultiLeft = runningRem > running.volumeSize || running.checkpoint == 0L
        return hasMultiLeft && bestRem * PREEMPT_FACTOR <= runningRem
    }

    private fun yieldIfPreempted(tid: Long) {
        catalog.transaction { tx ->
            val running = selectInTx(tx, tid)
            if (running.nodePresent == null) {
                throw VaultError("remote_removed", "Objeto removido remotamente.")
            }
            if (running.command != null) {
                throw VaultError(running.command, "Transferência interrompida pelo usuário.")
            }
            if (shouldPreemptInTx(tx, running, nowSec())) {
                throw VaultError("preempted", "Transferência pausada automaticamente por prioridade.")
            }
        }
    }

    private fun tdPriority(row: TransferRow): Int {
        if (row.priority > 0) return PRIORITY_MANUAL
        val isFast = progressLock.withLock { row.id in fastRunning }
        val rem = maxOf(0L, (row.size ?: 0L) - row.bytesDone)
        if (isFast || rem <= fastLimit(row.volumeSize)) return PRIORITY_FAST
        return if (currentQueueMode == "smart") PRIORITY_BACKGROUND else PRIORITY_NORMAL
    }

    private fun controlFor(tid: Long, base: Long, size: Long, priority: Int): TransferControl =
        TransferControl(
            onProgress = { done, _ -> sample(tid, base + min(size, maxOf(0L, done))) },
            checkCancelled = { checkStop(tid) },
            priority = priority,
        )

    fun runReady(stopRequested: (() -> Boolean)? = null): List<TransferStatus> {
        if (!runLock.tryLock()) {
            throw VaultError("busy", "Fila em execução.")
        }
        try {
            recoverWorkers()
            reconcileRemoteRemoved()
            val activeRegular = AtomicInteger(config.concurrency)
            val fastBusy = AtomicBoolean(false)
            val abort = AtomicBoolean(false)
            val visited = java.util.concurrent.ConcurrentSkipListSet<Long>()
            val pool = Executors.newFixedThreadPool(config.concurrency + 1)
            try {
                val futures = ArrayList<java.util.concurrent.Future<*>>(config.concurrency + 1)
                repeat(config.concurrency) {
                    futures.add(
                        pool.submit {
                            try {
                                runWorker(stopRequested, activeRegular, fastBusy, abort, visited, fastLane = false)
                            } finally {
                                activeRegular.decrementAndGet()
                                wakeQueue()
                            }
                        },
                    )
                }
                futures.add(
                    pool.submit {
                        runWorker(stopRequested, activeRegular, fastBusy, abort, visited, fastLane = true)
                    },
                )
                for (f in futures) {
                    try {
                        f.get()
                    } catch (exc: java.util.concurrent.ExecutionException) {
                        abort.set(true)
                        wakeQueue()
                        throw exc.cause ?: exc
                    }
                }
            } finally {
                pool.shutdownNow()
            }
            return visited.map { status(it) }
        } finally {
            runLock.unlock()
        }
    }

    private fun runWorker(
        stopRequested: (() -> Boolean)?,
        activeRegular: AtomicInteger,
        fastBusy: AtomicBoolean,
        abort: AtomicBoolean,
        visited: MutableSet<Long>,
        fastLane: Boolean,
    ) {
        while (true) {
            if (abort.get()) return
            if (stopRequested != null && stopRequested()) return
            var blocked = false
            var claimed: TransferRow? = null
            var resumedAuto = false
            catalog.transaction { tx ->
                val now = nowSec()
                if (remote.blockedUntilSeconds(tx) > now) {
                    blocked = true
                } else {
                    val candidate = if (fastLane) nextFastJobInTx(tx, now) else nextJobInTx(tx, now)
                    if (candidate != null) {
                        resumedAuto = candidate.state == "paused" && candidate.pauseReason == "auto"
                        tx.execute(
                            "UPDATE transfer SET state = 'running', pause_reason = NULL, " +
                                "attempts = attempts + 1, error = NULL WHERE id = ?",
                            listOf(candidate.id),
                        )
                        claimed = selectInTx(tx, candidate.id)
                    }
                }
            }
            val job = claimed
            if (job == null) {
                if (fastLane) {
                    if (activeRegular.get() <= 0 || abort.get()) return
                    queueLock.withLock {
                        if (activeRegular.get() > 0 && !abort.get()) {
                            queueCond.await(50, TimeUnit.MILLISECONDS)
                        }
                    }
                    continue
                } else {
                    if (!blocked && fastBusy.get() && !abort.get()) {
                        queueLock.withLock {
                            if (fastBusy.get() && !abort.get()) {
                                queueCond.await(50, TimeUnit.MILLISECONDS)
                            }
                        }
                        continue
                    }
                    return
                }
            }
            if (fastLane) {
                fastBusy.set(true)
                wakeQueue()
            }
            try {
                visited.add(job.id)
                execute(job, resumedAuto = resumedAuto, fastLane = fastLane)
            } finally {
                if (fastLane) {
                    fastBusy.set(false)
                }
                wakeQueue()
            }
        }
    }

    private fun execute(row: TransferRow, resumedAuto: Boolean, fastLane: Boolean) {
        val tid = row.id
        val started = monoSec()
        progressLock.withLock {
            live[tid] = LiveSample(row.bytesDone, started, row.bytesDone, 0.0, started)
            if (fastLane) fastRunning.add(tid)
            if (resumedAuto) {
                autoResumed.add(tid)
                stages[tid] = StageInfo("resuming_auto", "Retomada automaticamente", false)
            } else {
                stages[tid] = StageInfo("preparing", "Preparando transferência", false)
            }
        }
        emit(tid)
        try {
            runJob(row, started)
        } finally {
            progressLock.withLock {
                live.remove(tid)
                stages.remove(tid)
                autoResumed.remove(tid)
                fastRunning.remove(tid)
            }
        }
        emit(tid)
    }

    private fun runJob(row: TransferRow, started: Double) {
        val tid = row.id
        var error: VaultError? = null
        try {
            if (row.nodePresent == null) {
                throw VaultError("remote_removed", "Objeto removido remotamente.")
            }
            if (row.direction == "up") {
                reconcilePublications(row)
                checkStop(tid)
                if (row.telegramImport != null) {
                    executeImport(row)
                } else {
                    executeUpload(row)
                }
            } else {
                executeDownload(row)
            }
        } catch (exc: VaultError) {
            error = exc
        } catch (_: java.io.IOException) {
            error = VaultError("local_io", "Falha de entrada ou saída no arquivo local.")
        } catch (exc: RuntimeException) {
            error = VaultError("worker_error", exc.message ?: "O worker terminou antes de concluir a operação.")
        }

        val elapsed = maxOf(0.0, monoSec() - started)
        var shouldClean = false
        catalog.transaction { tx ->
            val current = selectInTx(tx, tid)
            val command = current.command
            if (error != null) {
                val err = error!!
                var state = "failed"
                var delay = 0.0
                var pauseReason: String? = null
                val unconfirmed = err.code == "interrupt_unconfirmed"
                val pending = row.direction == "up" && hasPublicationInTx(tx, row.nodeId)
                val preempted = err.code == "preempted" && command == null && !pending
                var finalErrorCode: String? = err.code

                when {
                    preempted -> {
                        state = "paused"
                        pauseReason = "auto"
                        finalErrorCode = null
                        tx.execute("UPDATE transfer SET attempts = MAX(0, attempts - 1) WHERE id = ?", listOf(tid))
                    }
                    err.code == "remote_removed" -> {
                        state = "paused"
                        pauseReason = "remote_removed"
                    }
                    pending -> {
                        state = "retry"
                        delay = minOf(300.0, 2.0.pow(minOf(row.attempts, 8)))
                        finalErrorCode = "send_unconfirmed"
                    }
                    command != null && !unconfirmed -> {
                        state = command
                        if (command == "paused") pauseReason = "user"
                        finalErrorCode = null
                    }
                    err.code == "flood_wait" -> {
                        state = "retry"
                        delay = err.retryAfter ?: 60.0
                        tx.execute("UPDATE transfer SET attempts = MAX(0, attempts - 1) WHERE id = ?", listOf(tid))
                    }
                    err.code == "network" && row.attempts < config.attempts -> {
                        state = "retry"
                        delay = minOf(300.0, 2.0.pow(minOf(row.attempts, 9)))
                    }
                }
                val retryAt = if (delay > 0.0) nowSec() + delay else 0.0
                val nextCmd = if (pending || unconfirmed) command else null
                tx.execute(
                    "UPDATE transfer SET state = ?, pause_reason = ?, error = ?, retry_at = ?, command = ? " +
                        "WHERE id = ?",
                    listOf(state, pauseReason, finalErrorCode, retryAt, nextCmd, tid),
                )
                shouldClean = state == "cancelled"
            }
            tx.execute("UPDATE transfer SET active_seconds = active_seconds + ? WHERE id = ?", listOf(elapsed, tid))
        }
        if (shouldClean) {
            cleanCancelled(row)
        }
    }

    private fun reconcilePublications(row: TransferRow) {
        val nodeId = row.nodeId
        val tid = row.id
        val captions = catalog.transaction { tx ->
            tx.query("SELECT key FROM meta WHERE value = ? AND key GLOB 'flight:*'", listOf(nodeId)) {
                it.getString(0)!!.removePrefix("flight:")
            }
        }
        for (caption in captions) {
            setStage(tid, "reconciling", "Aguardando confirmação do Telegram", false)
            val meta = parseCaption(caption) ?: continue
            if (meta.getStringOrNull("t") == "copy" && row.telegramImport != null) {
                val state = CanonicalJson.decode(row.telegramImport)
                val idx = meta.requireLong("i").toInt()
                val volume = state.requireArray("volumes").elements[idx] as JsonObject
                importService.copyVolume(volume, caption, TransferControl(), reconcile = true)
                continue
            }
            val doc = remote.find(caption, TransferControl()) ?: continue
            val volIdx = meta.getLongOrNull("i")?.toInt()
            if (volIdx == null) {
                val ref = if (row.uploadManifest == null) {
                    remote.check(doc, caption, doc.size)
                } else {
                    val raw = row.uploadManifest.toByteArray(Charsets.UTF_8)
                    val expected = manifestCaption(remote.config.namespace, nodeId, sha256Hex(raw))
                    remote.check(doc, expected, raw.size.toLong())
                }
                catalog.transaction { tx ->
                    tx.execute(
                        "UPDATE meta SET value = ? WHERE key = ?",
                        listOf(CanonicalJson.encode(ref.toCanonicalJson()), "send:$caption"),
                    )
                    tx.execute("DELETE FROM meta WHERE key = ?", listOf("flight:$caption"))
                }
            } else {
                val volSize = catalog.transaction { tx ->
                    tx.queryOne("SELECT size FROM volume WHERE node_id = ? AND idx = ?", listOf(nodeId, volIdx)) {
                        it.getLong(0)
                    }
                } ?: continue
                val ref = remote.check(doc, caption, volSize)
                catalog.transaction { tx ->
                    tx.execute(
                        "UPDATE volume SET ref = ? WHERE node_id = ? AND idx = ?",
                        listOf(CanonicalJson.encode(ref.toCanonicalJson()), nodeId, volIdx),
                    )
                    tx.execute(
                        "UPDATE transfer SET checkpoint = max(checkpoint, ?), bytes_done = max(bytes_done, ?) " +
                            "WHERE id = ?",
                        listOf(volIdx.toLong() + 1L, volIdx.toLong() * row.volumeSize + volSize, tid),
                    )
                    tx.execute("DELETE FROM meta WHERE key = ?", listOf("flight:$caption"))
                }
            }
        }
    }

    private fun executeImport(row: TransferRow) {
        val tid = row.id
        val nodeId = row.nodeId
        if (row.uploadManifest != null) {
            publishUpload(row, CanonicalJson.decode(row.uploadManifest))
            return
        }
        var state = CanonicalJson.decode(row.telegramImport!!)
        if (!state.containsKey("volumes")) {
            setStage(tid, "reading_manifest", "Preparando documentos do Telegram", false)
            state = importService.prepare(tid, nodeId, row.createdAt ?: nowNs(), state)
        }
        val freshRow = catalog.transaction { tx -> selectInTx(tx, tid) }
        val importKey = state.requireString("key")
        val volumes = state.requireArray("volumes").elements
        val copiedVolumes = ArrayList<JsonValue>(volumes.size)
        var done = 0L

        for ((index, volVal) in volumes.withIndex()) {
            yieldIfPreempted(tid)
            val volObj = volVal as JsonObject
            val volSize = volObj.requireLong("size")
            val volSha = volObj.getStringOrNull("sha256")
            val caption = copyCaption(remote.config.namespace, nodeId, index, importKey)
            setStage(tid, "copying", "Copiando documento ${index + 1} de ${volumes.size} no Telegram", false)
            val ref = importService.copyVolume(
                volume = volObj,
                targetCaption = caption,
                control = controlFor(tid, done, volSize, tdPriority(freshRow)),
                reconcile = false,
            ) ?: throw VaultError("send_unconfirmed", "Cópia remota pendente de confirmação.")
            copiedVolumes.add(
                ManifestVolume(
                    index = index,
                    size = volSize,
                    sha256 = volSha,
                    chat = ref.chatId,
                    msg = ref.messageId,
                    uid = ref.uniqueId,
                ).toJsonObject(),
            )
            done += volSize
            catalog.transaction { tx ->
                tx.execute(
                    "UPDATE transfer SET checkpoint = ?, bytes_done = ?, defer_count = 0 WHERE id = ?",
                    listOf(index.toLong() + 1L, done, tid),
                )
            }
        }

        val manifestMap = LinkedHashMap<String, JsonValue>(state.requireObject("manifest").fields)
        manifestMap["volumes"] = JsonArray(copiedVolumes)
        val manifest = JsonObject(manifestMap)
        catalog.transaction { tx ->
            tx.execute(
                "UPDATE transfer SET upload_manifest = ? WHERE id = ?",
                listOf(CanonicalJson.encode(manifest), tid),
            )
        }
        publishUpload(freshRow, manifest)
    }

    private fun executeUpload(row: TransferRow) {
        if (row.uploadManifest != null) {
            publishUpload(row, CanonicalJson.decode(row.uploadManifest))
            return
        }
        val tid = row.id
        val nodeId = row.nodeId
        val limit = row.volumeSize
        val totalSize = row.size ?: throw VaultError("integrity", "Tamanho do upload ausente.")
        val count = planVolumeCount(totalSize, limit).toInt()
        val path = Path.of(row.path)

        val isAutoResumed = progressLock.withLock { tid in autoResumed }
        if (!isAutoResumed) {
            setStage(tid, "preparing", "Preparando arquivo", false)
        }

        if (Files.isSymbolicLink(path) || !Files.isRegularFile(path, LinkOption.NOFOLLOW_LINKS)) {
            throw VaultError("source_changed", "Origem alterada após o enfileiramento.")
        }
        val actualSize = Files.size(path)
        val actualMtimeNs = fileTimeToNs(Files.getLastModifiedTime(path, LinkOption.NOFOLLOW_LINKS))
        if (!sameSourceSignature(row.sourceSignature, actualSize, actualMtimeNs) || actualSize != totalSize) {
            throw VaultError("source_changed", "Origem alterada após o enfileiramento.")
        }

        val tempDir = createTempWorkDir("vaultgram-upload-")
        try {
            val (totalDigest, volHashes) = computeOrReuseUploadFingerprint(
                path = path,
                row = row,
                totalSize = totalSize,
                limit = limit,
                count = count,
                mtimeNs = actualMtimeNs,
            )

            val manifestVolumes = ArrayList<ManifestVolume>(count)
            for (index in 0 until count) {
                checkStop(tid)
                val volSize = minOf(limit, totalSize - index.toLong() * limit)
                val volOffset = index.toLong() * limit
                val expectedSha = volHashes[index]

                val previous = catalog.transaction { tx ->
                    tx.queryOne(
                        "SELECT idx, size, sha256, ref FROM volume WHERE node_id = ? AND idx = ?",
                        listOf(nodeId, index),
                    ) { c ->
                        VolumeRow(c.getInt(0), c.getLong(1), c.getString(2)!!, c.getString(3))
                    }
                }
                if (previous != null && (previous.size != volSize || previous.sha256 != expectedSha)) {
                    throw VaultError("source_changed", "Volume de origem diverge da tentativa anterior.")
                }

                val caption = volumeCaption(nodeId, index, count, expectedSha)
                val ref: MessageRef = if (previous?.ref != null) {
                    MessageRef.fromJson(CanonicalJson.decode(previous.ref), expectedChatId = remote.config.chatId)
                } else {
                    yieldIfPreempted(tid)
                    if (previous == null) {
                        catalog.transaction { tx ->
                            tx.execute(
                                "INSERT INTO volume(node_id, idx, size, sha256, ref) VALUES(?, ?, ?, ?, NULL)",
                                listOf(nodeId, index, volSize, expectedSha),
                            )
                        }
                    }
                    val control = controlFor(tid, volOffset, volSize, tdPriority(row))
                    val existingDoc = if (previous != null) {
                        setStage(tid, "confirming_volume", "Verificando volume ${index + 1} de $count no Telegram", false)
                        remote.find(caption, control)
                    } else {
                        null
                    }
                    val doc = if (existingDoc != null) {
                        existingDoc
                    } else {
                        val spool = tempDir.resolve("%06d.vol".format(index))
                        try {
                            setStage(tid, "preparing_volume", "Preparando volume ${index + 1} de $count (SHA-256)", false)
                            val actualVolSha = writeUploadVolumeStreaming(path, volOffset, volSize, spool, tid)
                            if (actualVolSha != expectedSha) {
                                throw VaultError("source_changed", "Volume de origem ${index + 1} foi modificado.")
                            }
                            control.checkCancelled()
                            setStage(tid, "uploading_volume", "Enviando volume ${index + 1} de $count", true)
                            remote.sendStream(
                                fileName = "%06d.vol".format(index),
                                content = { Files.newInputStream(spool) },
                                size = volSize,
                                caption = caption,
                                control = control,
                            )
                        } finally {
                            runCatching { Files.deleteIfExists(spool) }
                        }
                    }
                    setStage(tid, "confirming_volume", "Aguardando confirmação do volume ${index + 1} de $count", false)
                    val checkedRef = remote.check(doc, caption, volSize)
                    catalog.transaction { tx ->
                        tx.execute(
                            "UPDATE volume SET ref = ? WHERE node_id = ? AND idx = ?",
                            listOf(CanonicalJson.encode(checkedRef.toCanonicalJson()), nodeId, index),
                        )
                        tx.execute("DELETE FROM meta WHERE key = ?", listOf("flight:$caption"))
                        tx.execute(
                            "UPDATE transfer SET checkpoint = max(checkpoint, ?), " +
                                "bytes_done = max(bytes_done, ?), defer_count = 0 WHERE id = ?",
                            listOf(index.toLong() + 1L, volOffset + volSize, tid),
                        )
                    }
                    checkedRef
                }

                manifestVolumes.add(
                    ManifestVolume(
                        index = index,
                        size = volSize,
                        sha256 = expectedSha,
                        chat = ref.chatId,
                        msg = ref.messageId,
                        uid = ref.uniqueId,
                    ),
                )
            }

            checkStop(tid)
            val manifestObj = ManifestV1(
                id = nodeId,
                size = totalSize,
                sha256 = totalDigest,
                volumeSize = limit,
                volumes = manifestVolumes,
                hasName = true,
                name = row.name,
                hasParent = true,
                parent = row.parentId,
                hasMime = true,
                mime = row.mime,
                hasCreated = true,
                created = row.createdAt ?: nowNs(),
                hasSrcCreatedNs = true,
                srcCreatedNs = row.sourceCreatedAt,
                hasSrcModifiedNs = true,
                srcModifiedNs = row.sourceModifiedAt,
            ).toJsonObject()

            catalog.transaction { tx ->
                tx.execute(
                    "UPDATE transfer SET upload_manifest = ? WHERE id = ?",
                    listOf(CanonicalJson.encode(manifestObj), tid),
                )
            }
            publishUpload(row, manifestObj)
        } finally {
            deleteDirectoryQuietly(tempDir)
        }
    }

    private fun computeOrReuseUploadFingerprint(
        path: Path,
        row: TransferRow,
        totalSize: Long,
        limit: Long,
        count: Int,
        mtimeNs: Long,
    ): Pair<String, List<String>> {
        val tid = row.id
        val stored = row.uploadFingerprint
        if (stored != null) {
            val arr = CanonicalJson.decode("{\"v\":$stored}").requireArray("v").elements
            val savedMtime = (arr[0] as JsonInt).value
            val savedTotal = (arr[1] as JsonString).value
            val savedHashes = (arr[2] as JsonArray).elements.map { (it as JsonString).value }
            if (savedHashes.size != count) {
                throw VaultError("integrity", "Impressão digital do upload inválida.")
            }
            if (savedMtime == mtimeNs) {
                return savedTotal to savedHashes
            }
        }

        val previous = catalog.transaction { tx ->
            tx.query("SELECT idx, sha256 FROM volume WHERE node_id = ? ORDER BY idx", listOf(row.nodeId)) { c ->
                c.getInt(0) to c.getString(1)!!
            }
        }
        val expectedFromVolumes = if (stored == null && previous.isNotEmpty()) {
            if (previous.size != count || previous.withIndex().any { (i, p) -> p.first != i }) {
                throw VaultError("source_unverified", "Este envio antigo não tem prova do conteúdo integral.")
            }
            previous.map { it.second }
        } else {
            emptyList()
        }

        val buffer = ByteArray(VolumeStreaming.DEFAULT_BUFFER_SIZE)
        val totalDigest = MessageDigest.getInstance("SHA-256")
        val hashes = ArrayList<String>(count)
        Files.newInputStream(path).use { input ->
            for (index in 0 until count) {
                yieldIfPreempted(tid)
                val volSize = minOf(limit, totalSize - index.toLong() * limit)
                val volDigest = MessageDigest.getInstance("SHA-256")
                var remaining = volSize
                while (remaining > 0L) {
                    checkStop(tid)
                    val toRead = minOf(buffer.size.toLong(), remaining).toInt()
                    val read = input.read(buffer, 0, toRead)
                    if (read < 0) {
                        throw VaultError("source_changed", "Origem foi truncada.")
                    }
                    if (read == 0) continue
                    volDigest.update(buffer, 0, read)
                    totalDigest.update(buffer, 0, read)
                    remaining -= read.toLong()
                }
                val sha = bytesToHex(volDigest.digest())
                if (expectedFromVolumes.isNotEmpty() && sha != expectedFromVolumes[index]) {
                    throw VaultError("source_changed", "Volume de origem ${index + 1} foi modificado.")
                }
                hashes.add(sha)
            }
            if (input.read() >= 0) {
                throw VaultError("source_changed", "Origem cresceu durante a leitura.")
            }
        }

        val postMtime = fileTimeToNs(Files.getLastModifiedTime(path, LinkOption.NOFOLLOW_LINKS))
        val postSize = Files.size(path)
        if (postMtime != mtimeNs || postSize != totalSize) {
            throw VaultError("source_changed", "Origem alterada durante a leitura.")
        }

        val finalDigest = bytesToHex(totalDigest.digest())
        val fingerprintPayload = CanonicalJson.encode(
            JsonObject(
                mapOf(
                    "v" to JsonArray(
                        listOf(
                            JsonInt(mtimeNs),
                            JsonString(finalDigest),
                            JsonArray(hashes.map(::JsonString)),
                        ),
                    ),
                ),
            ),
        ).removePrefix("{\"v\":").removeSuffix("}")
        catalog.transaction { tx ->
            tx.execute("UPDATE transfer SET upload_fingerprint = ? WHERE id = ?", listOf(fingerprintPayload, tid))
        }
        return finalDigest to hashes
    }

    private fun writeUploadVolumeStreaming(
        src: Path,
        offset: Long,
        size: Long,
        dest: Path,
        tid: Long,
    ): String {
        val buffer = ByteArray(VolumeStreaming.DEFAULT_BUFFER_SIZE)
        val digest = MessageDigest.getInstance("SHA-256")
        FileChannel.open(src, StandardOpenOption.READ).use { channel ->
            channel.position(offset)
            val input = java.nio.channels.Channels.newInputStream(channel)
            Files.newOutputStream(dest).use { output ->
                var remaining = size
                while (remaining > 0L) {
                    checkStop(tid)
                    val toRead = minOf(buffer.size.toLong(), remaining).toInt()
                    val read = input.read(buffer, 0, toRead)
                    if (read < 0) {
                        throw VaultError("source_changed", "Origem foi truncada.")
                    }
                    if (read == 0) continue
                    digest.update(buffer, 0, read)
                    output.write(buffer, 0, read)
                    remaining -= read.toLong()
                }
                output.flush()
            }
        }
        return bytesToHex(digest.digest())
    }

    private fun publishUpload(row: TransferRow, manifest: JsonObject) {
        val tid = row.id
        val nodeId = row.nodeId
        ManifestV1.validateJson(manifest, chatId = remote.config.chatId)
        val manifestId = manifest.requireString("id")
        val manifestSize = manifest.requireLong("size")
        if (manifestId != nodeId || (row.size != null && manifestSize != row.size)) {
            throw VaultError("integrity", "Manifesto local pertence a outro upload.")
        }
        checkStop(tid)
        setStage(tid, "publishing_manifest", "Publicando manifesto", false)
        remote.publishManifest(
            nodeId = nodeId,
            manifest = manifest,
            control = TransferControl(
                onProgress = { _, _ -> },
                checkCancelled = { checkStop(tid) },
                priority = tdPriority(row),
            ),
        )
        setStage(tid, "updating_catalog", "Atualizando catálogo", false)
        var v2Enqueued = false
        val isImport = row.telegramImport != null
        val sha = manifest.getStringOrNull("sha256")
        val volCount = manifest.requireArray("volumes").elements.size
        val encodedManifest = CanonicalJson.encode(manifest)

        catalog.transaction { tx ->
            val nodeRow = tx.queryOne(
                "SELECT parent_id, name, mime FROM node WHERE id = ?",
                listOf(nodeId),
            ) { c -> Triple(c.getString(0), c.getString(1)!!, c.getString(2)) }
                ?: throw VaultError("remote_removed", "Objeto removido remotamente.")
            val fenceMsg = tx.queryOne("SELECT fence_message_id FROM sync_state WHERE id = 1") {
                it.getLongOrNull(0)
            }
            val v2Active = fenceMsg != null
            finishInTx(tx, tid)

            val importMeta = if (isImport) {
                CanonicalJson.encode(
                    JsonObject(
                        mapOf(
                            "count" to JsonInt(volCount.toLong()),
                            "key" to JsonString(manifest.requireString("import_key")),
                        ),
                    ),
                )
            } else {
                null
            }
            tx.execute(
                "UPDATE transfer SET upload_manifest = NULL, upload_fingerprint = NULL, telegram_import = ? " +
                    "WHERE id = ?",
                listOf(importMeta, tid),
            )
            val integrity = when {
                isImport && sha == null -> "unknown"
                isImport -> "known"
                v2Active -> "known"
                else -> null
            }
            tx.execute(
                "UPDATE node SET state = 'ready', sha256 = ?, manifest = ?, modified_at = ?, integrity = ? " +
                    "WHERE id = ?",
                listOf(sha, encodedManifest, nowNs(), integrity, nodeId),
            )
            if (v2Active) {
                val putFileOp = JsonObject(
                    mapOf(
                        "integrity" to JsonString(if (sha == null) "unknown" else "known"),
                        "manifest" to manifest,
                        "mime" to (nodeRow.third?.let(::JsonString) ?: JsonNull),
                        "name" to JsonString(nodeRow.second),
                        "node" to JsonString(nodeId),
                        "op" to JsonString("put_file"),
                        "parent" to (nodeRow.first?.let(::JsonString) ?: JsonNull),
                        "telegram_message_at" to (manifest.getLongOrNull("telegram_date")?.let(::JsonInt) ?: JsonNull),
                    ),
                )
                remote.enqueueEventInTx(tx, listOf(putFileOp), atNs = nowNs())
                v2Enqueued = true
            } else {
                catalog.recordJournalInTx(tx, if (isImport) "import" else "upload", listOf(nodeId))
            }
            if (isImport) {
                for (index in 0 until volCount) {
                    val copyCap = ManifestV1.volumeCaptionFor(manifest, index)
                    tx.execute("DELETE FROM meta WHERE key = ?", listOf("send:$copyCap"))
                }
            }
        }
        if (v2Enqueued) {
            remote.reprojectLocal()
        }
    }

    private fun executeDownload(row: TransferRow) {
        val tid = row.id
        val dest = Path.of(row.path)
        val parent = dest.parent
            ?: throw VaultError("invalid_destination", "Destino de download inválido.")
        if (!Files.isDirectory(parent)) {
            throw VaultError("invalid_destination", "Pasta de destino não existe.")
        }
        if (Files.exists(dest, LinkOption.NOFOLLOW_LINKS)) {
            throw VaultError("destination_exists", "Destino já existe.")
        }

        val isAutoResumed = progressLock.withLock { tid in autoResumed }
        if (!isAutoResumed) {
            setStage(tid, "reading_manifest", "Consultando manifesto", false)
        }
        val manifestRaw = row.manifest ?: throw VaultError("integrity", "Manifesto ausente.")
        val manifest = CanonicalJson.decode(manifestRaw)
        ManifestV1.validateJson(manifest, chatId = remote.config.chatId)
        val volumes = manifest.requireArray("volumes").elements.map { it as JsonObject }
        val expectedHash = manifest.getStringOrNull("sha256") ?: row.nodeSha256
        val totalSize = row.size ?: manifest.requireLong("size")

        val stageFileName = row.downloadStage ?: ".vaultgram-${remote.config.namespace}-${row.nodeId}-$tid.part".also { name ->
            catalog.transaction { tx ->
                tx.execute("UPDATE transfer SET download_stage = ? WHERE id = ?", listOf(name, tid))
            }
        }
        val stagePath = parent.resolve(stageFileName)
        if (!Files.exists(stagePath, LinkOption.NOFOLLOW_LINKS)) {
            Files.createFile(stagePath)
        }

        val initialCheckpoint = if (volumes.isNotEmpty() && volumes[0].getStringOrNull("sha256") != null) {
            minOf(row.checkpoint.toInt(), volumes.size)
        } else {
            0
        }

        val tempDir = createTempWorkDir("vaultgram-download-")
        try {
            val totalDigest = MessageDigest.getInstance("SHA-256")
            var base = 0L
            var startIdx = 0

            FileChannel.open(stagePath, StandardOpenOption.READ, StandardOpenOption.WRITE).use { stageCh ->
                // Verifica prefixo já baixado em streaming (buffer 1 MiB)
                for (i in 0 until initialCheckpoint) {
                    setStage(tid, "verifying_checkpoint", "Verificando volumes já baixados", false)
                    val vol = volumes[i]
                    val volSize = vol.requireLong("size")
                    val volSha = vol.getStringOrNull("sha256")
                    val candidateDigest = cloneDigest(totalDigest)
                    stageCh.position(base)
                    val input = java.nio.channels.Channels.newInputStream(stageCh)
                    val ok = copyAndVerifyStreaming(input, null, volSize, volSha, candidateDigest, tid)
                    if (!ok) {
                        stageCh.truncate(base)
                        stageCh.force(true)
                        catalog.transaction { tx ->
                            tx.execute(
                                "UPDATE transfer SET checkpoint = ?, bytes_done = ? WHERE id = ?",
                                listOf(startIdx.toLong(), base, tid),
                            )
                        }
                        break
                    }
                    // Commit do estado do digest integral para este volume verificado
                    updateDigestFromRange(stageCh, base, volSize, totalDigest)
                    base += volSize
                    startIdx++
                }
                stageCh.truncate(base)
                stageCh.position(base)

                // Baixa e valida os volumes restantes em streaming
                for (i in startIdx until volumes.size) {
                    yieldIfPreempted(tid)
                    val vol = volumes[i]
                    val volSize = vol.requireLong("size")
                    val volSha = vol.getStringOrNull("sha256")
                    val caption = ManifestV1.volumeCaptionFor(manifest, i)
                    val ref = MessageRef(
                        chatId = vol.requireLong("chat"),
                        messageId = vol.requireLong("msg"),
                        uniqueId = vol.requireString("uid"),
                    )
                    val spool = tempDir.resolve("vol_$i.bin")
                    try {
                        setStage(tid, "downloading_volume", "Baixando volume ${i + 1} de ${volumes.size}", true)
                        Files.newOutputStream(spool).use { out ->
                            remote.call {
                                remote.transport.downloadDocument(
                                    ref = ref,
                                    caption = caption,
                                    output = out,
                                    control = controlFor(tid, base, volSize, tdPriority(row)),
                                )
                            }
                        }
                        setStage(
                            tid,
                            "assembling",
                            if (expectedHash != null) {
                                "Reconstituindo e verificando volume ${i + 1} de ${volumes.size}"
                            } else {
                                "Calculando o primeiro SHA-256 do documento"
                            },
                            false,
                        )
                        Files.newInputStream(spool).use { inp ->
                            val stageOut = NonClosingChannelOutputStream(stageCh)
                            val ok = copyAndVerifyStreaming(inp, stageOut, volSize, volSha, totalDigest, tid)
                            if (!ok || inp.read() >= 0) {
                                throw VaultError("integrity", "Volume $i corrompido.")
                            }
                        }
                    } finally {
                        runCatching { Files.deleteIfExists(spool) }
                    }
                    base += volSize
                    stageCh.force(true)
                    catalog.transaction { tx ->
                        tx.execute(
                            "UPDATE transfer SET checkpoint = ?, bytes_done = ?, defer_count = 0 WHERE id = ?",
                            listOf(i.toLong() + 1L, base, tid),
                        )
                    }
                }

                setStage(tid, "verifying_sha256", "Verificando integridade SHA-256", false)
                val finalSha = bytesToHex(totalDigest.digest())
                if (base != totalSize || (expectedHash != null && finalSha != expectedHash)) {
                    throw VaultError("integrity", "Hash ou tamanho do arquivo remontado divergente.")
                }
                stageCh.force(true)

                if (expectedHash == null) {
                    registerImportHash(row, finalSha)
                }
            }

            setStage(tid, "finalizing", "Finalizando arquivo", false)
            publishDownload(row, stagePath, dest)
            runCatching { Files.deleteIfExists(stagePath) }
        } finally {
            deleteDirectoryQuietly(tempDir)
        }
    }

    private fun registerImportHash(row: TransferRow, digest: String) {
        var v2Enqueued = false
        catalog.transaction { tx ->
            val current = tx.queryOne(
                "SELECT sha256, integrity, content_rev FROM node WHERE id = ?",
                listOf(row.nodeId),
            ) { c -> Triple(c.getString(0), c.getString(1), c.getString(2) ?: "") }
                ?: throw VaultError("remote_removed", "Objeto removido remotamente.")
            val existingSha = current.first
            if (existingSha != null && existingSha != digest) {
                throw VaultError("integrity", "O SHA-256 diverge do primeiro registro.")
            }
            if (existingSha == null) {
                tx.execute(
                    "UPDATE node SET sha256 = ?, integrity = 'recorded' WHERE id = ?",
                    listOf(digest, row.nodeId),
                )
                val fenceMsg = tx.queryOne("SELECT fence_message_id FROM sync_state WHERE id = 1") {
                    it.getLongOrNull(0)
                }
                if (fenceMsg != null) {
                    remote.enqueueEventInTx(
                        tx,
                        listOf(
                            JsonObject(
                                mapOf(
                                    "expect" to JsonString(current.third),
                                    "node" to JsonString(row.nodeId),
                                    "op" to JsonString("record_hash"),
                                    "sha256" to JsonString(digest),
                                ),
                            ),
                        ),
                        atNs = nowNs(),
                    )
                    v2Enqueued = true
                } else {
                    catalog.recordJournalInTx(tx, "record_hash", listOf(row.nodeId))
                }
            }
            tx.execute("UPDATE transfer SET verified_sha256 = 0 WHERE id = ?", listOf(row.id))
        }
        if (v2Enqueued) {
            remote.reprojectLocal()
        }
    }

    private fun publishDownload(row: TransferRow, stagePath: Path, dest: Path) {
        if (row.sourceModifiedAt != null) {
            runCatching {
                Files.setLastModifiedTime(stagePath, FileTime.from(row.sourceModifiedAt, TimeUnit.NANOSECONDS))
            }
        }
        var v2Enqueued = false
        catalog.transaction { tx ->
            if (tx.queryOne("SELECT 1 FROM node WHERE id = ?", listOf(row.nodeId)) { it.getInt(0) } == null) {
                throw VaultError("remote_removed", "Objeto removido remotamente.")
            }
            finishInTx(tx, row.id)
            if (Files.exists(dest, LinkOption.NOFOLLOW_LINKS)) {
                throw VaultError("destination_exists", "Destino já existe.")
            }
            try {
                Files.move(stagePath, dest, StandardCopyOption.ATOMIC_MOVE)
            } catch (_: java.nio.file.AtomicMoveNotSupportedException) {
                Files.move(stagePath, dest)
            }
            val now = nowNs()
            tx.execute("UPDATE node SET opened_at = ? WHERE id = ?", listOf(now, row.nodeId))
            val fenceMsg = tx.queryOne("SELECT fence_message_id FROM sync_state WHERE id = 1") {
                it.getLongOrNull(0)
            }
            if (fenceMsg != null) {
                remote.enqueueEventInTx(
                    tx,
                    listOf(
                        JsonObject(
                            mapOf(
                                "node" to JsonString(row.nodeId),
                                "op" to JsonString("open"),
                            ),
                        ),
                    ),
                    atNs = now,
                )
                v2Enqueued = true
            } else {
                catalog.recordJournalInTx(tx, "open", listOf(row.nodeId))
            }
        }
        if (v2Enqueued) {
            remote.reprojectLocal()
        }
    }

    private fun copyAndVerifyStreaming(
        input: InputStream,
        output: OutputStream?,
        size: Long,
        expectedSha: String?,
        totalDigest: MessageDigest,
        tid: Long,
    ): Boolean {
        val volDigest = MessageDigest.getInstance("SHA-256")
        val buffer = ByteArray(VolumeStreaming.DEFAULT_BUFFER_SIZE)
        var remaining = size
        while (remaining > 0L) {
            checkStop(tid)
            val toRead = minOf(buffer.size.toLong(), remaining).toInt()
            val read = input.read(buffer, 0, toRead)
            if (read < 0) return false
            if (read == 0) continue
            totalDigest.update(buffer, 0, read)
            volDigest.update(buffer, 0, read)
            output?.write(buffer, 0, read)
            remaining -= read.toLong()
        }
        return expectedSha == null || bytesToHex(volDigest.digest()) == expectedSha
    }

    private fun cloneDigest(source: MessageDigest): MessageDigest =
        runCatching { source.clone() as MessageDigest }.getOrElse { MessageDigest.getInstance("SHA-256") }

    private fun updateDigestFromRange(ch: FileChannel, start: Long, size: Long, digest: MessageDigest) {
        ch.position(start)
        val input = java.nio.channels.Channels.newInputStream(ch)
        val buffer = ByteArray(VolumeStreaming.DEFAULT_BUFFER_SIZE)
        var remaining = size
        while (remaining > 0L) {
            val toRead = minOf(buffer.size.toLong(), remaining).toInt()
            val read = input.read(buffer, 0, toRead)
            if (read < 0) break
            if (read == 0) continue
            digest.update(buffer, 0, read)
            remaining -= read.toLong()
        }
    }

    private fun finishInTx(tx: VaultSqlDatabase, tid: Long) {
        val cmd = tx.queryOne("SELECT command FROM transfer WHERE id = ?", listOf(tid)) { it.getString(0) }
        if (cmd != null) {
            throw VaultError(cmd, "Transferência interrompida pelo usuário.")
        }
        tx.execute(
            "UPDATE transfer SET state = 'done', pause_reason = NULL, priority = 0, defer_count = 0, " +
                "retry_at = 0, command = NULL WHERE id = ?",
            listOf(tid),
        )
    }

    private fun removeDownloadStage(row: TransferRow) {
        val stageName = row.downloadStage ?: return
        val parent = Path.of(row.path).parent ?: return
        val stagePath = parent.resolve(stageName)
        Files.deleteIfExists(stagePath)
    }

    private fun createTempWorkDir(prefix: String): Path {
        val base = workDir
        return if (base != null) {
            Files.createDirectories(base)
            Files.createTempDirectory(base, prefix)
        } else {
            Files.createTempDirectory(prefix)
        }
    }

    private fun deleteDirectoryQuietly(dir: Path) {
        runCatching {
            if (Files.exists(dir)) {
                Files.walk(dir).use { stream ->
                    stream.sorted(Comparator.reverseOrder()).forEach { p ->
                        runCatching { Files.deleteIfExists(p) }
                    }
                }
            }
        }
    }

    private fun selectInTx(tx: VaultSqlDatabase, tid: Long): TransferRow =
        tx.queryOne("$TRANSFER_ROWS_SQL WHERE t.id = ?", listOf(tid), ::rowFromCursor)
            ?: throw VaultError("not_found", "Transferência não encontrada.")

    private fun buildStatus(row: TransferRow): TransferStatus {
        var done = row.bytesDone
        var currentSpeed = 0.0
        var state = row.state
        val removed = row.nodePresent == null || row.error == "remote_removed"
        val size = row.size ?: row.bytesDone
        val name = row.name ?: Path.of(row.path).fileName?.toString().orEmpty()

        val (active, liveStage, isAutoResumed) = progressLock.withLock {
            Triple(live[row.id], stages[row.id], row.id in autoResumed)
        }
        var seconds = row.activeSeconds
        var stage = state
        var stageDetail = ""
        var determinate = false

        when {
            row.pauseReason == "remote_removed" || removed -> {
                stage = "remote_removed"
                stageDetail = "Item removido remotamente"
                determinate = false
            }
            state == "queued" -> stageDetail = "Aguardando na fila"
            state == "done" -> {
                stageDetail = "Concluído"
                determinate = true
            }
            state == "retry" && row.error == "send_unconfirmed" -> {
                stage = "confirming"
                stageDetail = "Aguardando confirmação do Telegram"
            }
        }

        if (active != null && state == "running") {
            done = maxOf(done, active.done)
            val now = monoSec()
            seconds += maxOf(0.0, now - active.startedSec)
            currentSpeed = if (now - active.timestampSec <= 4.0) active.rate else 0.0
            val stopping = row.command?.let { STOPPING_STATES[it] }
            if (stopping != null) {
                state = stopping
                stage = stopping
                stageDetail = if (stopping == "pausing") "Pausando…" else "Cancelando…"
                determinate = false
                currentSpeed = 0.0
            } else if (liveStage != null) {
                stage = liveStage.stage
                stageDetail = liveStage.detail
                determinate = liveStage.determinate
                if (!determinate) currentSpeed = 0.0
            } else {
                stageDetail = "Em processamento"
                determinate = false
            }
        }

        val averageSpeed = if (seconds > 0.0) done.toDouble() / seconds else 0.0
        val eta = if (currentSpeed > 0.0 && determinate) maxOf(0L, size - done).toDouble() / currentSpeed else null

        return TransferStatus(
            id = row.id,
            nodeId = row.nodeId,
            direction = if (row.telegramImport != null) "import" else row.direction,
            state = state,
            bytesDone = done,
            total = size,
            currentSpeed = currentSpeed,
            averageSpeed = averageSpeed,
            eta = eta,
            error = row.error,
            nextRetryAt = row.retryAt,
            name = name,
            volumesDone = row.checkpoint,
            totalVolumes = volumeCountFor(row),
            stage = stage,
            stageDetail = stageDetail,
            stageDeterminate = determinate,
            pauseReason = row.pauseReason,
            priority = row.priority,
            autoResumed = isAutoResumed,
            downloadPath = if (state == "done" && row.direction == "down") row.path else null,
        )
    }

    private fun volumeCountFor(row: TransferRow): Int {
        if (row.telegramImport != null) {
            val state = CanonicalJson.decode(row.telegramImport)
            val countVal = state.getLongOrNull("count")
            if (countVal != null) return countVal.toInt()
            val vols = state["volumes"] as? JsonArray
            if (vols != null) return vols.elements.size
            return if (state.getStringOrNull("kind") == "document") 1 else 0
        }
        if (row.nodeIntegrity == "unknown" || row.nodeIntegrity == "recorded") {
            return 1
        }
        val size = row.size ?: return row.checkpoint.toInt()
        return planVolumeCount(size, row.volumeSize).toInt()
    }

    private fun rowFromCursor(c: SqlCursor): TransferRow = TransferRow(
        id = c.getLong("id"),
        nodeId = c.getString("node_id")!!,
        direction = c.getString("direction")!!,
        state = c.getString("state")!!,
        path = c.getString("path")!!,
        sourceSignature = c.getString("source_signature"),
        volumeSize = c.getLong("volume_size"),
        checkpoint = c.getLong("checkpoint"),
        bytesDone = c.getLong("bytes_done"),
        attempts = c.getInt("attempts"),
        retryAt = c.getDouble("retry_at"),
        activeSeconds = c.getDouble("active_seconds"),
        error = c.getString("error"),
        command = c.getString("command"),
        destRoot = c.getString("dest_root"),
        pauseReason = c.getString("pause_reason"),
        priority = c.getInt("priority"),
        deferCount = c.getInt("defer_count"),
        uploadFingerprint = c.getString("upload_fingerprint"),
        uploadManifest = c.getString("upload_manifest"),
        destIdentity = c.getString("dest_identity"),
        downloadStage = c.getString("download_stage"),
        telegramImport = c.getString("telegram_import"),
        verifiedSha256 = c.getLongOrNull("verified_sha256")?.toInt(),
        nodePresent = c.getString("node_present"),
        size = c.getLongOrNull("size"),
        manifest = c.getString("manifest"),
        parentId = c.getString("parent_id"),
        name = c.getString("name"),
        mime = c.getString("mime"),
        createdAt = c.getLongOrNull("created_at"),
        sourceCreatedAt = c.getLongOrNull("source_created_at"),
        sourceModifiedAt = c.getLongOrNull("source_modified_at"),
        nodeSha256 = c.getString("node_sha256"),
        nodeIntegrity = c.getString("node_integrity"),
        nodeContentRev = c.getString("node_content_rev"),
    )

    companion object {
        private fun fileTimeToNs(time: FileTime): Long {
            val instant = time.toInstant()
            return instant.epochSecond * 1_000_000_000L + instant.nano.toLong()
        }

        private fun encodeSourceSignature(size: Long, mtimeNs: Long): String =
            CanonicalJson.encode(
                JsonObject(mapOf("v" to JsonArray(listOf(JsonInt(size), JsonInt(mtimeNs))))),
            ).removePrefix("{\"v\":").removeSuffix("}")

        private fun sameSourceSignature(stored: String?, size: Long, mtimeNs: Long): Boolean {
            if (stored == null) return false
            val arr = runCatching {
                CanonicalJson.decode("{\"v\":$stored}").requireArray("v").elements
            }.getOrNull() ?: return false
            return arr.size == 2 &&
                arr[0] is JsonInt && (arr[0] as JsonInt).value == size &&
                arr[1] is JsonInt && (arr[1] as JsonInt).value == mtimeNs
        }
    }
}

private class NonClosingChannelOutputStream(private val channel: FileChannel) : OutputStream() {
    override fun write(b: Int) {
        val buf = java.nio.ByteBuffer.wrap(byteArrayOf(b.toByte()))
        while (buf.hasRemaining()) channel.write(buf)
    }

    override fun write(b: ByteArray, off: Int, len: Int) {
        val buf = java.nio.ByteBuffer.wrap(b, off, len)
        while (buf.hasRemaining()) channel.write(buf)
    }
}

private fun randomTransferHexId(): String {
    val bytes = ByteArray(16)
    TRANSFER_UUID_GEN.nextBytes(bytes)
    return bytesToHex(bytes)
}
