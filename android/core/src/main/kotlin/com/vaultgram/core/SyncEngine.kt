package com.vaultgram.core

import java.nio.charset.CharacterCodingException
import java.nio.charset.CodingErrorAction
import java.nio.ByteBuffer

typealias SyncMode = String
typealias DeviceStatus = String
typealias EventDispositionStatus = String

private val WRITER_EXEMPT_OPS = setOf("hello", "ack", "writer")

data class RawConfirmedEvent(
    val messageId: Long,
    val caption: String,
    val body: ByteArray,
) {
    constructor(messageId: Long, caption: String, body: String) :
        this(messageId, caption, body.toByteArray(Charsets.UTF_8))

    override fun equals(other: Any?): Boolean {
        if (this === other) return true
        if (other !is RawConfirmedEvent) return false
        return messageId == other.messageId && caption == other.caption && body.contentEquals(other.body)
    }

    override fun hashCode(): Int {
        var result = messageId.hashCode()
        result = 31 * result + caption.hashCode()
        result = 31 * result + body.contentHashCode()
        return result
    }
}

data class OutboxEntry(
    val dseq: Long,
    val opId: String,
    val body: String,
    val caption: String,
    val state: String,
    val messageId: Long?,
    val createdAtNs: Long,
)

data class QuarantineRecord(
    val messageId: Long,
    val device: String?,
    val dseq: Long?,
    val opId: String?,
    val reason: String,
    val detail: String,
    val body: String,
    val caption: String,
    val recordedAtNs: Long,
)

data class EventDisposition(
    val messageId: Long,
    val status: EventDispositionStatus,
    val reason: String? = null,
    val opId: String? = null,
    val device: String? = null,
    val dseq: Long? = null,
)

data class ConflictRecord(
    val msg: Long,
    val index: Long,
    val code: String,
    val node: String?,
    val detail: String,
) {
    fun toJsonObject(): JsonObject = JsonObject(
        mapOf(
            "msg" to JsonInt(msg),
            "index" to JsonInt(index),
            "code" to JsonString(code),
            "node" to (node?.let(::JsonString) ?: JsonNull),
            "detail" to JsonString(detail),
        ),
    )
}

data class TombstoneRecord(
    val msg: Long,
    val parent: String?,
    val volumes: List<JsonValue>,
) {
    fun toJsonObject(): JsonObject = JsonObject(
        mapOf(
            "msg" to JsonInt(msg),
            "parent" to (parent?.let(::JsonString) ?: JsonNull),
            "volumes" to JsonArray(volumes.map(::copyJsonValue)),
        ),
    )
}

data class DeviceRecord(
    var helloMsg: Long,
    var dseq: Long,
    var lastOp: String,
    var ackBase: Long,
    var status: DeviceStatus,
) {
    fun copyRecord(): DeviceRecord = copy()

    fun toJsonObject(): JsonObject = JsonObject(
        mapOf(
            "hello_msg" to JsonInt(helloMsg),
            "dseq" to JsonInt(dseq),
            "last_op" to JsonString(lastOp),
            "ack_base" to JsonInt(ackBase),
            "status" to JsonString(status),
        ),
    )
}

data class NodeState(
    val id: String,
    var parentId: String?,
    val kind: String,
    var name: String,
    var size: Long?,
    var sha256: String?,
    var mime: String?,
    var favorite: Boolean,
    var trashedAt: Long?,
    var createdAt: Long,
    var modifiedAt: Long,
    var openedAt: Long?,
    var sourceCreatedAt: Long?,
    var sourceModifiedAt: Long?,
    var telegramMessageAt: Long?,
    var integrity: String?,
    var manifest: JsonObject?,
    var rev: String,
    var contentRev: String,
) {
    fun copyNode(): NodeState = copy(manifest = manifest?.deepCopy())

    fun toJsonObject(): JsonObject = JsonObject(
        mapOf(
            "id" to JsonString(id),
            "parent_id" to (parentId?.let(::JsonString) ?: JsonNull),
            "kind" to JsonString(kind),
            "name" to JsonString(name),
            "size" to (size?.let(::JsonInt) ?: JsonNull),
            "sha256" to (sha256?.let(::JsonString) ?: JsonNull),
            "mime" to (mime?.let(::JsonString) ?: JsonNull),
            "favorite" to JsonBool(favorite),
            "trashed_at" to (trashedAt?.let(::JsonInt) ?: JsonNull),
            "created_at" to JsonInt(createdAt),
            "modified_at" to JsonInt(modifiedAt),
            "opened_at" to (openedAt?.let(::JsonInt) ?: JsonNull),
            "source_created_at" to (sourceCreatedAt?.let(::JsonInt) ?: JsonNull),
            "source_modified_at" to (sourceModifiedAt?.let(::JsonInt) ?: JsonNull),
            "telegram_message_at" to (telegramMessageAt?.let(::JsonInt) ?: JsonNull),
            "integrity" to (integrity?.let(::JsonString) ?: JsonNull),
            "manifest" to (manifest?.deepCopy() ?: JsonNull),
            "rev" to JsonString(rev),
            "content_rev" to JsonString(contentRev),
        ),
    )
}

class FoldState(
    val nodes: MutableMap<String, NodeState> = LinkedHashMap(),
    val tombstones: MutableMap<String, TombstoneRecord> = LinkedHashMap(),
    val devices: MutableMap<String, DeviceRecord> = LinkedHashMap(),
    var writer: String? = null,
    var mode: SyncMode = "single",
    val conflicts: MutableList<ConflictRecord> = ArrayList(),
    val consumedOpIds: MutableSet<String> = HashSet(),
    val deviceOpHistory: MutableMap<Pair<String, Long>, String> = HashMap(),
    val deviceLabels: MutableMap<String, String> = HashMap(),
    val quarantine: MutableList<QuarantineRecord> = ArrayList(),
    val dispositions: MutableMap<Long, EventDisposition> = LinkedHashMap(),
    var readOnlyReason: String? = null,
    var lastFoldedMessageId: Long = 0L,
) {
    fun clone(): FoldState {
        val next = FoldState(
            writer = writer,
            mode = mode,
            readOnlyReason = readOnlyReason,
            lastFoldedMessageId = lastFoldedMessageId,
        )
        for ((k, v) in nodes) next.nodes[k] = v.copyNode()
        for ((k, v) in tombstones) next.tombstones[k] = TombstoneRecord(v.msg, v.parent, v.volumes.map(::copyJsonValue))
        for ((k, v) in devices) next.devices[k] = v.copyRecord()
        next.conflicts.addAll(conflicts)
        next.consumedOpIds.addAll(consumedOpIds)
        next.deviceOpHistory.putAll(deviceOpHistory)
        next.deviceLabels.putAll(deviceLabels)
        next.quarantine.addAll(quarantine)
        next.dispositions.putAll(dispositions)
        return next
    }

    fun toCanonicalJson(): JsonObject {
        val sortedNodes = nodes.keys.sorted().map { nodes.getValue(it).toJsonObject() }
        val sortedTombs = LinkedHashMap<String, JsonValue>(tombstones.size)
        for (key in tombstones.keys.sorted()) {
            sortedTombs[key] = tombstones.getValue(key).toJsonObject()
        }
        val sortedDevices = LinkedHashMap<String, JsonValue>(devices.size)
        for (key in devices.keys.sorted()) {
            sortedDevices[key] = devices.getValue(key).toJsonObject()
        }
        return JsonObject(
            mapOf(
                "conflicts" to JsonArray(conflicts.map { it.toJsonObject() }),
                "devices" to JsonObject(sortedDevices),
                "mode" to JsonString(mode),
                "nodes" to JsonArray(sortedNodes),
                "tombstones" to JsonObject(sortedTombs),
                "writer" to (writer?.let(::JsonString) ?: JsonNull),
            ),
        )
    }

    fun stateHash(): String = computeStateHash(toCanonicalJson())

    fun active(nodeId: String): Boolean {
        val seen = HashSet<String>()
        var current: String? = nodeId
        while (current != null) {
            if (!seen.add(current) || current in tombstones) return false
            val node = nodes[current] ?: return false
            if (node.trashedAt != null) return false
            current = node.parentId
        }
        return true
    }

    fun validParent(parentId: String?): Boolean {
        if (parentId == null) return true
        val node = nodes[parentId] ?: return false
        return node.kind == "folder" && active(parentId)
    }

    fun rescue(parentId: String?): String? {
        val seen = HashSet<String>()
        var current = parentId
        while (current != null) {
            if (!seen.add(current)) return null
            if (validParent(current)) return current
            val node = nodes[current]
            if (node != null) {
                current = node.parentId
                continue
            }
            val tomb = tombstones[current]
            if (tomb != null) {
                current = tomb.parent
                continue
            }
            return null
        }
        return null
    }

    fun isInSubtree(ancestorId: String, candidateId: String?): Boolean {
        val seen = HashSet<String>()
        var current = candidateId
        while (current != null) {
            if (current == ancestorId) return true
            if (!seen.add(current)) return false
            val node = nodes[current] ?: return false
            current = node.parentId
        }
        return false
    }
}

fun emptyGenesis(mode: SyncMode = "single", writer: String? = null): FoldState =
    FoldState(mode = mode, writer = writer)

fun foldStateFromCanonicalJson(data: JsonObject, lastFoldedMessageId: Long = 0L): FoldState {
    val normalized = canonicalStatePayload(data)
    val state = FoldState(
        writer = normalized.getStringOrNull("writer"),
        mode = normalized.requireString("mode"),
        lastFoldedMessageId = lastFoldedMessageId,
    )
    for (item in normalized.requireArray("nodes").elements) {
        val obj = item as JsonObject
        val id = obj.requireString("id")
        state.nodes[id] = NodeState(
            id = id,
            parentId = obj.getStringOrNull("parent_id"),
            kind = obj.requireString("kind"),
            name = obj.requireString("name"),
            size = obj.getLongOrNull("size"),
            sha256 = obj.getStringOrNull("sha256"),
            mime = obj.getStringOrNull("mime"),
            favorite = obj.requireBool("favorite"),
            trashedAt = obj.getLongOrNull("trashed_at"),
            createdAt = obj.requireLong("created_at"),
            modifiedAt = obj.requireLong("modified_at"),
            openedAt = obj.getLongOrNull("opened_at"),
            sourceCreatedAt = obj.getLongOrNull("source_created_at"),
            sourceModifiedAt = obj.getLongOrNull("source_modified_at"),
            telegramMessageAt = obj.getLongOrNull("telegram_message_at"),
            integrity = obj.getStringOrNull("integrity"),
            manifest = obj.getObjectOrNull("manifest")?.deepCopy(),
            rev = obj.requireString("rev"),
            contentRev = obj.requireString("content_rev"),
        )
    }
    for ((nid, entryVal) in normalized.requireObject("tombstones").fields) {
        val obj = entryVal as JsonObject
        state.tombstones[nid] = TombstoneRecord(
            msg = obj.requireLong("msg"),
            parent = obj.getStringOrNull("parent"),
            volumes = obj.requireArray("volumes").elements.map(::copyJsonValue),
        )
    }
    for ((devId, entryVal) in normalized.requireObject("devices").fields) {
        val obj = entryVal as JsonObject
        val rec = DeviceRecord(
            helloMsg = obj.requireLong("hello_msg"),
            dseq = obj.requireLong("dseq"),
            lastOp = obj.requireString("last_op"),
            ackBase = obj.requireLong("ack_base"),
            status = obj.requireString("status"),
        )
        state.devices[devId] = rec
        state.deviceOpHistory[devId to rec.dseq] = rec.lastOp
        state.consumedOpIds.add(rec.lastOp)
    }
    for (item in normalized.requireArray("conflicts").elements) {
        val obj = item as JsonObject
        state.conflicts.add(
            ConflictRecord(
                msg = obj.requireLong("msg"),
                index = obj.requireLong("index"),
                code = obj.requireString("code"),
                node = obj.getStringOrNull("node"),
                detail = obj.requireString("detail"),
            ),
        )
    }
    return state
}

fun foldStateFromCheckpoint(ckpt: SyncCheckpoint): FoldState =
    foldStateFromCanonicalJson(ckpt.state, lastFoldedMessageId = ckpt.upto)

private data class HintFields(
    val device: String?,
    val dseq: Long?,
    val opId: String?,
    val atNs: Long,
)

private fun extractHintFields(parsed: JsonObject?): HintFields {
    if (parsed == null) return HintFields(null, null, null, 0L)
    val device = (parsed["device"] as? JsonString)?.value
    val dseq = (parsed["dseq"] as? JsonInt)?.value?.takeIf { it >= 1L }
    val opId = (parsed["op_id"] as? JsonString)?.value
    val atNs = (parsed["at"] as? JsonInt)?.value?.takeIf { it != Long.MIN_VALUE } ?: 0L
    return HintFields(device, dseq, opId, atNs)
}

private fun decodeLossyUtf8(bytes: ByteArray): String =
    try {
        Charsets.UTF_8.newDecoder()
            .onMalformedInput(CodingErrorAction.REPLACE)
            .onUnmappableCharacter(CodingErrorAction.REPLACE)
            .decode(ByteBuffer.wrap(bytes))
            .toString()
    } catch (_: CharacterCodingException) {
        String(bytes, Charsets.UTF_8)
    }

private fun addConflict(
    state: FoldState,
    msgId: Long,
    opIndex: Int,
    code: String,
    nodeId: String?,
    detail: String,
) {
    state.conflicts.add(
        ConflictRecord(
            msg = msgId,
            index = opIndex.toLong(),
            code = code,
            node = nodeId,
            detail = detail,
        ),
    )
}

private fun addQuarantine(
    state: FoldState,
    messageId: Long,
    device: String?,
    dseq: Long?,
    opId: String?,
    reason: String,
    detail: String,
    bodyText: String,
    caption: String,
    recordedAtNs: Long,
    status: EventDispositionStatus,
) {
    state.quarantine.add(
        QuarantineRecord(
            messageId = messageId,
            device = device,
            dseq = dseq,
            opId = opId,
            reason = reason,
            detail = detail,
            body = bodyText,
            caption = caption,
            recordedAtNs = recordedAtNs,
        ),
    )
    state.dispositions[messageId] = EventDisposition(
        messageId = messageId,
        status = status,
        reason = reason,
        opId = opId,
        device = device,
        dseq = dseq,
    )
}

private fun activeSiblingKeys(state: FoldState, parentId: String?, excludeId: String): Set<String> {
    val keys = HashSet<String>()
    for ((oid, node) in state.nodes) {
        if (oid != excludeId && node.parentId == parentId && node.trashedAt == null) {
            keys.add(nameKey(node.name))
        }
    }
    return keys
}

private fun place(state: FoldState, nodeId: String, msgId: Long, opIndex: Int) {
    val node = state.nodes.getValue(nodeId)
    if (node.trashedAt != null) return
    val siblingKeys = activeSiblingKeys(state, node.parentId, nodeId)
    val origName = node.name
    if (nameKey(origName) !in siblingKeys) return
    var k = 2
    while (true) {
        val candidate = collisionCandidateName(origName, k)
        if (nameKey(candidate) !in siblingKeys) {
            node.name = candidate
            addConflict(
                state,
                msgId,
                opIndex,
                "name_conflict",
                nodeId,
                "original=$origName;final=$candidate",
            )
            return
        }
        k++
    }
}

private fun validateManifestSemantics(
    manifest: JsonObject,
    namespace: String,
    expectedNodeId: String? = null,
    expectedIntegrity: String? = null,
): String? {
    if (expectedNodeId != null && manifest.requireString("id") != expectedNodeId) {
        return "manifest_id_mismatch"
    }
    if (manifest.containsKey("import_key") && manifest.requireString("import_ns") != namespace) {
        return "import_ns_mismatch"
    }
    val storage = manifest["storage"]
    val isTelegram = storage is JsonString && storage.value == "telegram"
    val sha = manifest["sha256"]
    if (expectedIntegrity != null) {
        if (isTelegram && (expectedIntegrity != "unknown" || sha != JsonNull)) {
            return "integrity_mismatch"
        }
        if (!isTelegram && (expectedIntegrity != "known" || sha == JsonNull)) {
            return "integrity_mismatch"
        }
    }
    return null
}

private fun checkStructuralInvariants(state: FoldState): String? {
    val siblings = HashMap<Pair<String?, String>, String>()
    for ((nodeId, node) in state.nodes) {
        val parentId = node.parentId
        if (parentId != null) {
            val parent = state.nodes[parentId]
            if (parent == null || parent.kind != "folder") {
                return "I8_invalid_parent"
            }
        }
        val seen = HashSet<String>()
        seen.add(nodeId)
        var cursor = parentId
        while (cursor != null) {
            if (!seen.add(cursor)) return "I6_cycle"
            val parent = state.nodes[cursor] ?: return "I8_missing_ancestor"
            cursor = parent.parentId
        }
        if (node.trashedAt == null) {
            val key = parentId to nameKey(node.name)
            if (siblings.containsKey(key)) return "I7_name_collision"
            siblings[key] = nodeId
        }
    }
    return null
}

private fun createNodeRecord(
    nodeId: String,
    parentId: String?,
    kind: String,
    name: String,
    at: Long,
    opId: String,
    size: Long? = null,
    sha256: String? = null,
    mime: String? = null,
    sourceCreatedAt: Long? = null,
    sourceModifiedAt: Long? = null,
    telegramMessageAt: Long? = null,
    integrity: String? = null,
    manifest: JsonObject? = null,
): NodeState = NodeState(
    id = nodeId,
    parentId = parentId,
    kind = kind,
    name = name,
    size = size,
    sha256 = sha256,
    mime = mime,
    favorite = false,
    trashedAt = null,
    createdAt = at,
    modifiedAt = at,
    openedAt = null,
    sourceCreatedAt = sourceCreatedAt,
    sourceModifiedAt = sourceModifiedAt,
    telegramMessageAt = telegramMessageAt,
    integrity = integrity,
    manifest = manifest?.deepCopy(),
    rev = opId,
    contentRev = opId,
)

private fun applyMkdir(state: FoldState, event: SyncEvent, msgId: Long, opIndex: Int, op: JsonObject) {
    var targetId = op.requireString("node")
    if (targetId in state.nodes || targetId in state.tombstones) {
        val newId = deriveCollisionId(event.opId, opIndex)
        addConflict(state, msgId, opIndex, "id_collision", newId, "original=$targetId;final=$newId")
        targetId = newId
    }
    var parentId = op.getStringOrNull("parent")
    if (!state.validParent(parentId)) {
        val rescued = state.rescue(parentId)
        addConflict(
            state,
            msgId,
            opIndex,
            "created_relocated",
            targetId,
            "original_parent=${parentId ?: ""};final_parent=${rescued ?: ""}",
        )
        parentId = rescued
    }
    state.nodes[targetId] = createNodeRecord(
        nodeId = targetId,
        parentId = parentId,
        kind = "folder",
        name = op.requireString("name"),
        at = event.at,
        opId = event.opId,
    )
    place(state, targetId, msgId, opIndex)
}

private fun applyPutFile(
    state: FoldState,
    event: SyncEvent,
    msgId: Long,
    opIndex: Int,
    op: JsonObject,
    namespace: String,
) {
    val manifest = op.requireObject("manifest")
    val targetNode = op.requireString("node")
    val integrity = op.requireString("integrity")
    val reason = validateManifestSemantics(
        manifest = manifest,
        namespace = namespace,
        expectedNodeId = targetNode,
        expectedIntegrity = integrity,
    )
    if (reason != null) {
        addConflict(state, msgId, opIndex, "invalid_manifest", targetNode, reason)
        return
    }
    var targetId = targetNode
    if (targetId in state.nodes || targetId in state.tombstones) {
        val newId = deriveCollisionId(event.opId, opIndex)
        addConflict(state, msgId, opIndex, "id_collision", newId, "original=$targetId;final=$newId")
        targetId = newId
    }
    var parentId = op.getStringOrNull("parent")
    if (!state.validParent(parentId)) {
        val rescued = state.rescue(parentId)
        addConflict(
            state,
            msgId,
            opIndex,
            "created_relocated",
            targetId,
            "original_parent=${parentId ?: ""};final_parent=${rescued ?: ""}",
        )
        parentId = rescued
    }
    state.nodes[targetId] = createNodeRecord(
        nodeId = targetId,
        parentId = parentId,
        kind = "file",
        name = op.requireString("name"),
        at = event.at,
        opId = event.opId,
        size = manifest.requireLong("size"),
        sha256 = manifest.getStringOrNull("sha256"),
        mime = op.getStringOrNull("mime"),
        sourceCreatedAt = manifest.getLongOrNull("src_created_ns"),
        sourceModifiedAt = manifest.getLongOrNull("src_modified_ns"),
        telegramMessageAt = op.getLongOrNull("telegram_message_at"),
        integrity = integrity,
        manifest = manifest,
    )
    place(state, targetId, msgId, opIndex)
}

private fun createConflictCopy(
    state: FoldState,
    event: SyncEvent,
    msgId: Long,
    opIndex: Int,
    parentId: String?,
    baseName: String,
    mime: String?,
    manifest: JsonObject,
    detail: String,
) {
    val conflictId = deriveConflictId(event.opId, opIndex)
    val targetParent = if (state.validParent(parentId)) parentId else state.rescue(parentId)
    val copyName = conflictCopyName(baseName, event.device)
    val isTelegram = manifest.getStringOrNull("storage") == "telegram"
    val integrity = if (isTelegram) "unknown" else "known"
    state.nodes[conflictId] = createNodeRecord(
        nodeId = conflictId,
        parentId = targetParent,
        kind = "file",
        name = copyName,
        at = event.at,
        opId = event.opId,
        size = manifest.requireLong("size"),
        sha256 = manifest.getStringOrNull("sha256"),
        mime = mime,
        sourceCreatedAt = manifest.getLongOrNull("src_created_ns"),
        sourceModifiedAt = manifest.getLongOrNull("src_modified_ns"),
        telegramMessageAt = manifest.getLongOrNull("telegram_date"),
        integrity = integrity,
        manifest = manifest,
    )
    place(state, conflictId, msgId, opIndex)
    addConflict(state, msgId, opIndex, "content_conflict", conflictId, detail)
}

private fun applySetContent(
    state: FoldState,
    event: SyncEvent,
    msgId: Long,
    opIndex: Int,
    op: JsonObject,
    namespace: String,
) {
    val manifest = op.requireObject("manifest")
    val nodeId = op.requireString("node")
    val reason = validateManifestSemantics(manifest, namespace = namespace)
    if (reason != null) {
        addConflict(state, msgId, opIndex, "invalid_manifest", nodeId, reason)
        return
    }
    val existing = state.nodes[nodeId]
    if (existing != null) {
        if (existing.kind != "file") {
            addConflict(state, msgId, opIndex, "content_conflict", nodeId, "target_not_file")
            return
        }
        if (existing.contentRev == op.requireString("expect")) {
            existing.size = manifest.requireLong("size")
            existing.sha256 = manifest.getStringOrNull("sha256")
            existing.integrity = if (manifest.getStringOrNull("storage") == "telegram") "unknown" else "known"
            existing.manifest = manifest.deepCopy()
            manifest.getLongOrNull("src_created_ns")?.let { existing.sourceCreatedAt = it }
            manifest.getLongOrNull("src_modified_ns")?.let { existing.sourceModifiedAt = it }
            existing.rev = event.opId
            existing.contentRev = event.opId
            existing.modifiedAt = event.at
            return
        }
        createConflictCopy(
            state = state,
            event = event,
            msgId = msgId,
            opIndex = opIndex,
            parentId = existing.parentId,
            baseName = existing.name,
            mime = existing.mime,
            manifest = manifest,
            detail = "target=$nodeId;reason=content_rev_mismatch",
        )
        return
    }

    var baseName = "${nodeId.substring(0, 8)}.bin"
    val manifestName = manifest["name"]
    if (manifestName is JsonString) {
        try {
            baseName = validateName(manifestName.value)
        } catch (_: VaultError) {
            // fallback para nome sintético
        }
    }
    val tomb = state.tombstones[nodeId]
    val rawParent = tomb?.parent
    val detail = if (tomb != null) {
        "target=$nodeId;reason=target_removed"
    } else {
        "target=$nodeId;reason=target_missing"
    }
    createConflictCopy(
        state = state,
        event = event,
        msgId = msgId,
        opIndex = opIndex,
        parentId = state.rescue(rawParent),
        baseName = baseName,
        mime = null,
        manifest = manifest,
        detail = detail,
    )
}

private fun applyMove(state: FoldState, event: SyncEvent, msgId: Long, opIndex: Int, op: JsonObject) {
    val nodeId = op.requireString("node")
    val node = state.nodes[nodeId]
    if (node == null) {
        addConflict(state, msgId, opIndex, "target_removed", nodeId, "move")
        return
    }
    val dest = op.getStringOrNull("parent")
    if (dest != null) {
        val reason = when {
            dest in state.tombstones -> "dest_removed"
            dest !in state.nodes -> "dest_missing"
            state.nodes.getValue(dest).kind != "folder" -> "dest_not_folder"
            state.isInSubtree(nodeId, dest) -> "cycle"
            !state.active(dest) -> "dest_trashed"
            else -> null
        }
        if (reason != null) {
            addConflict(state, msgId, opIndex, "move_rejected", nodeId, reason)
            return
        }
    }
    node.parentId = dest
    node.rev = event.opId
    node.modifiedAt = event.at
    place(state, nodeId, msgId, opIndex)
}

private fun applyPurge(state: FoldState, msgId: Long, opIndex: Int, op: JsonObject) {
    val nodesList = op.requireArray("nodes").elements.map { (it as JsonString).value }
    val expectObj = op.requireObject("expect")
    val nodeSet = nodesList.toSet()

    // 1 e 2: todos existem em nodes (não tombstone) e rev coincide com expect
    for (nid in nodesList) {
        val node = state.nodes[nid]
        if (node == null || nid in state.tombstones) {
            addConflict(state, msgId, opIndex, "purge_stale", nid, "missing_or_removed")
            return
        }
        val expectedRev = (expectObj[nid] as? JsonString)?.value
        if (node.rev != expectedRev) {
            addConflict(state, msgId, opIndex, "purge_stale", nid, "rev_mismatch")
            return
        }
    }

    // 3: conjunto fechado por descendentes
    for ((oid, node) in state.nodes) {
        if (oid !in nodeSet && node.parentId in nodeSet) {
            addConflict(state, msgId, opIndex, "purge_stale", oid, "open_descendant")
            return
        }
    }

    // 4: todo ID está na lixeira por trashed_at próprio ou ancestral do conjunto
    fun trashedInSet(nid: String): Boolean {
        val seen = HashSet<String>()
        var current: String? = nid
        while (current != null && current in nodeSet) {
            if (!seen.add(current)) return false
            val node = state.nodes.getValue(current)
            if (node.trashedAt != null) return true
            current = node.parentId
        }
        return false
    }

    for (nid in nodesList) {
        if (!trashedInSet(nid)) {
            addConflict(state, msgId, opIndex, "purge_stale", nid, "not_trashed")
            return
        }
    }

    // Aplicação atômica
    for (nid in nodesList) {
        val removed = state.nodes.remove(nid)!!
        val manifest = removed.manifest
        val volumes = if (manifest != null) {
            manifest.requireArray("volumes").elements.map { elem ->
                (elem as JsonObject).fields.getValue("msg")
            }
        } else {
            emptyList()
        }
        state.tombstones[nid] = TombstoneRecord(
            msg = msgId,
            parent = removed.parentId,
            volumes = volumes,
        )
    }
}

private fun applyOperation(
    state: FoldState,
    event: SyncEvent,
    msgId: Long,
    opIndex: Int,
    op: JsonObject,
    namespace: String,
) {
    when (op.requireString("op")) {
        "hello" -> state.deviceLabels[event.device] = op.requireString("label")
        "mkdir" -> applyMkdir(state, event, msgId, opIndex, op)
        "put_file" -> applyPutFile(state, event, msgId, opIndex, op, namespace)
        "set_content" -> applySetContent(state, event, msgId, opIndex, op, namespace)
        "rename" -> {
            val nodeId = op.requireString("node")
            val node = state.nodes[nodeId]
            if (node == null) {
                addConflict(state, msgId, opIndex, "target_removed", nodeId, "rename")
                return
            }
            node.name = op.requireString("name")
            node.rev = event.opId
            node.modifiedAt = event.at
            place(state, nodeId, msgId, opIndex)
        }
        "move" -> applyMove(state, event, msgId, opIndex, op)
        "trash" -> {
            val nodeId = op.requireString("node")
            val node = state.nodes[nodeId]
            if (node == null) {
                addConflict(state, msgId, opIndex, "target_removed", nodeId, "trash")
                return
            }
            if (node.trashedAt == null) {
                node.trashedAt = event.at
                node.rev = event.opId
                node.modifiedAt = event.at
            }
        }
        "restore" -> {
            val nodeId = op.requireString("node")
            val node = state.nodes[nodeId]
            if (node == null) {
                addConflict(state, msgId, opIndex, "target_removed", nodeId, "restore")
                return
            }
            if (node.trashedAt == null && state.active(nodeId)) return
            node.trashedAt = null
            if (!state.validParent(node.parentId)) {
                val originalParent = node.parentId
                val rescued = state.rescue(originalParent)
                node.parentId = rescued
                addConflict(
                    state,
                    msgId,
                    opIndex,
                    "restored_relocated",
                    nodeId,
                    "original_parent=${originalParent ?: ""};final_parent=${rescued ?: ""}",
                )
            }
            node.rev = event.opId
            node.modifiedAt = event.at
            place(state, nodeId, msgId, opIndex)
        }
        "favorite" -> {
            val nodeId = op.requireString("node")
            val node = state.nodes[nodeId]
            if (node == null) {
                addConflict(state, msgId, opIndex, "target_removed", nodeId, "favorite")
                return
            }
            node.favorite = op.requireBool("value")
            node.rev = event.opId
        }
        "open" -> {
            val nodeId = op.requireString("node")
            val node = state.nodes[nodeId]
            if (node == null) {
                addConflict(state, msgId, opIndex, "target_removed", nodeId, "open")
                return
            }
            node.openedAt = event.at
            node.rev = event.opId
        }
        "record_hash" -> {
            val nodeId = op.requireString("node")
            val node = state.nodes[nodeId]
            if (node == null) {
                addConflict(state, msgId, opIndex, "target_removed", nodeId, "record_hash")
                return
            }
            val incomingSha = op.requireString("sha256")
            if (node.kind == "file" && node.contentRev == op.requireString("expect")) {
                when {
                    node.integrity == "unknown" -> {
                        node.sha256 = incomingSha
                        node.integrity = "recorded"
                        node.rev = event.opId
                        node.modifiedAt = event.at
                    }
                    (node.integrity == "recorded" || node.integrity == "known") && node.sha256 != incomingSha -> {
                        addConflict(
                            state,
                            msgId,
                            opIndex,
                            "hash_conflict",
                            nodeId,
                            "existing=${node.sha256 ?: ""};incoming=$incomingSha",
                        )
                    }
                }
            }
        }
        "purge" -> applyPurge(state, msgId, opIndex, op)
        "ack" -> {
            val dev = state.devices[event.device]
            if (dev != null) {
                dev.ackBase = maxOf(dev.ackBase, event.base)
            }
        }
        "writer" -> state.writer = op.requireString("device")
        "mode" -> state.mode = op.requireString("value")
        "retire" -> {
            val target = state.devices[op.requireString("device")]
            if (target != null) {
                target.status = "retired"
            }
        }
        "abandon_upload" -> return
    }
}

private data class DeduplicatedEvent(
    val messageId: Long,
    val caption: String,
    val rawBytes: ByteArray,
    val bodyText: String,
)

private fun dedupeAndSortEvents(events: List<RawConfirmedEvent>): List<DeduplicatedEvent> {
    val seen = HashMap<Long, DeduplicatedEvent>(events.size)
    for (ev in events) {
        if (ev.messageId <= 0L) {
            throw VaultError("integrity", "message_id inválido na dobra.")
        }
        val existing = seen[ev.messageId]
        if (existing != null) {
            if (existing.caption != ev.caption || !existing.rawBytes.contentEquals(ev.body)) {
                throw VaultError(
                    "integrity",
                    "Duas mensagens distintas para o mesmo message_id=${ev.messageId}.",
                )
            }
            continue
        }
        seen[ev.messageId] = DeduplicatedEvent(
            messageId = ev.messageId,
            caption = ev.caption,
            rawBytes = ev.body,
            bodyText = decodeLossyUtf8(ev.body),
        )
    }
    return seen.keys.sorted().map { seen.getValue(it) }
}

fun foldEvents(
    events: List<RawConfirmedEvent>,
    namespace: String,
    chatId: Long,
    fenceMessageId: Long = 1L,
    genesis: FoldState? = null,
): FoldState {
    if (fenceMessageId < 1L) {
        throw VaultError("integrity", "fence_message_id inválido.")
    }
    val state = genesis?.clone() ?: emptyGenesis()
    val ordered = dedupeAndSortEvents(events)

    for ((msgId, caption, rawBytes, bodyText) in ordered) {
        if (state.readOnlyReason?.startsWith("invariant_violation:") == true) {
            break
        }

        // Isolamento de namespace (I16): eventos ev válidos de outro namespace são ignorados.
        val capHint = parseCaption(caption)
        if (capHint != null) {
            val hintT = capHint["t"]
            val hintNs = capHint["ns"]
            if (hintT is JsonString && hintT.value == "ev" && hintNs is JsonString && hintNs.value != namespace) {
                continue
            }
        }

        state.lastFoldedMessageId = maxOf(state.lastFoldedMessageId, msgId)

        var parsed: JsonObject? = null
        val event: SyncEvent = try {
            val cap = verifyCaption(
                caption = caption,
                rawBody = rawBytes,
                expectedKind = "ev",
                expectedNs = namespace,
            )
            parsed = CanonicalJson.decode(rawBytes)
            val validated = validateEvent(parsed, chatId = chatId)
            if (validated.ns != namespace || cap.requireString("u") != validated.opId) {
                throw VaultError("integrity", "Namespace ou op_id divergente da legenda.")
            }
            validated
        } catch (exc: VaultError) {
            val hint = extractHintFields(parsed)
            if (exc.code == "unsupported_op") {
                state.readOnlyReason = "unsupported_op"
                addQuarantine(
                    state = state,
                    messageId = msgId,
                    device = hint.device,
                    dseq = hint.dseq,
                    opId = hint.opId,
                    reason = "unsupported_op",
                    detail = exc.message ?: "",
                    bodyText = bodyText,
                    caption = caption,
                    recordedAtNs = hint.atNs,
                    status = "quarantined",
                )
            } else {
                addQuarantine(
                    state = state,
                    messageId = msgId,
                    device = hint.device,
                    dseq = hint.dseq,
                    opId = hint.opId,
                    reason = "invalid_event",
                    detail = "${exc.code}: ${exc.message ?: ""}",
                    bodyText = bodyText,
                    caption = caption,
                    recordedAtNs = hint.atNs,
                    status = "invalid",
                )
            }
            continue
        }

        // §6.2.2: deduplicação idempotente por op_id
        if (event.opId in state.consumedOpIds) {
            state.dispositions[msgId] = EventDisposition(
                messageId = msgId,
                status = "duplicate",
                reason = "duplicate_op_id",
                opId = event.opId,
                device = event.device,
                dseq = event.dseq,
            )
            continue
        }

        // §6.2.5: âncora causal F <= base < message_id
        if (!(fenceMessageId <= event.base && event.base < msgId)) {
            addQuarantine(
                state = state,
                messageId = msgId,
                device = event.device,
                dseq = event.dseq,
                opId = event.opId,
                reason = "invalid_event",
                detail = "invalid_base=${event.base};fence=$fenceMessageId;msg=$msgId",
                bodyText = bodyText,
                caption = caption,
                recordedAtNs = event.at,
                status = "invalid",
            )
            continue
        }

        // §6.2.3 e §6.2.4: admissão de dispositivo, sequência e fork
        val isNewDevice = event.device !in state.devices
        if (isNewDevice) {
            if (!(event.dseq == 1L &&
                    event.dprev.isEmpty() &&
                    event.ops.size == 1 &&
                    event.ops[0].requireString("op") == "hello")
            ) {
                addQuarantine(
                    state = state,
                    messageId = msgId,
                    device = event.device,
                    dseq = event.dseq,
                    opId = event.opId,
                    reason = "unknown_device",
                    detail = "expected_hello_dseq_1",
                    bodyText = bodyText,
                    caption = caption,
                    recordedAtNs = event.at,
                    status = "quarantined",
                )
                continue
            }
        } else {
            val dev = state.devices.getValue(event.device)
            val status = dev.status
            if (status == "quarantined" || status == "forked" || status == "retired") {
                val reason = when (status) {
                    "forked" -> "device_fork"
                    "retired" -> "device_retired"
                    else -> "device_quarantined"
                }
                addQuarantine(
                    state = state,
                    messageId = msgId,
                    device = event.device,
                    dseq = event.dseq,
                    opId = event.opId,
                    reason = reason,
                    detail = "device_status=$status",
                    bodyText = bodyText,
                    caption = caption,
                    recordedAtNs = event.at,
                    status = "quarantined",
                )
                continue
            }
            if (event.dseq <= dev.dseq) {
                val recordedOp = state.deviceOpHistory[event.device to event.dseq]
                if (recordedOp == event.opId) {
                    state.dispositions[msgId] = EventDisposition(
                        messageId = msgId,
                        status = "duplicate",
                        reason = "duplicate_device_dseq",
                        opId = event.opId,
                        device = event.device,
                        dseq = event.dseq,
                    )
                    continue
                }
                dev.status = "forked"
                val detail = "device=${event.device};dseq=${event.dseq};existing=${recordedOp ?: ""};incoming=${event.opId}"
                addConflict(state, msgId, 0, "device_fork", null, detail)
                addQuarantine(
                    state = state,
                    messageId = msgId,
                    device = event.device,
                    dseq = event.dseq,
                    opId = event.opId,
                    reason = "device_fork",
                    detail = detail,
                    bodyText = bodyText,
                    caption = caption,
                    recordedAtNs = event.at,
                    status = "quarantined",
                )
                continue
            }
            if (event.dseq > dev.dseq + 1L || event.dprev != dev.lastOp) {
                dev.status = "quarantined"
                val detail = "expected_dseq=${dev.dseq + 1L};got_dseq=${event.dseq};expected_dprev=${dev.lastOp};got_dprev=${event.dprev}"
                addQuarantine(
                    state = state,
                    messageId = msgId,
                    device = event.device,
                    dseq = event.dseq,
                    opId = event.opId,
                    reason = "device_gap",
                    detail = detail,
                    bodyText = bodyText,
                    caption = caption,
                    recordedAtNs = event.at,
                    status = "quarantined",
                )
                continue
            }
        }

        // §6.2.6: em mode=single, apenas writer pode executar ops fora de hello/ack/writer
        if (state.mode == "single" &&
            event.device != state.writer &&
            event.ops.any { it.requireString("op") !in WRITER_EXEMPT_OPS }
        ) {
            addQuarantine(
                state = state,
                messageId = msgId,
                device = event.device,
                dseq = event.dseq,
                opId = event.opId,
                reason = "not_writer",
                detail = "writer=${state.writer ?: ""};sender=${event.device}",
                bodyText = bodyText,
                caption = caption,
                recordedAtNs = event.at,
                status = "quarantined",
            )
            continue
        }

        // §6.2.8: registra dispositivo antes das ops e aplica em ordem
        if (isNewDevice) {
            state.devices[event.device] = DeviceRecord(
                helloMsg = msgId,
                dseq = 1L,
                lastOp = event.opId,
                ackBase = 0L,
                status = "active",
            )
        } else {
            val dev = state.devices.getValue(event.device)
            dev.dseq = event.dseq
            dev.lastOp = event.opId
        }

        for ((opIndex, op) in event.ops.withIndex()) {
            applyOperation(state, event, msgId, opIndex, op, namespace)
        }

        state.consumedOpIds.add(event.opId)
        state.deviceOpHistory[event.device to event.dseq] = event.opId
        state.dispositions[msgId] = EventDisposition(
            messageId = msgId,
            status = "applied",
            opId = event.opId,
            device = event.device,
            dseq = event.dseq,
        )

        // §6.3: verificação obrigatória de I6, I7 e I8 após cada evento
        val violation = checkStructuralInvariants(state)
        if (violation != null) {
            state.readOnlyReason = "invariant_violation:$violation"
            break
        }
    }

    return state
}

fun projectWithOutbox(
    canonical: FoldState,
    outbox: List<OutboxEntry>,
    namespace: String,
    chatId: Long,
    fenceMessageId: Long = 1L,
): FoldState {
    val pending = outbox.filter { it.state != "confirmed" }.sortedBy { it.dseq }
    var cursor = maxOf(canonical.lastFoldedMessageId, fenceMessageId)
    val syntheticEvents = ArrayList<RawConfirmedEvent>(pending.size)
    for (entry in pending) {
        if (entry.opId in canonical.consumedOpIds) continue
        var baseHint = 0L
        try {
            val parsed = CanonicalJson.decode(entry.body)
            val rawBase = parsed["base"]
            if (rawBase is JsonInt && rawBase.value >= 1L) {
                baseHint = rawBase.value
            }
        } catch (_: VaultError) {
            // mantém 0L
        }
        val syntheticMsgId = maxOf(cursor, baseHint) + 1L
        cursor = syntheticMsgId
        syntheticEvents.add(
            RawConfirmedEvent(
                messageId = syntheticMsgId,
                caption = entry.caption,
                body = entry.body,
            ),
        )
    }
    if (syntheticEvents.isEmpty()) {
        return canonical.clone()
    }
    return foldEvents(
        events = syntheticEvents,
        namespace = namespace,
        chatId = chatId,
        fenceMessageId = fenceMessageId,
        genesis = canonical,
    )
}
