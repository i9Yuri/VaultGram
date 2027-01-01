package com.vaultgram.core

import com.vaultgram.core.transport.MessageRef
import com.vaultgram.core.transport.TelegramDocument
import com.vaultgram.core.transport.TelegramPage
import com.vaultgram.core.transport.TelegramSource
import com.vaultgram.core.transport.VaultTransport
import java.io.Closeable
import java.nio.file.Path
import java.security.SecureRandom
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

private val FACADE_UUID_GEN = SecureRandom()

/**
 * Fachada unificada do núcleo `:core` para as camadas Android (`:platform` e `:app`).
 * Agrupa catálogo FTS5, Sync v2, fila persistente em streaming, importação server-side
 * e inventário somente leitura de órfãos com barreiras D1–D7 via `OrphanGuard`.
 */
class VaultCoreService(
    val catalog: CatalogStore,
    val transport: VaultTransport,
    val syncConfig: VaultSyncConfig,
    transferConfig: TransferConfig = TransferConfig(),
    clockNs: () -> Long = { System.currentTimeMillis() * 1_000_000L },
    settleNs: Long = DEFAULT_SETTLE_NS,
    workDir: Path? = null,
    private val idGenerator: () -> String = ::randomFacadeHexId,
) : Closeable {
    private val serviceLock = ReentrantLock()
    private val clockNsProvider: () -> Long = clockNs

    val remote: RemoteSyncService
    val importService: TelegramImportService
    val transfers: TransferService

    init {
        if (transport.chatId != syncConfig.chatId || transport.environment != syncConfig.environment) {
            throw VaultError("config", "Configuração de armazenamento inválida.")
        }
        remote = RemoteSyncService(
            catalog = catalog,
            transport = transport,
            config = syncConfig,
            clockNs = clockNsProvider,
            settleNs = settleNs,
            idGenerator = idGenerator,
        )
        importService = TelegramImportService(
            catalog = catalog,
            remote = remote,
            idGenerator = idGenerator,
        )
        transfers = TransferService(
            catalog = catalog,
            remote = remote,
            importService = importService,
            config = transferConfig,
            workDir = workDir,
            idGenerator = idGenerator,
        )
    }

    override fun close() {
        serviceLock.withLock {
            catalog.close()
        }
    }

    // ---- Catálogo (leitura) ----

    fun deviceId(): String = catalog.deviceId()

    fun syncState(): SyncStateSummary = catalog.syncState()

    fun isSyncV2Active(): Boolean = remote.isSyncV2Active()

    fun get(nodeId: String): CatalogNode = catalog.get(nodeId)

    fun getManifest(nodeId: String): JsonObject? = catalog.getManifest(nodeId)

    fun fileFacts(nodeId: String): FileFacts = catalog.fileFacts(nodeId)

    fun list(parentId: String? = null): List<CatalogNode> = catalog.list(parentId)

    fun search(text: String, limit: Int = 100): List<CatalogNode> = catalog.search(text, limit)

    fun favorites(): List<CatalogNode> = catalog.favorites()

    fun recents(limit: Int = 50): List<CatalogNode> = catalog.recents(limit)

    fun trash(): List<CatalogNode> = catalog.trash()

    fun trashRetention(): List<TrashRetention> = catalog.trashRetention(clockNsProvider())

    // ---- Catálogo (mutações: Sync v2 quando ativo, local/v1 caso contrário) ----

    fun mkdir(name: String, parentId: String? = null): String {
        if (!remote.isSyncV2Active()) {
            return catalog.mkdirLocal(name = name, parentId = parentId, id = idGenerator(), nowNs = clockNsProvider())
        }
        validateName(name)
        val nodeId = idGenerator()
        catalog.transaction { tx ->
            catalog.requirePurgeTombstoneInTx(tx)
            catalog.requireParentInTx(tx, parentId)
        }
        val op = JsonObject(
            mapOf(
                "name" to JsonString(name),
                "node" to JsonString(nodeId),
                "op" to JsonString("mkdir"),
                "parent" to (parentId?.let(::JsonString) ?: JsonNull),
            ),
        )
        remote.enqueueSyncEvent(listOf(op), atNs = clockNsProvider())
        return nodeId
    }

    fun rename(nodeId: String, newName: String) {
        change(listOf(CatalogChange(nodeId = nodeId, action = "rename", value = newName)))
    }

    fun move(nodeId: String, newParentId: String?) {
        change(listOf(CatalogChange(nodeId = nodeId, action = "move", value = newParentId)))
    }

    fun trash(nodeId: String) {
        change(listOf(CatalogChange(nodeId = nodeId, action = "trash")))
    }

    fun restore(nodeId: String) {
        change(listOf(CatalogChange(nodeId = nodeId, action = "restore")))
    }

    fun setFavorite(nodeId: String, favorite: Boolean) {
        change(listOf(CatalogChange(nodeId = nodeId, action = "favorite", value = favorite)))
    }

    fun markOpened(nodeId: String) {
        change(listOf(CatalogChange(nodeId = nodeId, action = "open")))
    }

    fun change(changes: List<CatalogChange>) {
        if (changes.isEmpty()) return
        if (!remote.isSyncV2Active()) {
            catalog.changeLocal(changes, nowNs = clockNsProvider())
            return
        }
        val ops = ArrayList<JsonObject>(changes.size)
        catalog.transaction { tx ->
            catalog.requirePurgeTombstoneInTx(tx)
            for (item in changes) {
                val action = item.action
                val node = catalog.requireNodeInTx(tx, item.nodeId, visible = action != "restore")
                val opObj = when (action) {
                    "rename" -> {
                        val name = item.value as? String
                            ?: throw VaultError("invalid_name", "Nome inválido.")
                        validateName(name)
                        JsonObject(
                            mapOf(
                                "name" to JsonString(name),
                                "node" to JsonString(item.nodeId),
                                "op" to JsonString("rename"),
                            ),
                        )
                    }
                    "move" -> {
                        val dest = item.value as? String
                        if (item.value != null && dest == null) {
                            throw VaultError("invalid_change", "Destino inválido.")
                        }
                        catalog.requireParentInTx(tx, dest)
                        if (dest != null && dest in catalog.subtreeInTx(tx, item.nodeId)) {
                            throw VaultError("cycle", "Mover o objeto criaria um ciclo.")
                        }
                        JsonObject(
                            mapOf(
                                "node" to JsonString(item.nodeId),
                                "op" to JsonString("move"),
                                "parent" to (dest?.let(::JsonString) ?: JsonNull),
                            ),
                        )
                    }
                    "trash" -> JsonObject(
                        mapOf(
                            "node" to JsonString(item.nodeId),
                            "op" to JsonString("trash"),
                        ),
                    )
                    "restore" -> {
                        if (node.trashedAt == null || node.state != "ready") {
                            throw VaultError("invalid_state", "Objeto fora da lixeira.")
                        }
                        catalog.requireParentInTx(tx, node.parentId)
                        JsonObject(
                            mapOf(
                                "node" to JsonString(item.nodeId),
                                "op" to JsonString("restore"),
                            ),
                        )
                    }
                    "favorite" -> {
                        val fav = item.value as? Boolean
                            ?: throw VaultError("invalid_change", "Alteração inválida.")
                        JsonObject(
                            mapOf(
                                "node" to JsonString(item.nodeId),
                                "op" to JsonString("favorite"),
                                "value" to JsonBool(fav),
                            ),
                        )
                    }
                    "open" -> JsonObject(
                        mapOf(
                            "node" to JsonString(item.nodeId),
                            "op" to JsonString("open"),
                        ),
                    )
                    else -> throw VaultError("invalid_change", "Alteração inválida.")
                }
                ops.add(opObj)
            }
        }
        remote.enqueueSyncEvent(ops, atNs = clockNsProvider())
    }

    // ---- Fila de transferências ----

    fun enqueueUpload(path: Path, parentId: String? = null, name: String? = null): Long =
        transfers.enqueueUpload(path = path, parentId = parentId, name = name)

    fun enqueueDownload(nodeId: String, dest: Path): Long =
        transfers.enqueueDownload(nodeId = nodeId, dest = dest)

    fun transfer(tid: Long): TransferStatus = transfers.status(tid)

    fun progress(): QueueProgress = transfers.progress()

    fun events(): List<TransferStatus> = transfers.events()

    fun pause(tid: Long) = transfers.command(tid, "paused")

    fun resume(tid: Long) = transfers.command(tid, "queued")

    fun cancel(tid: Long) = transfers.command(tid, "cancelled")

    fun prioritize(tid: Long) = transfers.prioritize(tid)

    fun setQueueMode(mode: String) = transfers.setQueueMode(mode)

    fun queueMode(): String = transfers.queueMode()

    fun reconcileRemoteRemoved(): List<Long> = transfers.reconcileRemoteRemoved()

    fun runReady(stopRequested: (() -> Boolean)? = null): List<TransferStatus> = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeTombstoneInTx(tx) }
        val nowSec = clockNsProvider().toDouble() / 1_000_000_000.0
        val blockedBefore = catalog.transaction { tx -> remote.blockedUntilSeconds(tx) > nowSec }
        if (blockedBefore) {
            return@withLock emptyList()
        }
        remote.reconcile()
        if (remote.isSyncV2Active()) {
            transfers.reconcileRemoteRemoved()
        }
        val result = transfers.runReady(stopRequested)
        val afterSec = clockNsProvider().toDouble() / 1_000_000_000.0
        val blockedAfter = catalog.transaction { tx -> remote.blockedUntilSeconds(tx) > afterSec }
        if (!blockedAfter && remote.isSyncV2Active()) {
            if (remote.publishOutbox() > 0) {
                remote.pullV2()
                transfers.reconcileRemoteRemoved()
            }
        }
        result
    }

    // ---- Importação server-side do Telegram ----

    fun resolveImportSource(address: String): TelegramSource = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeTombstoneInTx(tx) }
        importService.resolveImportSource(address)
    }

    fun importDocuments(chatId: Long, query: String = "", cursor: Long = 0L): TelegramPage = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeTombstoneInTx(tx) }
        importService.listImportDocuments(chatId = chatId, query = query, cursor = cursor)
    }

    fun enqueueTelegramImport(
        chatId: Long,
        documents: List<TelegramDocument>,
        parentId: String? = null,
        confirm: Boolean = false,
    ): List<Long> {
        if (!confirm) {
            throw VaultError("confirmation_required", "A importação exige confirmação explícita.")
        }
        requireImportTransport(remote)
        return transfers.enqueueTelegramImport(chatId = chatId, documents = documents, parentId = parentId)
    }

    // ---- Sync v2 ----

    fun migrateToSyncV2(label: String = "Android"): SyncStateSummary = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeIdleInTx(tx) }
        remote.migrateToSyncV2(label = label)
    }

    fun pullSyncV2(): Int = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeIdleInTx(tx) }
        val count = remote.pullV2()
        transfers.reconcileRemoteRemoved()
        count
    }

    fun publishOutbox(): Int = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeTombstoneInTx(tx) }
        remote.publishOutbox()
    }

    fun publishCheckpointV2(): MessageRef = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeTombstoneInTx(tx) }
        remote.publishCheckpointV2()
    }

    fun enqueueSyncEvent(ops: List<JsonObject>, atNs: Long? = null): OutboxEntry = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeTombstoneInTx(tx) }
        remote.enqueueSyncEvent(ops, atNs = atNs)
    }

    fun sync(): Int = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeTombstoneInTx(tx) }
        if (!remote.isSyncV2Active()) {
            return@withLock 0
        }
        val count = remote.publishOutbox()
        if (count > 0) {
            remote.pullV2()
            transfers.reconcileRemoteRemoved()
        }
        count
    }

    fun reconcile(): Int = serviceLock.withLock {
        catalog.transaction { tx -> catalog.requirePurgeIdleInTx(tx) }
        val count = remote.reconcile()
        if (remote.isSyncV2Active()) {
            transfers.reconcileRemoteRemoved()
        }
        count
    }

    // ---- Inventário de órfãos e barreiras D1–D7 (exclusão física desabilitada) ----

    val isReadOnlyInventoryProfile: Boolean
        get() = OrphanGuard.isReadOnlyInventoryProfile(syncConfig.environment)

    val isAutoRetentionAllowed: Boolean
        get() = !isReadOnlyInventoryProfile && OrphanGuard.isAutoRetentionAllowed(catalog)

    fun planOrphans(): OrphanPlan = OrphanGuard.planOrphans(catalog, syncConfig)

    fun evaluateV2GcBlockers(volumeMsgId: Long, checkRemote: Boolean = false): List<String> =
        OrphanGuard.evaluateV2GcBlockers(
            catalog = catalog,
            config = syncConfig,
            volumeMsgId = volumeMsgId,
            remote = if (checkRemote) remote else null,
        )

    fun requirePhysicalPurgeAllowed(volumeMsgId: Long? = null) {
        OrphanGuard.requirePhysicalPurgeAllowed(
            catalog = catalog,
            config = syncConfig,
            volumeMsgId = volumeMsgId,
            remote = remote,
        )
    }

    fun requestPhysicalPurge(volumeMsgId: Long? = null): Nothing {
        requirePhysicalPurgeAllowed(volumeMsgId)
        throw VaultError(
            "purge_unsupported",
            "Exclusão física permanece desabilitada neste perfil.",
        )
    }

    fun prepareAutoRetention(): Nothing? {
        if (!isAutoRetentionAllowed) return null
        return null
    }
}

private fun randomFacadeHexId(): String {
    val bytes = ByteArray(16)
    FACADE_UUID_GEN.nextBytes(bytes)
    return bytesToHex(bytes)
}
