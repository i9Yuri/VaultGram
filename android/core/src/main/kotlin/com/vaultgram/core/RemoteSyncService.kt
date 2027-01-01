package com.vaultgram.core

import com.vaultgram.core.db.VaultSqlDatabase
import com.vaultgram.core.transport.MessageRef
import com.vaultgram.core.transport.RemoteDocument
import com.vaultgram.core.transport.TransferControl
import com.vaultgram.core.transport.VaultTransport
import java.io.InputStream
import java.security.SecureRandom
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

const val DEFAULT_SETTLE_NS: Long = 120L * 1_000_000_000L

private val REMOTE_UUID_GENERATOR = SecureRandom()

data class VaultSyncConfig(
    val chatId: Long,
    val namespace: String,
    val environment: String = "simulation",
    val protocolVersion: Int = STORAGE_PROTOCOL_VERSION,
) {
    val identity: StorageIdentity = StorageIdentity(
        environment = environment,
        chatId = chatId,
        namespace = namespace,
        protocolVersion = protocolVersion,
    )
}

/**
 * Serviço de sincronização remota Sync v2 sobre `CatalogStore` e `VaultTransport`.
 * Implementa barreira v1→v2, outbox com protocolo estrito `send:` / `flight:` / `find(VG1)`,
 * `pullV2` repetível/incremental (ponto A2) e checkpoints verificados em `T_settle`.
 */
class RemoteSyncService(
    val catalog: CatalogStore,
    val transport: VaultTransport,
    val config: VaultSyncConfig,
    private val clockNs: () -> Long = { System.currentTimeMillis() * 1_000_000L },
    private val settleNs: Long = DEFAULT_SETTLE_NS,
    private val idGenerator: () -> String = ::randomHexId,
) {
    private val lock = ReentrantLock()

    internal val clockNsProvider: () -> Long
        get() = clockNs

    private fun nowSeconds(): Double = clockNs().toDouble() / 1_000_000_000.0

    internal fun blockedUntilSeconds(tx: VaultSqlDatabase): Double {
        val raw = tx.queryOne("SELECT value FROM meta WHERE key = 'flood_until'") { it.getString(0) }
        return raw?.toDoubleOrNull() ?: 0.0
    }

    internal fun <T> call(block: () -> T): T {
        val until = catalog.transaction { tx -> blockedUntilSeconds(tx) }
        val remaining = until - nowSeconds()
        if (remaining > 0.0) {
            throw VaultError(
                "flood_wait",
                "Aguarde a liberação do transporte.",
                retryAfter = remaining,
            )
        }
        try {
            return block()
        } catch (error: VaultError) {
            if (error.code == "flood_wait") {
                catalog.transaction { tx ->
                    val nextUntil = maxOf(
                        blockedUntilSeconds(tx),
                        nowSeconds() + (error.retryAfter ?: 60.0),
                    )
                    tx.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES('flood_until', ?)",
                        listOf(nextUntil.toString()),
                    )
                }
            }
            throw error
        }
    }

    fun check(doc: RemoteDocument, caption: String, size: Long): MessageRef {
        if (doc.ref.chatId != config.chatId ||
            doc.ref.messageId <= 0L ||
            doc.ref.uniqueId.isEmpty() ||
            doc.caption != caption ||
            doc.size != size
        ) {
            throw VaultError("remote_identity", "Identidade do documento remoto divergente.")
        }
        return doc.ref
    }

    fun find(caption: String, control: TransferControl = TransferControl()): RemoteDocument? {
        val uncertain = catalog.transaction { tx ->
            tx.queryOne("SELECT 1 FROM meta WHERE key = ? LIMIT 1", listOf("flight:$caption")) {
                it.getInt(0)
            } != null
        }
        control.checkCancelled()
        val doc: RemoteDocument? = try {
            call { transport.findDocument(caption) }
        } catch (exc: VaultError) {
            if (exc.code == "send_rejected") {
                catalog.transaction { tx ->
                    tx.execute("DELETE FROM meta WHERE key = ?", listOf("flight:$caption"))
                }
                return null
            }
            if (!uncertain || exc.code != "network") {
                throw exc
            }
            null
        }
        if (doc == null && uncertain) {
            throw VaultError("send_unconfirmed", "Aguardando confirmação remota do envio.")
        }
        return doc
    }

    internal fun publicationControl(caption: String, control: TransferControl): TransferControl {
        val key = parseCaption(caption)?.getStringOrNull("u") ?: ""
        return TransferControl(
            onProgress = control.onProgress,
            checkCancelled = control.checkCancelled,
            beforePublish = {
                control.checkCancelled()
                catalog.transaction { tx ->
                    tx.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                        listOf("flight:$caption", key),
                    )
                }
            },
            onPublicationFailed = {
                catalog.transaction { tx ->
                    tx.execute("DELETE FROM meta WHERE key = ?", listOf("flight:$caption"))
                }
            },
            priority = control.priority,
        )
    }

    internal fun publishRaw(
        raw: ByteArray,
        caption: String,
        fileName: String,
        control: TransferControl = TransferControl(),
        flightValue: String? = null,
    ): MessageRef {
        if (raw.isEmpty() || raw.size > MAX_METADATA_BYTES) {
            throw VaultError("metadata_size", "Documento do catálogo excede o limite.")
        }
        val marker = "send:$caption"
        val existingMarker = catalog.transaction { tx ->
            val value = tx.queryOne("SELECT value FROM meta WHERE key = ?", listOf(marker)) {
                it.getString(0) ?: ""
            }
            if (value == null) {
                tx.execute("INSERT INTO meta(key, value) VALUES(?, '')", listOf(marker))
            }
            value
        }
        if (!existingMarker.isNullOrEmpty()) {
            return MessageRef.fromJson(CanonicalJson.decode(existingMarker), expectedChatId = config.chatId)
        }

        var found = if (existingMarker != null) find(caption, control) else null
        if (found == null) {
            control.checkCancelled()
            val flightVal = flightValue ?: parseCaption(caption)?.getStringOrNull("u") ?: ""
            catalog.transaction { tx ->
                tx.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                    listOf("flight:$caption", flightVal),
                )
            }
            found = try {
                val sendControl = publicationControl(caption, control)
                call {
                    transport.sendBytes(
                        fileName = fileName,
                        data = raw,
                        caption = caption,
                        control = sendControl,
                    )
                }
            } catch (exc: VaultError) {
                if (exc.code == "send_rejected") {
                    catalog.transaction { tx ->
                        tx.execute("DELETE FROM meta WHERE key = ?", listOf("flight:$caption"))
                    }
                    throw exc
                }
                throw VaultError("send_unconfirmed", "Aguardando confirmação remota do envio.")
            }
        }

        val ref = check(found, caption, raw.size.toLong())
        catalog.transaction { tx ->
            tx.execute(
                "UPDATE meta SET value = ? WHERE key = ?",
                listOf(CanonicalJson.encode(ref.toCanonicalJson()), marker),
            )
            tx.execute("DELETE FROM meta WHERE key = ?", listOf("flight:$caption"))
        }
        return ref
    }

    internal fun sendStream(
        fileName: String,
        content: () -> InputStream,
        size: Long,
        caption: String,
        control: TransferControl = TransferControl(),
    ): RemoteDocument = call {
        transport.sendDocument(
            fileName = fileName,
            content = content,
            size = size,
            caption = caption,
            control = publicationControl(caption, control),
        )
    }

    internal fun publishManifest(
        nodeId: String,
        manifest: JsonObject,
        control: TransferControl = TransferControl(),
    ): MessageRef {
        ManifestV1.validateJson(manifest, chatId = config.chatId)
        val raw = CanonicalJson.encodeBytes(manifest)
        val caption = manifestCaption(config.namespace, nodeId, sha256Hex(raw))
        return publishRaw(
            raw = raw,
            caption = caption,
            fileName = "manifest.$nodeId.json",
            control = control,
            flightValue = nodeId,
        )
    }

    fun isSyncV2Active(): Boolean = catalog.transaction { tx ->
        tx.queryOne("SELECT fence_message_id FROM sync_state WHERE id = 1") {
            it.getLongOrNull(0)
        } != null
    }

    private fun readRawMetadata(doc: RemoteDocument): ByteArray {
        if (doc.size !in 1L..MAX_METADATA_BYTES.toLong()) {
            throw VaultError("integrity", "Documento de catálogo fora dos limites.")
        }
        val raw = call {
            transport.downloadBytes(doc.ref, doc.caption, maxBytes = doc.size.toInt())
        }
        if (raw.size.toLong() != doc.size) {
            throw VaultError("integrity", "Tamanho do documento remoto divergente.")
        }
        return raw
    }

    private data class RemoteScan(
        val fences: List<Triple<RemoteDocument, SyncFence, ByteArray>>,
        val evDocs: List<RemoteDocument>,
        val ckptDocs: List<RemoteDocument>,
        val legacyDocs: List<Pair<RemoteDocument, JsonObject>>,
    )

    private fun scanRemoteV2(knownV1MsgIds: Set<Long>? = null): RemoteScan {
        val docs = call { transport.listDocuments() }
        val fences = ArrayList<Triple<RemoteDocument, SyncFence, ByteArray>>()
        val evDocs = ArrayList<RemoteDocument>()
        val ckptDocs = ArrayList<RemoteDocument>()
        val legacyDocs = ArrayList<Pair<RemoteDocument, JsonObject>>()

        for (doc in docs) {
            val cap = parseCaption(doc.caption) ?: continue
            if (doc.ref.chatId != config.chatId) continue
            if (cap.getStringOrNull("ns") != config.namespace) continue
            when (val kind = cap.getStringOrNull("t")) {
                "ev" -> evDocs.add(doc)
                "ckpt" -> ckptDocs.add(doc)
                "ops", "snapshot" -> {
                    if (kind == "ops" && (knownV1MsgIds == null || doc.ref.messageId !in knownV1MsgIds)) {
                        val raw = try {
                            readRawMetadata(doc)
                        } catch (_: VaultError) {
                            legacyDocs.add(doc to cap)
                            continue
                        }
                        val parsed = try {
                            CanonicalJson.decode(raw)
                        } catch (_: VaultError) {
                            legacyDocs.add(doc to cap)
                            continue
                        }
                        val v = parsed["v"]
                        if (v is JsonInt && v.value == SYNC_PROTOCOL_VERSION.toLong()) {
                            try {
                                val fence = decodeFence(raw, caption = doc.caption, expectedNs = config.namespace)
                                fences.add(Triple(doc, fence, raw))
                                continue
                            } catch (_: VaultError) {
                                // fallback para legacy
                            }
                        }
                    }
                    legacyDocs.add(doc to cap)
                }
            }
        }
        fences.sortBy { it.first.ref.messageId }
        return RemoteScan(fences = fences, evDocs = evDocs, ckptDocs = ckptDocs, legacyDocs = legacyDocs)
    }

    private fun buildGenesisFromDb(tx: VaultSqlDatabase): FoldState {
        val state = emptyGenesis(mode = "single", writer = null)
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
                rev = "",
                contentRev = "",
            )
        }
        return state
    }

    internal fun enqueueEventInTx(
        tx: VaultSqlDatabase,
        ops: List<JsonObject>,
        atNs: Long? = null,
    ): OutboxEntry {
        data class SyncMeta(val fenceMsg: Long?, val readOnlyReason: String?, val lastFolded: Long)

        val syncMeta = tx.queryOne(
            "SELECT fence_message_id, read_only_reason, last_folded_message_id FROM sync_state WHERE id = 1",
        ) { c ->
            SyncMeta(
                fenceMsg = c.getLongOrNull(0),
                readOnlyReason = c.getString(1),
                lastFolded = c.getLong(2),
            )
        } ?: throw VaultError("integrity", "Registro sync_state ausente.")

        val fenceMsg = syncMeta.fenceMsg
            ?: throw VaultError("invalid_state", "Sync v2 não está ativo neste catálogo.")
        if (syncMeta.readOnlyReason != null) {
            throw VaultError("read_only", "Catálogo em modo leitura: ${syncMeta.readOnlyReason}")
        }
        val opNames = ops.mapNotNull { (it["op"] as? JsonString)?.value }.toSet()
        if ("writer" in opNames && "mode" in opNames) {
            throw VaultError(
                "invalid_state",
                "Transição de writer deve ocorrer em evento separado antes de mode.",
            )
        }
        val deviceId = catalog.ensureDeviceIdInTx(tx)
        val (dseq, dprev) = catalog.nextLocalDseqInTx(tx)
        val base = maxOf(syncMeta.lastFolded, fenceMsg)
        val opId = idGenerator()
        val at = atNs ?: clockNs()
        val event = SyncEvent(
            v = SYNC_PROTOCOL_VERSION,
            t = "ev",
            ns = config.namespace,
            opId = opId,
            device = deviceId,
            dseq = dseq,
            dprev = dprev,
            base = base,
            at = at,
            ops = ops.map { it.deepCopy() },
        )
        val (raw, caption) = encodeEvent(event, chatId = config.chatId)
        return catalog.enqueueOutboxInTx(
            tx = tx,
            opId = opId,
            body = raw.toString(Charsets.UTF_8),
            caption = caption,
            expectedDseq = dseq,
            createdAtNs = at,
        )
    }

    internal fun reprojectLocal(): FoldState = catalog.transaction { tx ->
        data class SyncMeta(val fenceMsg: Long, val lastFolded: Long, val readOnlyReason: String?)

        val meta = tx.queryOne(
            "SELECT fence_message_id, last_folded_message_id, read_only_reason FROM sync_state WHERE id = 1",
        ) { c ->
            SyncMeta(
                fenceMsg = c.getLongOrNull(0) ?: 1L,
                lastFolded = c.getLong(1),
                readOnlyReason = c.getString(2),
            )
        } ?: SyncMeta(1L, 0L, null)

        val canonRaw = tx.queryOne("SELECT value FROM meta WHERE key = 'sync_v2_canonical'") { it.getString(0) }
        val canonical = if (canonRaw != null) {
            val state = foldStateFromCanonicalJson(
                CanonicalJson.decode(canonRaw),
                lastFoldedMessageId = meta.lastFolded,
            )
            hydrateHistoryAndQuarantine(tx, state, includeQuarantine = true)
            state.readOnlyReason = meta.readOnlyReason
            state
        } else {
            catalog.genesisFromDb()
        }

        val pending = tx.query(
            "SELECT * FROM sync_outbox WHERE state != 'confirmed' ORDER BY dseq",
            emptyList(),
            catalog::outboxEntryFromCursor,
        )
        val speculative = projectWithOutbox(
            canonical = canonical,
            outbox = pending,
            namespace = config.namespace,
            chatId = config.chatId,
            fenceMessageId = meta.fenceMsg,
        )
        catalog.materializeProjectionInTx(tx, canonical, speculative)
        speculative
    }

    private fun hydrateHistoryAndQuarantine(
        tx: VaultSqlDatabase,
        state: FoldState,
        maxEventMsgId: Long? = null,
        includeQuarantine: Boolean = false,
    ) {
        tx.query("SELECT device, label FROM sync_device") { c ->
            state.deviceLabels[c.getString(0)!!] = c.getString(1) ?: ""
        }
        val eventSql = if (maxEventMsgId != null) {
            "SELECT op_id, device, dseq FROM sync_event WHERE status = 'applied' AND message_id <= ? ORDER BY message_id"
        } else {
            "SELECT op_id, device, dseq FROM sync_event WHERE status = 'applied' ORDER BY message_id"
        }
        val eventArgs = if (maxEventMsgId != null) listOf(maxEventMsgId) else emptyList()
        tx.query(eventSql, eventArgs) { c ->
            val opId = c.getString(0)!!
            val device = c.getString(1)!!
            val dseq = c.getLong(2)
            state.deviceOpHistory[device to dseq] = opId
            state.consumedOpIds.add(opId)
        }
        if (includeQuarantine) {
            tx.query("SELECT * FROM sync_quarantine ORDER BY id") { c ->
                state.quarantine.add(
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
                    ),
                )
            }
        }
    }

    fun enqueueSyncEvent(ops: List<JsonObject>, atNs: Long? = null): OutboxEntry {
        val entry = catalog.transaction { tx ->
            enqueueEventInTx(tx, ops, atNs = atNs)
        }
        reprojectLocal()
        return entry
    }

    /**
     * Migra um catálogo v1 para sync v2 mantendo `mode='single'` padrão:
     * publica barreira `sync_v2_fence` (`t="ops"`, corpo `v=2`), enfileira `hello` e `writer`
     * em eventos separados, publica a outbox e executa `pullV2()`.
     */
    fun migrateToSyncV2(label: String = "Android"): SyncStateSummary = lock.withLock {
        catalog.transaction { tx ->
            catalog.requirePurgeIdleInTx(tx)
            val fenceMsg = tx.queryOne("SELECT fence_message_id FROM sync_state WHERE id = 1") {
                it.getLongOrNull(0)
            }
            if (fenceMsg != null) {
                throw VaultError("invalid_state", "Sync v2 já está ativo neste catálogo.")
            }
            val pendingV1 = tx.queryOne("SELECT 1 FROM journal WHERE remote_message_id IS NULL LIMIT 1") {
                it.getInt(0)
            }
            if (pendingV1 != null) {
                throw VaultError("sync_pending", "Sincronize as alterações v1 pendentes antes de migrar.")
            }
        }

        val (genesis, fence, deviceId) = catalog.transaction { tx ->
            val gen = buildGenesisFromDb(tx)
            val genHash = gen.stateHash()
            val head = tx.queryOne("SELECT seq, token FROM journal ORDER BY seq DESC LIMIT 1") { c ->
                (c.getLong(0) + 1L) to (c.getString(1) ?: "")
            } ?: (1L to "")
            val devId = catalog.ensureDeviceIdInTx(tx)
            val f = SyncFence(
                v = SYNC_PROTOCOL_VERSION,
                seq = head.first,
                prev = head.second,
                token = idGenerator(),
                op = "sync_v2_fence",
                device = devId,
                genesisHash = genHash,
            )
            Triple(gen, f, devId)
        }

        val (rawFence, capFence) = encodeFence(fence, config.namespace)
        val ref = publishRaw(rawFence, capFence, "fence.${fence.seq}.json")
        val fenceMsg = ref.messageId
        val genesisJson = CanonicalJson.encode(genesis.toCanonicalJson())

        catalog.transaction { tx ->
            tx.execute(
                "UPDATE sync_state SET " +
                    "mode = 'single', writer_device = NULL, fence_message_id = ?, fence_seq = ?, " +
                    "genesis_hash = ?, watermark_message_id = MAX(watermark_message_id, ?), " +
                    "last_folded_message_id = ?, stable_horizon_message_id = 0, " +
                    "stable_horizon_at_ns = NULL, read_only_reason = NULL WHERE id = 1",
                listOf(fenceMsg, fence.seq, fence.genesisHash, fenceMsg, fenceMsg),
            )
            tx.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('sync_v2_genesis', ?)",
                listOf(genesisJson),
            )
            tx.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('sync_v2_canonical', ?)",
                listOf(genesisJson),
            )
            // §10.1: hello e writer em eventos separados, mantendo mode='single'.
            enqueueEventInTx(
                tx,
                listOf(JsonObject(mapOf("op" to JsonString("hello"), "label" to JsonString(label)))),
            )
            enqueueEventInTx(
                tx,
                listOf(JsonObject(mapOf("op" to JsonString("writer"), "device" to JsonString(deviceId)))),
            )
        }
        publishOutboxInternal()
        pullV2Internal()
        catalog.syncState()
    }

    fun publishOutbox(): Int = lock.withLock { publishOutboxInternal() }

    private fun publishOutboxInternal(): Int {
        catalog.transaction { tx ->
            val readOnly = tx.queryOne("SELECT read_only_reason FROM sync_state WHERE id = 1") {
                it.getString(0)
            }
            if (readOnly != null) {
                throw VaultError("read_only", "Catálogo em modo leitura: $readOnly")
            }
        }
        var published = 0
        while (true) {
            val next = catalog.transaction { tx ->
                val row = tx.queryOne(
                    "SELECT * FROM sync_outbox WHERE state != 'confirmed' ORDER BY dseq LIMIT 1",
                    emptyList(),
                    catalog::outboxEntryFromCursor,
                ) ?: return@transaction null
                tx.execute("UPDATE sync_outbox SET state = 'in_flight' WHERE dseq = ?", listOf(row.dseq))
                row
            } ?: return published

            val ref = try {
                publishRaw(
                    raw = next.body.toByteArray(Charsets.UTF_8),
                    caption = next.caption,
                    fileName = "ev.${next.opId}.json",
                    flightValue = next.opId,
                )
            } catch (exc: VaultError) {
                catalog.transaction { tx ->
                    val nextState = when (exc.code) {
                        "send_unconfirmed" -> "uncertain"
                        "send_rejected" -> "pending"
                        else -> "pending"
                    }
                    tx.execute(
                        "UPDATE sync_outbox SET state = ? WHERE dseq = ?",
                        listOf(nextState, next.dseq),
                    )
                }
                throw exc
            }

            catalog.transaction { tx ->
                tx.execute(
                    "UPDATE sync_outbox SET state = 'confirmed', message_id = ? WHERE dseq = ?",
                    listOf(ref.messageId, next.dseq),
                )
            }
            published++
        }
    }

    fun pullV2(): Int = lock.withLock { pullV2Internal() }

    private fun pullV2Internal(): Int {
        val scan = scanRemoteV2()

        data class LocalSyncSnapshot(
            val fenceMsg: Long?,
            val fenceSeq: Long?,
            val genesisHash: String?,
            val prevLastFolded: Long,
            val prevScanRaw: String?,
            val hasQuarantinePrev: Boolean,
            val hasPendingOutbox: Boolean,
            val existingEvents: Map<Long, RawConfirmedEvent>,
        )

        val local = catalog.transaction { tx ->
            var fenceMsg: Long? = null
            var fenceSeq: Long? = null
            var genHash: String? = null
            var prevLastFolded = 0L
            tx.queryOne(
                "SELECT fence_message_id, fence_seq, genesis_hash, last_folded_message_id FROM sync_state WHERE id = 1",
            ) { c ->
                fenceMsg = c.getLongOrNull(0)
                fenceSeq = c.getLongOrNull(1)
                genHash = c.getString(2)
                prevLastFolded = c.getLong(3)
            }
            val prevScan = tx.queryOne("SELECT value FROM meta WHERE key = 'sync_v2_scan_digest'") {
                it.getString(0)
            }
            val hasQuar = tx.queryOne("SELECT 1 FROM sync_quarantine LIMIT 1") { it.getInt(0) } != null
            val hasPending = tx.queryOne("SELECT 1 FROM sync_outbox WHERE state != 'confirmed' LIMIT 1") {
                it.getInt(0)
            } != null
            val events = LinkedHashMap<Long, RawConfirmedEvent>()
            tx.query("SELECT message_id, caption, body FROM sync_event") { c ->
                val mid = c.getLong(0)
                events[mid] = RawConfirmedEvent(
                    messageId = mid,
                    caption = c.getString(1)!!,
                    body = c.getString(2)!!,
                )
            }
            LocalSyncSnapshot(
                fenceMsg = fenceMsg,
                fenceSeq = fenceSeq,
                genesisHash = genHash,
                prevLastFolded = prevLastFolded,
                prevScanRaw = prevScan,
                hasQuarantinePrev = hasQuar,
                hasPendingOutbox = hasPending,
                existingEvents = events,
            )
        }

        val extraQuarantine = ArrayList<QuarantineRecord>()
        var localFenceMsg = local.fenceMsg
        var localFenceSeq = local.fenceSeq
        var localGenesisHash = local.genesisHash
        var prevLastFolded = local.prevLastFolded
        var fenceChanged = false

        val fenceMsg: Long
        val fenceSeq: Long
        if (scan.fences.isNotEmpty()) {
            val (primaryDoc, primaryFence, _) = scan.fences[0]
            fenceMsg = primaryDoc.ref.messageId
            fenceSeq = primaryFence.seq
            val fenceHash = primaryFence.genesisHash
            fenceChanged = localFenceMsg != null && localFenceMsg != fenceMsg
            for ((extraDoc, _, extraRaw) in scan.fences.drop(1)) {
                extraQuarantine.add(
                    QuarantineRecord(
                        messageId = extraDoc.ref.messageId,
                        device = null,
                        dseq = null,
                        opId = null,
                        reason = "fence_conflict",
                        detail = "primary_fence=$fenceMsg",
                        body = extraRaw.toString(Charsets.UTF_8),
                        caption = extraDoc.caption,
                        recordedAtNs = 0L,
                    ),
                )
            }
            if (localFenceMsg == null || fenceChanged) {
                if (localFenceMsg == null || localGenesisHash != fenceHash) {
                    catalog.transaction { tx ->
                        val genesis = buildGenesisFromDb(tx)
                        val computedHash = genesis.stateHash()
                        if (computedHash != fenceHash) {
                            throw VaultError("integrity", "Hash de gênese local diverge da barreira remota.")
                        }
                        tx.execute(
                            "INSERT OR REPLACE INTO meta(key, value) VALUES('sync_v2_genesis', ?)",
                            listOf(CanonicalJson.encode(genesis.toCanonicalJson())),
                        )
                    }
                }
                catalog.transaction { tx ->
                    tx.execute(
                        "UPDATE sync_state SET " +
                            "mode = 'single', writer_device = NULL, fence_message_id = ?, fence_seq = ?, " +
                            "genesis_hash = ?, watermark_message_id = MAX(watermark_message_id, ?), " +
                            "last_folded_message_id = ? WHERE id = 1",
                        listOf(fenceMsg, fenceSeq, fenceHash, fenceMsg, fenceMsg),
                    )
                }
                localFenceMsg = fenceMsg
                localFenceSeq = fenceSeq
                localGenesisHash = fenceHash
                prevLastFolded = fenceMsg
            }
        } else if (localFenceMsg == null) {
            throw VaultError("invalid_state", "Nenhuma barreira sync v2 encontrada.")
        } else {
            fenceMsg = localFenceMsg
            fenceSeq = localFenceSeq ?: 1L
        }

        // Documentos v1 após a barreira vão para quarentena (não mutam o catálogo v2).
        for ((doc, cap) in scan.legacyDocs) {
            val seqVal = cap.getStringOrNull("u")?.substringBefore('-')?.toLongOrNull()
            if (doc.ref.messageId > fenceMsg || (seqVal != null && seqVal >= fenceSeq)) {
                val bodyText = try {
                    readRawMetadata(doc).toString(Charsets.UTF_8)
                } catch (_: VaultError) {
                    ""
                }
                extraQuarantine.add(
                    QuarantineRecord(
                        messageId = doc.ref.messageId,
                        device = null,
                        dseq = null,
                        opId = null,
                        reason = "legacy_after_fence",
                        detail = "seq=$seqVal",
                        body = bodyText,
                        caption = doc.caption,
                        recordedAtNs = 0L,
                    ),
                )
            }
        }

        // Baixa eventos remotos ainda não vistos localmente
        var newEventsCount = 0
        var lateArrival = false
        val allEvents = LinkedHashMap<Long, RawConfirmedEvent>(local.existingEvents)
        for (doc in scan.evDocs) {
            val mid = doc.ref.messageId
            if (mid <= fenceMsg) continue
            if (mid in allEvents) continue
            val rawBody = readRawMetadata(doc)
            allEvents[mid] = RawConfirmedEvent(messageId = mid, caption = doc.caption, body = rawBody)
            newEventsCount++
            if (mid <= prevLastFolded) {
                lateArrival = true
            }
        }

        // Carrega gênese v1->v2
        val genesisState = catalog.transaction { tx ->
            val genRaw = tx.queryOne("SELECT value FROM meta WHERE key = 'sync_v2_genesis'") { it.getString(0) }
            val state = if (genRaw != null) {
                foldStateFromCanonicalJson(CanonicalJson.decode(genRaw), lastFoldedMessageId = fenceMsg)
            } else {
                emptyGenesis(mode = "single", writer = null)
            }
            state.lastFoldedMessageId = maxOf(state.lastFoldedMessageId, fenceMsg)
            state
        }

        // Valida checkpoints remotos (§9)
        data class ValidCkpt(val ckpt: SyncCheckpoint, val msgId: Long, val stateJson: String)
        data class AcceptedCkpt(
            val ckpt: SyncCheckpoint,
            val msgId: Long,
            val stateJson: String,
            val checkFold: FoldState?,
            val eventsUpTo: List<RawConfirmedEvent>,
        )

        var hasCheckpointMismatch = false
        val validCkpts = ArrayList<ValidCkpt>()
        for (doc in scan.ckptDocs) {
            if (doc.ref.messageId <= fenceMsg) continue
            try {
                val rawCkpt = readRawMetadata(doc)
                val ckpt = decodeCheckpoint(rawCkpt, caption = doc.caption, expectedNs = config.namespace)
                if (ckpt.fence != fenceMsg) {
                    throw VaultError("checkpoint_mismatch", "Fence do checkpoint divergente.")
                }
                validCkpts.add(ValidCkpt(ckpt, doc.ref.messageId, CanonicalJson.encode(ckpt.state)))
            } catch (_: VaultError) {
                hasCheckpointMismatch = true
            }
        }
        validCkpts.sortByDescending { it.ckpt.upto }

        var acceptedCkpt: AcceptedCkpt? = null
        val sortedAllEvents = allEvents.entries.sortedBy { it.key }
        for (candidate in validCkpts) {
            val eventsUpTo = sortedAllEvents
                .filter { (mid, _) -> mid > fenceMsg && mid <= candidate.ckpt.upto }
                .map { it.value }
            var checkFold: FoldState? = null
            if (eventsUpTo.isNotEmpty()) {
                checkFold = foldEvents(
                    events = eventsUpTo,
                    namespace = config.namespace,
                    chatId = config.chatId,
                    fenceMessageId = fenceMsg,
                    genesis = genesisState,
                )
                if (checkFold.stateHash() != candidate.ckpt.stateHash) {
                    hasCheckpointMismatch = true
                    continue
                }
            }
            acceptedCkpt = AcceptedCkpt(candidate.ckpt, candidate.msgId, candidate.stateJson, checkFold, eventsUpTo)
            break
        }

        // Seleciona base de dobra e eventos a aplicar (ponto A2: preserva histórico completo para forks)
        val baseState: FoldState
        val foldedInput: List<RawConfirmedEvent>
        if (acceptedCkpt != null) {
            val stateFromCkpt = foldStateFromCheckpoint(acceptedCkpt.ckpt)
            catalog.transaction { tx ->
                hydrateHistoryAndQuarantine(tx, stateFromCkpt, maxEventMsgId = acceptedCkpt.ckpt.upto)
            }
            acceptedCkpt.checkFold?.let { cf ->
                stateFromCkpt.consumedOpIds.addAll(cf.consumedOpIds)
                stateFromCkpt.deviceOpHistory.putAll(cf.deviceOpHistory)
                stateFromCkpt.deviceLabels.putAll(cf.deviceLabels)
                stateFromCkpt.quarantine.addAll(cf.quarantine)
                if (stateFromCkpt.readOnlyReason == null) {
                    stateFromCkpt.readOnlyReason = cf.readOnlyReason
                }
            }
            baseState = stateFromCkpt
            foldedInput = sortedAllEvents.filter { (mid, _) -> mid > acceptedCkpt.ckpt.upto }.map { it.value }
        } else if (
            !fenceChanged &&
            !lateArrival &&
            prevLastFolded > fenceMsg &&
            !local.hasPendingOutbox &&
            !local.hasQuarantinePrev
        ) {
            val incremental = catalog.transaction { tx ->
                val canonRaw = tx.queryOne("SELECT value FROM meta WHERE key = 'sync_v2_canonical'") {
                    it.getString(0)
                } ?: return@transaction null
                val state = foldStateFromCanonicalJson(
                    CanonicalJson.decode(canonRaw),
                    lastFoldedMessageId = prevLastFolded,
                )
                hydrateHistoryAndQuarantine(tx, state)
                state
            }
            if (incremental != null) {
                baseState = incremental
                foldedInput = sortedAllEvents.filter { (mid, _) -> mid > prevLastFolded }.map { it.value }
            } else {
                baseState = genesisState
                foldedInput = sortedAllEvents.filter { (mid, _) -> mid > fenceMsg }.map { it.value }
            }
        } else {
            baseState = genesisState
            foldedInput = sortedAllEvents.filter { (mid, _) -> mid > fenceMsg }.map { it.value }
        }

        val canonical = foldEvents(
            events = foldedInput,
            namespace = config.namespace,
            chatId = config.chatId,
            fenceMessageId = fenceMsg,
            genesis = baseState,
        )
        canonical.lastFoldedMessageId = maxOf(canonical.lastFoldedMessageId, fenceMsg)
        if (extraQuarantine.isNotEmpty()) {
            canonical.quarantine.addAll(extraQuarantine)
        }

        val remoteOpMsgs = HashMap<String, Long>()
        for ((mid, ev) in sortedAllEvents) {
            val parsed = try {
                CanonicalJson.decode(ev.body)
            } catch (_: VaultError) {
                continue
            }
            val oid = (parsed["op_id"] as? JsonString)?.value ?: continue
            remoteOpMsgs.putIfAbsent(oid, mid)
        }

        // Horizonte estável T_settle (§8.5)
        val nowNs = clockNs()
        val horizon = canonical.lastFoldedMessageId
        val clean = horizon > fenceMsg &&
            !lateArrival &&
            !hasCheckpointMismatch &&
            canonical.quarantine.isEmpty() &&
            canonical.readOnlyReason == null &&
            canonical.devices.values.all { it.status == "active" || it.status == "retired" }

        var scanDigestPayload: String? = null
        var stableMsg = 0L
        var stableAt: Long? = null
        if (clean) {
            val idsArray = JsonArray(
                sortedAllEvents.filter { (mid, _) -> mid in (fenceMsg + 1L)..horizon }.map { JsonInt(it.key) },
            )
            val digest = sha256Hex(
                CanonicalJson.encodeBytes(JsonObject(mapOf("ids" to idsArray))),
            )
            val prevScan = local.prevScanRaw?.let { raw ->
                try {
                    CanonicalJson.decode(raw)
                } catch (_: VaultError) {
                    null
                }
            }
            if (prevScan != null &&
                prevScan.getLongOrNull("upto") == horizon &&
                prevScan.getStringOrNull("digest") == digest &&
                prevScan.getLongOrNull("at_ns") != null
            ) {
                val firstAt = prevScan.requireLong("at_ns")
                scanDigestPayload = CanonicalJson.encode(
                    JsonObject(
                        mapOf(
                            "at_ns" to JsonInt(firstAt),
                            "digest" to JsonString(digest),
                            "upto" to JsonInt(horizon),
                        ),
                    ),
                )
                if (nowNs - firstAt >= settleNs) {
                    stableMsg = horizon
                    stableAt = nowNs
                }
            } else {
                scanDigestPayload = CanonicalJson.encode(
                    JsonObject(
                        mapOf(
                            "at_ns" to JsonInt(nowNs),
                            "digest" to JsonString(digest),
                            "upto" to JsonInt(horizon),
                        ),
                    ),
                )
            }
        }

        val canonicalJson = CanonicalJson.encode(canonical.toCanonicalJson())
        catalog.transaction { tx ->
            if (acceptedCkpt != null) {
                tx.execute(
                    "INSERT OR REPLACE INTO sync_checkpoint(" +
                        "upto, op_id, device, fence, state_hash, state_json, remote_message_id" +
                        ") VALUES(?, ?, ?, ?, ?, ?, ?)",
                    listOf(
                        acceptedCkpt.ckpt.upto,
                        acceptedCkpt.ckpt.opId,
                        acceptedCkpt.ckpt.device,
                        acceptedCkpt.ckpt.fence,
                        acceptedCkpt.ckpt.stateHash,
                        acceptedCkpt.stateJson,
                        acceptedCkpt.msgId,
                    ),
                )
                if (acceptedCkpt.checkFold != null && acceptedCkpt.eventsUpTo.isNotEmpty()) {
                    catalog.recordConfirmedEventsInTx(tx, acceptedCkpt.eventsUpTo, acceptedCkpt.checkFold)
                }
            }
            catalog.recordConfirmedEventsInTx(tx, foldedInput, canonical)

            // Reconcilia outbox antes de materializar projeção especulativa
            val unconfirmed = tx.query(
                "SELECT * FROM sync_outbox WHERE state != 'confirmed' ORDER BY dseq",
                emptyList(),
                catalog::outboxEntryFromCursor,
            )
            for (row in unconfirmed) {
                if (row.opId in canonical.consumedOpIds || row.opId in remoteOpMsgs) {
                    val mid = remoteOpMsgs[row.opId]
                    if (mid != null) {
                        tx.execute(
                            "UPDATE sync_outbox SET state = 'confirmed', message_id = ? WHERE dseq = ?",
                            listOf(mid, row.dseq),
                        )
                        tx.execute("DELETE FROM meta WHERE key = ?", listOf("flight:${row.caption}"))
                    }
                }
            }

            val pending = tx.query(
                "SELECT * FROM sync_outbox WHERE state != 'confirmed' ORDER BY dseq",
                emptyList(),
                catalog::outboxEntryFromCursor,
            )
            val speculative = projectWithOutbox(
                canonical = canonical,
                outbox = pending,
                namespace = config.namespace,
                chatId = config.chatId,
                fenceMessageId = fenceMsg,
            )
            catalog.materializeProjectionInTx(tx, canonical, speculative)
            tx.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('sync_v2_canonical', ?)",
                listOf(canonicalJson),
            )
            if (scanDigestPayload != null) {
                tx.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('sync_v2_scan_digest', ?)",
                    listOf(scanDigestPayload),
                )
            } else {
                tx.execute("DELETE FROM meta WHERE key = 'sync_v2_scan_digest'")
            }
            tx.execute(
                "UPDATE sync_state SET stable_horizon_message_id = ?, stable_horizon_at_ns = ? WHERE id = 1",
                listOf(stableMsg, stableAt),
            )
        }
        return newEventsCount
    }

    fun publishCheckpointV2(): MessageRef = lock.withLock {
        data class CkptInputs(
            val fenceMsg: Long,
            val stable: Long,
            val stateObj: JsonObject,
            val deviceId: String,
        )

        val inputs = catalog.transaction { tx ->
            data class SyncRow(
                val fenceMsg: Long?,
                val stable: Long,
                val lastFolded: Long,
                val readOnlyReason: String?,
            )

            val row = tx.queryOne(
                "SELECT fence_message_id, stable_horizon_message_id, last_folded_message_id, read_only_reason " +
                    "FROM sync_state WHERE id = 1",
            ) { c ->
                SyncRow(
                    fenceMsg = c.getLongOrNull(0),
                    stable = c.getLong(1),
                    lastFolded = c.getLong(2),
                    readOnlyReason = c.getString(3),
                )
            } ?: throw VaultError("integrity", "Registro sync_state ausente.")

            val fenceMsg = row.fenceMsg
                ?: throw VaultError("invalid_state", "Sync v2 não está ativo neste catálogo.")
            if (row.readOnlyReason != null) {
                throw VaultError("read_only", "Catálogo em modo leitura: ${row.readOnlyReason}")
            }
            if (row.stable <= fenceMsg || row.stable != row.lastFolded) {
                throw VaultError(
                    "unstable_horizon",
                    "Horizonte ainda não atingiu estabilidade (T_settle) para checkpoint.",
                )
            }
            if (tx.queryOne("SELECT 1 FROM sync_quarantine LIMIT 1") { it.getInt(0) } != null) {
                throw VaultError("unstable_horizon", "Há itens em quarentena bloqueando checkpoint.")
            }
            if (tx.queryOne(
                    "SELECT 1 FROM sync_device WHERE status IN ('quarantined', 'forked') LIMIT 1",
                ) { it.getInt(0) } != null
            ) {
                throw VaultError("unstable_horizon", "Há dispositivo em fork ou quarentena.")
            }
            val canonRaw = tx.queryOne("SELECT value FROM meta WHERE key = 'sync_v2_canonical'") {
                it.getString(0)
            } ?: throw VaultError("invalid_state", "Estado canônico indisponível.")
            val deviceId = catalog.ensureDeviceIdInTx(tx)
            CkptInputs(
                fenceMsg = fenceMsg,
                stable = row.stable,
                stateObj = CanonicalJson.decode(canonRaw),
                deviceId = deviceId,
            )
        }

        val canonical = foldStateFromCanonicalJson(inputs.stateObj, lastFoldedMessageId = inputs.stable)
        val ckpt = SyncCheckpoint(
            v = SYNC_PROTOCOL_VERSION,
            t = "ckpt",
            ns = config.namespace,
            opId = idGenerator(),
            device = inputs.deviceId,
            upto = inputs.stable,
            fence = inputs.fenceMsg,
            state = canonical.toCanonicalJson(),
            stateHash = canonical.stateHash(),
        )
        val (rawCkpt, capCkpt) = encodeCheckpoint(ckpt)
        val ref = publishRaw(
            raw = rawCkpt,
            caption = capCkpt,
            fileName = "ckpt.${ckpt.upto}.${ckpt.opId}.json",
            flightValue = ckpt.opId,
        )
        catalog.saveCheckpoint(
            SyncCheckpointRow(
                upto = ckpt.upto,
                opId = ckpt.opId,
                device = ckpt.device,
                fence = ckpt.fence,
                stateHash = ckpt.stateHash,
                stateJson = CanonicalJson.encode(ckpt.state),
                remoteMessageId = ref.messageId,
            ),
        )
        ref
    }

    fun reconcile(): Int = lock.withLock {
        if (isSyncV2Active()) {
            return@withLock pullV2Internal()
        }
        val knownV1MsgIds = catalog.transaction { tx ->
            tx.query("SELECT remote_message_id FROM journal WHERE remote_message_id IS NOT NULL") {
                it.getLong(0)
            }.toSet()
        }
        val scan = scanRemoteV2(knownV1MsgIds = knownV1MsgIds)
        if (scan.fences.isNotEmpty()) {
            pullV2Internal()
        } else {
            0
        }
    }
}

private fun randomHexId(): String {
    val bytes = ByteArray(16)
    REMOTE_UUID_GENERATOR.nextBytes(bytes)
    return bytesToHex(bytes)
}
