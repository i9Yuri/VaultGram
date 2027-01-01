package com.vaultgram.core

import com.vaultgram.core.db.VaultSqlDatabase
import com.vaultgram.core.transport.MessageRef
import java.util.TreeSet

data class PurgeBlocker(
    val code: String,
    val nodeId: String? = null,
    val messageId: Long? = null,
)

data class PurgeVolume(
    val ref: MessageRef,
    val caption: String,
    val size: Long,
    val sha256: String,
)

data class OrphanVolume(
    val messageId: Long?,
    val ref: MessageRef?,
    val size: Long?,
    val nodeIds: List<String>,
    val reason: String,
    val proof: PurgeVolume? = null,
    val index: Int? = null,
)

data class OrphanGroup(
    val volumes: List<OrphanVolume> = emptyList(),
) {
    val logicalSize: Long
        get() = volumes.filter { it.messageId != null }.sumOf { it.size ?: 0L }
}

data class OrphanPlan(
    val chatId: Long,
    val namespace: String,
    val used: OrphanGroup,
    val recoverable: OrphanGroup,
    val discardable: OrphanGroup,
    val uncertain: OrphanGroup,
    val issues: List<PurgeBlocker>,
)

/**
 * Inventário somente leitura de órfãos e travas D1–D7 para exclusão física / GC / retenção.
 * Reconhece legendas `ev` e `ckpt` (ponto A11) e contabiliza todas as referências compartilhadas v2.
 */
object OrphanGuard {
    private val ACTIVE_TRANSFER_STATES = setOf("queued", "running", "paused", "retry")
    private val V2_META_KINDS = setOf("ev", "ckpt")
    private val KNOWN_META_KINDS = setOf("manifest", "ops", "snapshot", "storage", "ev", "ckpt")
    private val SYNC_V2_CLAIM_SOURCES = setOf("sync_outbox", "sync_quarantine", "sync_checkpoint", "sync_event")

    private data class IdentityKey(val ref: MessageRef, val size: Long, val sha256: String?)

    private class Evidence {
        val identities = HashSet<IdentityKey>()
        val owners = HashSet<String>()
        val checkpoints = ArrayList<Pair<String, Int>>()
        val claims = HashSet<String>()

        fun add(ref: MessageRef, size: Long, sha256: String?, owner: String, source: String) {
            identities.add(IdentityKey(ref, size, sha256))
            owners.add(owner)
            claims.add(source)
        }
    }

    /** Perfis TDLib reais (`test` e `production`) permitem apenas inventário somente leitura (D1–D7). */
    fun isReadOnlyInventoryProfile(environment: String): Boolean =
        environment == "test" || environment == "production"

    /** Retenção automática permanece desabilitada com sync v2 ativo ou qualquer estado incerto. */
    fun isAutoRetentionAllowed(catalog: CatalogStore): Boolean = catalog.transaction { tx ->
        val tables = existingTables(tx)
        if ("sync_state" !in tables) return@transaction true
        val row = tx.queryOne(
            "SELECT fence_message_id, mode, read_only_reason FROM sync_state WHERE id = 1",
        ) { c ->
            Triple(c.getLongOrNull(0), c.getString(1), c.getString(2))
        }
        if (row != null && (row.first != null || row.second == "multi" || row.third != null)) {
            return@transaction false
        }
        for (table in listOf("sync_outbox", "sync_quarantine", "sync_checkpoint", "sync_event", "sync_tombstone")) {
            if (table in tables && tx.queryOne("SELECT 1 FROM $table LIMIT 1") { it.getInt(0) } != null) {
                return@transaction false
            }
        }
        if ("sync_device" in tables &&
            tx.queryOne("SELECT 1 FROM sync_device WHERE status IN ('quarantined', 'forked') LIMIT 1") {
                it.getInt(0)
            } != null
        ) {
            return@transaction false
        }
        true
    }

    /**
     * Trava única D1–D7 antes de qualquer exclusão física ou GC real.
     * Sempre falha em perfis TDLib reais, quando sync v2 estiver ativo ou houver blockers.
     */
    fun requirePhysicalPurgeAllowed(
        catalog: CatalogStore,
        config: VaultSyncConfig,
        volumeMsgId: Long? = null,
        remote: RemoteSyncService? = null,
    ) {
        if (isReadOnlyInventoryProfile(config.environment)) {
            throw VaultError(
                "purge_unsupported",
                "Exclusão física desabilitada em perfil TDLib real (inventário somente leitura).",
            )
        }
        if (volumeMsgId != null) {
            val blockers = evaluateV2GcBlockers(catalog, config, volumeMsgId, remote = remote)
            if (blockers.isNotEmpty()) {
                throw VaultError(
                    "purge_blocked",
                    "Exclusão física bloqueada pelas travas D1–D7: ${blockers.joinToString(",")}.",
                )
            }
        } else {
            val plan = planOrphans(catalog, config)
            val blockingIssue = plan.issues.firstOrNull {
                it.code == "sync_v2_gc_disabled" || it.code == "sync_v2_uncertain"
            }
            if (blockingIssue != null) {
                throw VaultError(
                    "purge_unsupported",
                    "Exclusão física bloqueada: ${blockingIssue.code}.",
                )
            }
        }
    }

    fun planOrphans(
        catalog: CatalogStore,
        config: VaultSyncConfig,
        excludeJob: Long? = null,
    ): OrphanPlan = catalog.transaction { tx ->
        CatalogStore.checkStorageIdentity(tx, config.identity, allowUnbound = false)
        val issues = HashSet<PurgeBlocker>()
        val inventory = HashMap<Long, Evidence>()
        val tables = existingTables(tx)

        data class NodeRow(
            val id: String,
            val kind: String,
            val state: String,
            val size: Long?,
            val sha256: String?,
            val manifest: String?,
            val trashedAt: Long?,
            val integrity: String?,
        )

        val nodes = LinkedHashMap<String, NodeRow>()
        tx.query("SELECT id, kind, state, size, sha256, manifest, trashed_at, integrity FROM node") { c ->
            NodeRow(
                id = c.getString("id")!!,
                kind = c.getString("kind")!!,
                state = c.getString("state")!!,
                size = c.getLongOrNull("size"),
                sha256 = c.getString("sha256"),
                manifest = c.getString("manifest"),
                trashedAt = c.getLongOrNull("trashed_at"),
                integrity = c.getString("integrity"),
            )
        }.forEach { nodes[it.id] = it }

        for (node in nodes.values) {
            if (node.kind == "file") {
                if (node.manifest == null && node.state == "uploading") continue
                claimNodeManifest(
                    rawManifest = node.manifest,
                    expectedId = node.id,
                    expectedSize = node.size,
                    expectedSha = node.sha256,
                    integrity = node.integrity,
                    source = "catalog",
                    chatId = config.chatId,
                    inventory = inventory,
                    issues = issues,
                )
            }
        }

        val (protected, uncertain, published) = collectPublicationClaims(
            tx = tx,
            config = config,
            nodeKinds = nodes.mapValues { it.value.kind },
            issues = issues,
        )

        if ("journal" in tables) {
            collectJournalClaims(tx, config.chatId, inventory, issues)
        }
        if ("purge_job" in tables && "purge_volume" in tables) {
            collectPurgeClaims(tx, config, inventory, issues, excludeJob = excludeJob)
        }
        collectSyncV2Claims(tx, tables, config, inventory, protected, issues)

        data class TransferRow(
            val nodeId: String,
            val direction: String,
            val state: String,
            val volumeSize: Long,
            val checkpoint: Long,
            val bytesDone: Long,
            val command: String?,
            val error: String?,
        )

        val transfers = HashMap<String, MutableList<TransferRow>>()
        tx.query(
            "SELECT node_id, direction, state, volume_size, checkpoint, bytes_done, command, error " +
                "FROM transfer ORDER BY id",
        ) { c ->
            TransferRow(
                nodeId = c.getString("node_id")!!,
                direction = c.getString("direction")!!,
                state = c.getString("state")!!,
                volumeSize = c.getLong("volume_size"),
                checkpoint = c.getLong("checkpoint"),
                bytesDone = c.getLong("bytes_done"),
                command = c.getString("command"),
                error = c.getString("error"),
            )
        }.forEach { transfers.getOrPut(it.nodeId) { ArrayList() }.add(it) }

        val slotCounts = HashMap<String, Int>()
        val observed = HashMap<String, MutableMap<Int, Long>>()
        val unlocated = LinkedHashMap<Pair<String, Int>, String>()

        tx.query("SELECT node_id, idx, size, sha256, ref FROM volume ORDER BY node_id, idx") { c ->
            val owner = c.getString("node_id")!!
            val index = c.getInt("idx")
            val size = c.getLong("size")
            val digest = c.getString("sha256") ?: ""
            val refRaw = c.getString("ref")
            slotCounts[owner] = (slotCounts[owner] ?: 0) + 1
            if (refRaw == null) {
                unlocated[owner to index] = "unconfirmed_volume"
            } else {
                val ref = try {
                    val parsed = MessageRef.fromJson(CanonicalJson.decode(refRaw), expectedChatId = config.chatId)
                    if (index < 0 || size !in 1L..MAX_VOLUME || !isHex64(digest)) {
                        throw VaultError("integrity", "Checkpoint de volume inválido.")
                    }
                    parsed
                } catch (_: VaultError) {
                    issues.add(PurgeBlocker("invalid_checkpoint_reference", nodeId = owner))
                    unlocated[owner to index] = "invalid_checkpoint_reference"
                    null
                }
                if (ref != null) {
                    observed.getOrPut(owner) { HashMap() }[index] = size
                    val ev = inventory.getOrPut(ref.messageId) { Evidence() }
                    ev.add(ref, size, digest, owner, "checkpoint")
                    ev.checkpoints.add(owner to index)
                }
            }
        }

        tx.query("SELECT key FROM meta WHERE key GLOB 'flight:*' ORDER BY key") { it.getString(0)!! }
            .forEach { key ->
                val cap = parseCaption(key.removePrefix("flight:")) ?: return@forEach
                val owner = cap.getStringOrNull("u") ?: return@forEach
                val index = cap.getLongOrNull("i")?.toInt() ?: return@forEach
                if (owner in uncertain && index >= 0 && index !in observed[owner].orEmpty()) {
                    unlocated[owner to index] = "publication_uncertain"
                }
            }

        val retryable = transfers.entries
            .filter { (_, jobs) -> jobs.any { it.state in ACTIVE_TRANSFER_STATES || it.state == "failed" } }
            .map { it.key }
            .toSet()

        val cancelled = HashMap<String, Int>()
        if (issues.isEmpty()) {
            for ((owner, slots) in slotCounts) {
                val node = nodes[owner] ?: continue
                val jobs = transfers[owner].orEmpty()
                if (jobs.size != 1 || !isId(owner)) continue
                val job = jobs[0]
                val size = node.size ?: continue
                val obs = observed[owner].orEmpty()
                if (node.kind == "file" &&
                    node.state == "uploading" &&
                    node.manifest == null &&
                    node.trashedAt != null &&
                    job.direction == "up" &&
                    job.state == "cancelled" &&
                    job.command == null &&
                    job.error == null &&
                    size > 0L &&
                    job.volumeSize in 1L..MAX_VOLUME &&
                    job.checkpoint > 0L
                ) {
                    val count = planVolumeCount(size, job.volumeSize).toInt()
                    val cp = job.checkpoint.toInt()
                    val expectedBytes = minOf(size, job.checkpoint * job.volumeSize)
                    val obsOk = obs.size == cp &&
                        (obs.keys.maxOrNull() ?: -1) == cp - 1 &&
                        obs.all { (idx, actual) -> actual == minOf(job.volumeSize, size - idx.toLong() * job.volumeSize) }
                    if (job.checkpoint <= count.toLong() && job.bytesDone == expectedBytes && slots == cp && obsOk) {
                        cancelled[owner] = count
                    }
                }
            }
        }

        val used = ArrayList<OrphanVolume>()
        val recoverable = ArrayList<OrphanVolume>()
        val discardable = ArrayList<OrphanVolume>()
        val uncertainGroup = ArrayList<OrphanVolume>()

        for (mid in inventory.keys.sorted()) {
            val ev = inventory.getValue(mid)
            val refs = ev.identities.map { it.ref }.toSet()
            val sizes = ev.identities.map { it.size }.toSet()
            val ref = refs.singleOrNull()
            val size = sizes.singleOrNull()
            val owners = ev.owners.sorted()
            val claims = ev.claims

            val (category, item) = when {
                ev.identities.size != 1 ->
                    "uncertain" to OrphanVolume(mid, ref, size, owners, "reference_conflict")
                mid in protected ->
                    "uncertain" to OrphanVolume(mid, ref, size, owners, "recovery_metadata")
                "orphan_absence" in claims -> {
                    val cleanAbsence = claims.all { it == "orphan_absence" || it == "checkpoint" } &&
                        owners.size == 1 &&
                        ev.checkpoints.size <= 1 &&
                        ev.owners.none { it in retryable || it in uncertain || it in published }
                    if (cleanAbsence) {
                        null to null
                    } else {
                        "uncertain" to OrphanVolume(mid, ref, size, owners, "confirmed_absence_conflict")
                    }
                }
                "confirmed_absence" in claims -> {
                    if (claims.any { it == "catalog" || it == "checkpoint" || it == "purge" }) {
                        "uncertain" to OrphanVolume(mid, ref, size, owners, "confirmed_absence_conflict")
                    } else {
                        null to null
                    }
                }
                "catalog" in claims ->
                    "used" to OrphanVolume(mid, ref, size, owners, "catalog_manifest")
                claims.any { it == "journal" || it == "purge" || it in SYNC_V2_CLAIM_SOURCES } ||
                    ev.owners.any { it in published } -> {
                    val reason = if (claims.any { it in SYNC_V2_CLAIM_SOURCES }) {
                        "sync_v2_reference"
                    } else {
                        "recovery_reference"
                    }
                    "recoverable" to OrphanVolume(mid, ref, size, owners, reason)
                }
                ev.owners.any { it in uncertain } ->
                    "uncertain" to OrphanVolume(mid, ref, size, owners, "publication_uncertain")
                ev.owners.any { it in retryable } ->
                    "recoverable" to OrphanVolume(mid, ref, size, owners, "retryable_transfer")
                ev.checkpoints.size == 1 -> {
                    val (owner, idx) = ev.checkpoints[0]
                    val count = cancelled[owner]
                    val identity = ev.identities.first()
                    if (count != null && identity.sha256 != null) {
                        val proof = PurgeVolume(
                            ref = identity.ref,
                            caption = volumeCaption(owner, idx, count, identity.sha256),
                            size = identity.size,
                            sha256 = identity.sha256,
                        )
                        "discardable" to OrphanVolume(mid, ref, size, owners, "confirmed_cancel", proof = proof)
                    } else {
                        "uncertain" to OrphanVolume(mid, ref, size, owners, "ownership_or_state_unknown")
                    }
                }
                else ->
                    "uncertain" to OrphanVolume(mid, ref, size, owners, "ownership_or_state_unknown")
            }

            if (item != null) {
                when (category) {
                    "used" -> used.add(item)
                    "recoverable" -> recoverable.add(item)
                    "discardable" -> discardable.add(item)
                    else -> uncertainGroup.add(item)
                }
            }
        }

        for ((key, reason) in unlocated) {
            uncertainGroup.add(
                OrphanVolume(
                    messageId = null,
                    ref = null,
                    size = null,
                    nodeIds = listOf(key.first),
                    reason = reason,
                    index = key.second.takeIf { it >= 0 },
                ),
            )
        }

        val sortedIssues = issues.sortedWith(
            compareBy<PurgeBlocker>({ it.code }, { it.nodeId ?: "" }, { it.messageId ?: 0L }),
        )
        OrphanPlan(
            chatId = config.chatId,
            namespace = config.namespace,
            used = OrphanGroup(used),
            recoverable = OrphanGroup(recoverable),
            discardable = OrphanGroup(discardable),
            uncertain = OrphanGroup(uncertainGroup),
            issues = sortedIssues,
        )
    }

    /**
     * Avalia todas as travas D1 e D3(1)–(6) para exclusão física de um volume no sync v2.
     */
    fun evaluateV2GcBlockers(
        catalog: CatalogStore,
        config: VaultSyncConfig,
        volumeMsgId: Long,
        remote: RemoteSyncService? = null,
    ): List<String> = catalog.transaction { tx ->
        CatalogStore.checkStorageIdentity(tx, config.identity, allowUnbound = false)
        val blockers = TreeSet<String>()
        val tables = existingTables(tx)
        if ("sync_state" !in tables) return@transaction emptyList()

        data class SyncStateRow(
            val fenceMsg: Long?,
            val mode: String,
            val stableHorizon: Long,
            val readOnlyReason: String?,
        )

        val syncRow = tx.queryOne(
            "SELECT fence_message_id, mode, stable_horizon_message_id, read_only_reason FROM sync_state WHERE id = 1",
        ) { c ->
            SyncStateRow(
                fenceMsg = c.getLongOrNull(0),
                mode = c.getString(1) ?: "single",
                stableHorizon = c.getLong(2),
                readOnlyReason = c.getString(3),
            )
        } ?: return@transaction emptyList()

        if (syncRow.fenceMsg != null || syncRow.mode == "multi") {
            blockers.add("d1_physical_purge_disabled")
        }

        var maxTombstoneMsg = 0L
        if ("sync_tombstone" in tables) {
            tx.query("SELECT message_id, volumes FROM sync_tombstone") { c ->
                c.getLong(0) to (c.getString(1) ?: "[]")
            }.forEach { (msgId, rawVols) ->
                val vols = try {
                    parseVolumesJsonArray(rawVols)
                } catch (_: VaultError) {
                    blockers.add("d3_unclean_state")
                    return@forEach
                }
                if (vols.any { it is JsonInt && it.value == volumeMsgId } && msgId > maxTombstoneMsg) {
                    maxTombstoneMsg = msgId
                }
            }
        }
        if (maxTombstoneMsg == 0L) {
            blockers.add("d3_no_confirmed_tombstone")
        }

        if (syncRow.stableHorizon <= 0L || syncRow.stableHorizon < maxTombstoneMsg) {
            blockers.add("d3_unstable_horizon")
        }

        if ("sync_device" in tables) {
            val activeDevs = tx.query(
                "SELECT ack_base, status FROM sync_device WHERE status != 'retired'",
            ) { c -> c.getLong(0) to (c.getString(1) ?: "") }
            if ((activeDevs.isEmpty() && maxTombstoneMsg > 0L) || activeDevs.any { it.first < maxTombstoneMsg }) {
                blockers.add("d3_missing_device_ack")
            }
            if (activeDevs.any { it.second == "quarantined" || it.second == "forked" }) {
                blockers.add("d3_unclean_state")
            }
        } else if (maxTombstoneMsg > 0L) {
            blockers.add("d3_missing_device_ack")
        }

        if (syncRow.readOnlyReason != null) {
            blockers.add("d3_unclean_state")
        }
        if ("sync_quarantine" in tables &&
            tx.queryOne("SELECT 1 FROM sync_quarantine LIMIT 1") { it.getInt(0) } != null
        ) {
            blockers.add("d3_unclean_state")
        }

        // D3(4): referências locais em nós (vivos ou lixeira), outbox, quarentena e checkpoints.
        var referenced = false
        for (manifestRaw in tx.query("SELECT manifest FROM node WHERE manifest IS NOT NULL") { it.getString(0) }) {
            if (manifestRaw == null) continue
            val parsed = try {
                CanonicalJson.decode(manifestRaw)
            } catch (_: VaultError) {
                referenced = true
                break
            }
            if (manifestContainsVolume(parsed, volumeMsgId)) {
                referenced = true
                break
            }
        }
        if (!referenced && "sync_outbox" in tables) {
            for (body in tx.query("SELECT body FROM sync_outbox WHERE state != 'confirmed'") { it.getString(0) ?: "" }) {
                if (bodyReferencesVolume(body, volumeMsgId)) {
                    referenced = true
                    break
                }
            }
        }
        if (!referenced && "sync_quarantine" in tables) {
            for (body in tx.query("SELECT body FROM sync_quarantine") { it.getString(0) ?: "" }) {
                if (bodyReferencesVolume(body, volumeMsgId)) {
                    referenced = true
                    break
                }
            }
        }
        if (!referenced && "sync_checkpoint" in tables) {
            for (stateJson in tx.query("SELECT state_json FROM sync_checkpoint") { it.getString(0) ?: "" }) {
                if (bodyReferencesVolume(stateJson, volumeMsgId)) {
                    referenced = true
                    break
                }
            }
        }

        // D3(6): transferência local ativa que referencie volumeMsgId.
        val activeTransfers = tx.query(
            "SELECT t.node_id, n.manifest FROM transfer t LEFT JOIN node n ON n.id = t.node_id " +
                "WHERE t.state IN ('queued', 'running', 'paused', 'retry')",
        ) { c -> c.getString(0)!! to c.getString(1) }
        for ((nodeId, manifestRaw) in activeTransfers) {
            if (manifestRaw != null) {
                val parsed = try {
                    CanonicalJson.decode(manifestRaw)
                } catch (_: VaultError) {
                    blockers.add("d3_active_transfer")
                    break
                }
                if (manifestContainsVolume(parsed, volumeMsgId)) {
                    blockers.add("d3_active_transfer")
                    break
                }
            }
            val refs = tx.query("SELECT ref FROM volume WHERE node_id = ? AND ref IS NOT NULL", listOf(nodeId)) {
                it.getString(0)!!
            }
            var matched = false
            for (rawRef in refs) {
                try {
                    if (MessageRef.fromJson(CanonicalJson.decode(rawRef), expectedChatId = config.chatId).messageId == volumeMsgId) {
                        matched = true
                        break
                    }
                } catch (_: VaultError) {
                    matched = true
                    break
                }
            }
            if (matched) {
                blockers.add("d3_active_transfer")
                break
            }
        }

        // D3(4) e D3(5): verificação remota sem reentrar em transação via remote.call().
        if (remote != null) {
            val fenceMsg = syncRow.fenceMsg ?: 0L
            for (doc in remote.transport.listDocuments()) {
                val cap = parseCaption(doc.caption) ?: continue
                val ns = cap.getStringOrNull("ns")
                if (ns != null && ns != config.namespace) {
                    blockers.add("d3_other_namespace")
                    continue
                }
                when (cap.getStringOrNull("t")) {
                    "manifest" -> {
                        try {
                            remote.check(doc, doc.caption, doc.size)
                            val data = remote.transport.downloadBytes(doc.ref, doc.caption, maxBytes = doc.size.toInt())
                            if (data.size.toLong() != doc.size || sha256Hex(data) != cap.getStringOrNull("h")) {
                                referenced = true
                                continue
                            }
                            if (manifestContainsVolume(CanonicalJson.decode(data), volumeMsgId)) {
                                referenced = true
                            }
                        } catch (_: VaultError) {
                            referenced = true
                        }
                    }
                    "ops", "snapshot" -> {
                        if (doc.ref.messageId > fenceMsg) {
                            try {
                                val data = remote.transport.downloadBytes(
                                    doc.ref,
                                    doc.caption,
                                    maxBytes = doc.size.coerceAtLeast(1L).toInt().coerceAtMost(MAX_METADATA_BYTES),
                                )
                                if (bodyReferencesVolume(data.toString(Charsets.UTF_8), volumeMsgId)) {
                                    referenced = true
                                }
                            } catch (_: VaultError) {
                                referenced = true
                            }
                        }
                    }
                }
            }
        }

        if (referenced) {
            blockers.add("d3_volume_referenced")
        }
        blockers.toList()
    }

    private fun existingTables(tx: VaultSqlDatabase): Set<String> =
        tx.query("SELECT name FROM sqlite_master WHERE type = 'table'") { it.getString(0)!! }.toSet()

    private fun validV2CaptionKey(kind: String, key: String?): Boolean {
        if (key == null) return false
        return when (kind) {
            "ev" -> isId(key)
            "ckpt" -> {
                val sep = key.indexOf('-')
                if (sep <= 0) return false
                val upto = key.substring(0, sep).toLongOrNull() ?: return false
                upto > 0L && key.substring(0, sep).all { it in '0'..'9' } && isId(key.substring(sep + 1))
            }
            else -> false
        }
    }

    private fun validCopyCaption(caption: String, cap: JsonObject, namespace: String): Boolean {
        if (cap.getStringOrNull("t") != "copy" || cap.getStringOrNull("ns") != namespace) return false
        val u = cap.getStringOrNull("u") ?: return false
        val i = cap.getLongOrNull("i") ?: return false
        val h = cap.getStringOrNull("h") ?: return false
        return isId(u) &&
            i in 0L until MAX_METADATA_BYTES.toLong() &&
            isHex64(h) &&
            caption == copyCaption(namespace, u, i.toInt(), h)
    }

    private fun collectPublicationClaims(
        tx: VaultSqlDatabase,
        config: VaultSyncConfig,
        nodeKinds: Map<String, String>,
        issues: MutableSet<PurgeBlocker>,
    ): Triple<MutableSet<Long>, MutableSet<String>, MutableSet<String>> {
        val protected = HashSet<Long>()
        val uncertain = HashSet<String>()
        val published = HashSet<String>()

        tx.query("SELECT remote_message_id FROM journal WHERE remote_message_id IS NOT NULL") {
            it.getLong(0)
        }.forEach { mid ->
            if (mid > 0L) protected.add(mid) else issues.add(PurgeBlocker("invalid_journal_reference"))
        }

        val markers = tx.query("SELECT key, value FROM meta WHERE key GLOB 'send:*' OR key GLOB 'flight:*'") { c ->
            c.getString(0)!! to (c.getString(1) ?: "")
        }
        for ((key, value) in markers) {
            val sep = key.indexOf(':')
            val marker = key.substring(0, sep)
            val caption = key.substring(sep + 1)
            if (marker == "send" && value.isNotEmpty()) {
                try {
                    protected.add(
                        MessageRef.fromJson(CanonicalJson.decode(value), expectedChatId = config.chatId).messageId,
                    )
                } catch (_: VaultError) {
                    issues.add(PurgeBlocker("invalid_publication_reference"))
                }
                // Reconhece ev e ckpt publicados (ponto A11) sem emitir invalid_publication_reference.
                val cap = parseCaption(caption)
                if (cap == null) {
                    issues.add(PurgeBlocker("invalid_publication_reference"))
                    continue
                }
                if (validCopyCaption(caption, cap, config.namespace)) continue
                val kind = cap.getStringOrNull("t")
                val h = cap.getStringOrNull("h")
                val u = cap.getStringOrNull("u")
                if (cap.getStringOrNull("ns") != config.namespace ||
                    kind !in KNOWN_META_KINDS ||
                    h == null || !isHex64(h)
                ) {
                    issues.add(PurgeBlocker("invalid_publication_reference"))
                } else if (kind == "manifest") {
                    if (u == null || !isId(u)) {
                        issues.add(PurgeBlocker("invalid_publication_reference"))
                    } else {
                        published.add(u)
                    }
                } else if (kind in V2_META_KINDS && !validV2CaptionKey(kind!!, u)) {
                    issues.add(PurgeBlocker("invalid_publication_reference"))
                }
                continue
            }

            // send: vazio ou flight:
            val cap = parseCaption(caption)
            val owner = cap?.getStringOrNull("u")
            val digest = cap?.getStringOrNull("h")
            val kind = cap?.getStringOrNull("t")
            val ns = cap?.getStringOrNull("ns")

            if (cap != null &&
                owner != null &&
                ns == config.namespace &&
                kind in V2_META_KINDS &&
                digest != null && isHex64(digest) &&
                validV2CaptionKey(kind!!, owner)
            ) {
                issues.add(PurgeBlocker("sync_v2_uncertain"))
                continue
            }

            val iVal = cap?.getLongOrNull("i")
            val nVal = cap?.getLongOrNull("n")
            val matchesOwnedNode = cap != null &&
                owner != null &&
                nodeKinds[owner] == "file" &&
                digest != null && isHex64(digest) &&
                (
                    (kind == "manifest" && ns == config.namespace) ||
                        validCopyCaption(caption, cap, config.namespace) ||
                        (
                            marker == "flight" &&
                                iVal != null && nVal != null &&
                                iVal >= 0L && iVal < nVal &&
                                caption == volumeCaption(owner, iVal.toInt(), nVal.toInt(), digest)
                            )
                    ) &&
                (marker != "flight" || owner == value)

            if (matchesOwnedNode) {
                uncertain.add(owner!!)
            } else {
                issues.add(PurgeBlocker("publication_uncertain"))
            }
        }
        return Triple(protected, uncertain, published)
    }

    private fun claimNodeManifest(
        rawManifest: String?,
        expectedId: String,
        expectedSize: Long?,
        expectedSha: String?,
        integrity: String?,
        source: String,
        chatId: Long,
        inventory: MutableMap<Long, Evidence>,
        issues: MutableSet<PurgeBlocker>,
    ) {
        if (rawManifest == null) {
            issues.add(PurgeBlocker("invalid_manifest", nodeId = expectedId))
            return
        }
        val manifest = try {
            val obj = CanonicalJson.decode(rawManifest)
            val parsed = ManifestV1.fromJson(obj, chatId = chatId)
            if (parsed.id != expectedId || (expectedSize != null && parsed.size != expectedSize)) {
                throw VaultError("integrity", "Manifesto divergente do registro.")
            }
            if (parsed.storage == "telegram") {
                val okUnknown = expectedSha == null && integrity == "unknown"
                val okRecorded = expectedSha != null && isHex64(expectedSha) && integrity == "recorded"
                if (!okUnknown && !okRecorded) {
                    throw VaultError("integrity", "Estado do SHA-256 importado inválido.")
                }
            } else if (expectedSha != parsed.sha256 || (integrity != null && integrity != "known")) {
                throw VaultError("integrity", "Hash do manifesto divergente.")
            }
            parsed
        } catch (_: VaultError) {
            issues.add(PurgeBlocker("invalid_manifest", nodeId = expectedId))
            return
        }
        for (vol in manifest.volumes) {
            val ref = MessageRef(chatId = chatId, messageId = vol.msg, uniqueId = vol.uid)
            inventory.getOrPut(ref.messageId) { Evidence() }
                .add(ref, vol.size, vol.sha256, expectedId, source)
        }
    }

    private fun claimManifestObj(
        manifestObj: JsonObject?,
        owner: String,
        source: String,
        chatId: Long,
        inventory: MutableMap<Long, Evidence>,
        issues: MutableSet<PurgeBlocker>,
    ) {
        if (manifestObj == null) return
        val parsed = try {
            ManifestV1.fromJson(manifestObj, chatId = chatId)
        } catch (_: VaultError) {
            issues.add(PurgeBlocker("invalid_manifest", nodeId = owner))
            return
        }
        for (vol in parsed.volumes) {
            val ref = MessageRef(chatId = chatId, messageId = vol.msg, uniqueId = vol.uid)
            inventory.getOrPut(ref.messageId) { Evidence() }
                .add(ref, vol.size, vol.sha256, owner, source)
        }
    }

    private fun claimV2EventBody(
        body: String,
        source: String,
        chatId: Long,
        inventory: MutableMap<Long, Evidence>,
        issues: MutableSet<PurgeBlocker>,
    ) {
        val parsed = try {
            CanonicalJson.decode(body)
        } catch (_: VaultError) {
            return
        }
        val ops = parsed["ops"] as? JsonArray
        if (ops != null) {
            for (item in ops.elements) {
                val op = item as? JsonObject ?: continue
                val opName = op.getStringOrNull("op")
                if (opName == "put_file" || opName == "set_content") {
                    val manifest = op["manifest"] as? JsonObject ?: continue
                    val owner = op.getStringOrNull("node") ?: manifest.getStringOrNull("id") ?: "unknown"
                    claimManifestObj(manifest, owner, source, chatId, inventory, issues)
                }
            }
        }
        val nodes = parsed["nodes"] as? JsonArray
        if (nodes != null) {
            for (item in nodes.elements) {
                val node = item as? JsonObject ?: continue
                if (node.getStringOrNull("kind") != "file") continue
                val manifestObj = when (val raw = node["manifest"]) {
                    is JsonObject -> raw
                    is JsonString -> try {
                        CanonicalJson.decode(raw.value)
                    } catch (_: VaultError) {
                        null
                    }
                    else -> null
                }
                val owner = node.getStringOrNull("id") ?: "unknown"
                claimManifestObj(manifestObj, owner, source, chatId, inventory, issues)
            }
        }
    }

    private fun collectJournalClaims(
        tx: VaultSqlDatabase,
        chatId: Long,
        inventory: MutableMap<Long, Evidence>,
        issues: MutableSet<PurgeBlocker>,
    ) {
        var seq = 0L
        var token = ""
        val rows = tx.query("SELECT seq, token, prev, op, payload FROM journal ORDER BY seq") { c ->
            listOf(c.getLong(0), c.getString(1) ?: "", c.getString(2) ?: "", c.getString(3) ?: "", c.getString(4) ?: "")
        }
        for (row in rows) {
            val rowSeq = row[0] as Long
            val rowToken = row[1] as String
            val rowPrev = row[2] as String
            val rowOp = row[3] as String
            val rowPayload = row[4] as String
            if (rowOp == "snapshot") {
                issues.add(PurgeBlocker("snapshot_history_incomplete"))
                seq = rowSeq
                token = rowToken
                continue
            }
            if (rowSeq != seq + 1L || rowPrev != token || !isId(rowToken)) {
                issues.add(PurgeBlocker("invalid_journal_history"))
            }
            seq = rowSeq
            token = rowToken
            try {
                val payload = CanonicalJson.decode(rowPayload)
                val nodes = payload.requireArray("nodes")
                val deleted = payload.requireArray("deleted")
                if (deleted.elements.any { it !is JsonString || !isId(it.value) }) {
                    throw VaultError("integrity", "deleted inválido no journal.")
                }
                for (item in nodes.elements) {
                    val node = item as? JsonObject ?: throw VaultError("integrity", "nó inválido no journal.")
                    val nid = node.requireString("id")
                    val kind = node.requireString("kind")
                    val state = node.requireString("state")
                    if (!isId(nid) || (kind != "file" && kind != "folder") || state != "ready") {
                        throw VaultError("integrity", "nó inválido no journal.")
                    }
                    if (kind == "file") {
                        claimNodeManifest(
                            rawManifest = node.getStringOrNull("manifest"),
                            expectedId = nid,
                            expectedSize = node.getLongOrNull("size"),
                            expectedSha = node.getStringOrNull("sha256"),
                            integrity = node.getStringOrNull("integrity"),
                            source = "journal",
                            chatId = chatId,
                            inventory = inventory,
                            issues = issues,
                        )
                    }
                }
            } catch (_: VaultError) {
                issues.add(PurgeBlocker("invalid_journal_history"))
            }
        }
    }

    private fun collectPurgeClaims(
        tx: VaultSqlDatabase,
        config: VaultSyncConfig,
        inventory: MutableMap<Long, Evidence>,
        issues: MutableSet<PurgeBlocker>,
        excludeJob: Long?,
    ) {
        val jobs = tx.query("SELECT id, plan FROM purge_job WHERE state != 'rejected'") { c ->
            c.getLong(0) to (c.getString(1) ?: "")
        }
        for ((jobId, planRaw) in jobs) {
            if (excludeJob != null && jobId == excludeJob) continue
            try {
                val plan = CanonicalJson.decode(planRaw)
                if (plan.requireLong("chat_id") != config.chatId || plan.requireString("namespace") != config.namespace) {
                    throw VaultError("integrity", "Escopo divergente em purge_job.")
                }
                val states = tx.query(
                    "SELECT message_id, state FROM purge_volume WHERE job_id = ?",
                    listOf(jobId),
                ) { c -> c.getLong(0) to c.getString(1)!! }.toMap()
                val owners = plan.requireArray("node_ids").elements.map { (it as JsonString).value }.toSet()
                if (owners.any { !isId(it) }) throw VaultError("integrity", "owner inválido em purge_job.")
                val claims = HashMap<Long, () -> Unit>()
                val claimIds = HashSet<Long>()
                val kind = plan.getStringOrNull("kind")
                for (item in plan.requireArray("candidates").elements) {
                    val obj = item as JsonObject
                    val ref = MessageRef.fromJson(obj.requireObject("ref"), expectedChatId = config.chatId)
                    val capText = obj.requireString("caption")
                    val cap = parseCaption(capText) ?: throw VaultError("integrity", "Legenda inválida em purge_job.")
                    val owner = cap.requireString("u")
                    val index = cap.requireLong("i").toInt()
                    val count = cap.requireLong("n").toInt()
                    val digest = cap.requireString("h")
                    val size = obj.requireLong("size")
                    if (!isId(owner) || owner !in owners || index < 0 || index >= count ||
                        !isHex64(digest) || digest != obj.requireString("sha256") ||
                        capText != volumeCaption(owner, index, count, digest) ||
                        size !in 1L..MAX_VOLUME || !claimIds.add(ref.messageId)
                    ) {
                        throw VaultError("integrity", "Candidato inválido em purge_job.")
                    }
                    val source = if (states[ref.messageId] == "done") {
                        if (kind == "orphans") "orphan_absence" else "confirmed_absence"
                    } else {
                        "purge"
                    }
                    claims[ref.messageId] = {
                        inventory.getOrPut(ref.messageId) { Evidence() }
                            .add(ref, size, digest, owner, source)
                    }
                }
                if (claimIds != states.keys) throw VaultError("integrity", "purge_volume divergente.")
                claims.values.forEach { it() }
            } catch (_: VaultError) {
                issues.add(PurgeBlocker("invalid_purge_checkpoint"))
            }
        }
    }

    private fun collectSyncV2Claims(
        tx: VaultSqlDatabase,
        tables: Set<String>,
        config: VaultSyncConfig,
        inventory: MutableMap<Long, Evidence>,
        protected: MutableSet<Long>,
        issues: MutableSet<PurgeBlocker>,
    ): Boolean {
        if ("sync_state" !in tables) return false

        val syncState = tx.queryOne(
            "SELECT fence_message_id, mode, read_only_reason FROM sync_state WHERE id = 1",
        ) { c -> Triple(c.getLongOrNull(0), c.getString(1) ?: "single", c.getString(2)) }

        var v2Active = syncState != null && (syncState.first != null || syncState.second == "multi")
        var uncertainV2 = syncState?.third != null

        for (table in listOf("sync_outbox", "sync_quarantine", "sync_checkpoint", "sync_event", "sync_tombstone")) {
            if (table in tables && tx.queryOne("SELECT 1 FROM $table LIMIT 1") { it.getInt(0) } != null) {
                v2Active = true
            }
        }

        if ("sync_outbox" in tables) {
            tx.query("SELECT body, state FROM sync_outbox") { c ->
                c.getString(0)!! to c.getString(1)!!
            }.forEach { (body, state) ->
                if (state == "in_flight" || state == "uncertain") {
                    uncertainV2 = true
                }
                claimV2EventBody(body, "sync_outbox", config.chatId, inventory, issues)
            }
        }

        if ("sync_quarantine" in tables) {
            tx.query("SELECT body FROM sync_quarantine") { it.getString(0)!! }.forEach { body ->
                uncertainV2 = true
                claimV2EventBody(body, "sync_quarantine", config.chatId, inventory, issues)
            }
        }

        if ("sync_event" in tables) {
            tx.query("SELECT body FROM sync_event") { it.getString(0)!! }.forEach { body ->
                claimV2EventBody(body, "sync_event", config.chatId, inventory, issues)
            }
        }

        if ("sync_checkpoint" in tables) {
            tx.query("SELECT state_json FROM sync_checkpoint") { it.getString(0)!! }.forEach { stateJson ->
                val state = try {
                    CanonicalJson.decode(stateJson)
                } catch (_: VaultError) {
                    uncertainV2 = true
                    return@forEach
                }
                val nodes = state["nodes"] as? JsonArray ?: return@forEach
                for (item in nodes.elements) {
                    val node = item as? JsonObject ?: continue
                    if (node.getStringOrNull("kind") != "file") continue
                    val owner = node.getStringOrNull("id") ?: "unknown"
                    claimManifestObj(node["manifest"] as? JsonObject, owner, "sync_checkpoint", config.chatId, inventory, issues)
                }
            }
        }

        if ("sync_tombstone" in tables) {
            tx.query("SELECT message_id, volumes FROM sync_tombstone") { c ->
                c.getLong(0) to (c.getString(1) ?: "[]")
            }.forEach { (msgId, rawVols) ->
                if (msgId > 0L) protected.add(msgId)
                try {
                    for (entry in parseVolumesJsonArray(rawVols)) {
                        if (entry is JsonInt && entry.value > 0L) {
                            protected.add(entry.value)
                        }
                    }
                } catch (_: VaultError) {
                    uncertainV2 = true
                }
            }
        }

        if ("sync_device" in tables &&
            tx.queryOne("SELECT 1 FROM sync_device WHERE status IN ('quarantined', 'forked') LIMIT 1") {
                it.getInt(0)
            } != null
        ) {
            uncertainV2 = true
        }

        if (v2Active) {
            issues.add(PurgeBlocker("sync_v2_gc_disabled"))
        }
        if (uncertainV2) {
            issues.add(PurgeBlocker("sync_v2_uncertain"))
        }
        return v2Active
    }

    private fun manifestContainsVolume(manifest: JsonObject, volumeMsgId: Long): Boolean {
        val volumes = manifest["volumes"] as? JsonArray ?: return false
        return volumes.elements.any { item ->
            val obj = item as? JsonObject ?: return@any false
            val msg = obj["msg"]
            msg is JsonInt && msg.value == volumeMsgId
        }
    }

    private fun bodyReferencesVolume(body: String, volumeMsgId: Long): Boolean {
        val parsed = try {
            CanonicalJson.decode(body)
        } catch (_: VaultError) {
            return true
        }
        val ops = parsed["ops"] as? JsonArray
        if (ops != null) {
            for (item in ops.elements) {
                val op = item as? JsonObject ?: continue
                val name = op.getStringOrNull("op")
                if (name == "put_file" || name == "set_content") {
                    val manifest = op["manifest"] as? JsonObject ?: continue
                    if (manifestContainsVolume(manifest, volumeMsgId)) return true
                }
            }
        }
        val nodes = parsed["nodes"] as? JsonArray
        if (nodes != null) {
            for (item in nodes.elements) {
                val node = item as? JsonObject ?: continue
                val manifest = when (val raw = node["manifest"]) {
                    is JsonObject -> raw
                    is JsonString -> try {
                        CanonicalJson.decode(raw.value)
                    } catch (_: VaultError) {
                        return true
                    }
                    else -> continue
                }
                if (manifestContainsVolume(manifest, volumeMsgId)) return true
            }
        }
        return false
    }

    private fun parseVolumesJsonArray(raw: String): List<JsonValue> =
        CanonicalJson.decode("{\"v\":$raw}").requireArray("v").elements.toList()
}
