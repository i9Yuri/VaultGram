package com.vaultgram.core

import java.security.MessageDigest

const val CAPTION_PREFIX = "VG1 "

private val NAMESPACE_REGEX = Regex("^[a-z0-9_-]{1,40}$")
private val ID_REGEX = Regex("^[0-9a-f]{32}$")
private val HEX64_REGEX = Regex("^[0-9a-f]{64}$")

val SYNC_MODES = setOf("single", "multi")
val DEVICE_STATUSES = setOf("active", "quarantined", "forked", "retired")
private val SIMPLE_NODE_OPS = setOf("trash", "restore", "open", "abandon_upload")
private val DEVICE_TARGET_OPS = setOf("writer", "retire")
private val STATE_KEYS = setOf("conflicts", "devices", "mode", "nodes", "tombstones", "writer")
internal val STATE_NODE_KEYS = setOf(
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
)
private val TOMBSTONE_KEYS = setOf("msg", "parent", "volumes")
private val DEVICE_RECORD_KEYS = setOf("hello_msg", "dseq", "last_op", "ack_base", "status")
private val CONFLICT_KEYS = setOf("msg", "index", "code", "node", "detail")
private val EVENT_KEYS = setOf("v", "t", "ns", "op_id", "device", "dseq", "dprev", "base", "at", "ops")
private val CHECKPOINT_KEYS = setOf("v", "t", "ns", "op_id", "device", "upto", "fence", "state", "state_hash")
private val FENCE_KEYS = setOf("v", "seq", "prev", "token", "op", "device", "genesis_hash")
private val CAPTION_META_KEYS = setOf("v", "t", "ns", "u", "h")

private val OP_HELLO_KEYS = setOf("op", "label")
private val OP_MKDIR_KEYS = setOf("op", "node", "parent", "name")
private val OP_PUT_FILE_KEYS = setOf(
    "op", "node", "parent", "name", "mime", "manifest", "integrity", "telegram_message_at",
)
private val OP_SET_CONTENT_KEYS = setOf("op", "node", "expect", "manifest")
private val OP_RENAME_KEYS = setOf("op", "node", "name")
private val OP_MOVE_KEYS = setOf("op", "node", "parent")
private val OP_SIMPLE_NODE_KEYS = setOf("op", "node")
private val OP_FAVORITE_KEYS = setOf("op", "node", "value")
private val OP_RECORD_HASH_KEYS = setOf("op", "node", "expect", "sha256")
private val OP_PURGE_KEYS = setOf("op", "nodes", "expect")
private val OP_ACK_KEYS = setOf("op")
private val OP_DEVICE_KEYS = setOf("op", "device")
private val OP_MODE_KEYS = setOf("op", "value")

private const val HEX_CHARS = "0123456789abcdef"

fun isNamespace(value: String): Boolean = NAMESPACE_REGEX.matches(value)

fun isId(value: String): Boolean = ID_REGEX.matches(value)

fun isHex64(value: String): Boolean = HEX64_REGEX.matches(value)

fun isInt64(value: JsonValue?): Boolean = value is JsonInt && value.value != Long.MIN_VALUE

fun isPositiveInt64(value: JsonValue?): Boolean = value is JsonInt && value.value >= 1L

fun isNonNegInt64(value: JsonValue?): Boolean = value is JsonInt && value.value >= 0L

private fun isOptionalId(value: JsonValue?): Boolean =
    value == JsonNull || (value is JsonString && isId(value.value))

private fun requireExactKeys(obj: JsonObject, expected: Set<String>, label: String) {
    if (obj.fields.keys != expected) {
        throw VaultError("integrity", "Campos inválidos em $label.")
    }
}

fun bytesToHex(bytes: ByteArray): String {
    val chars = CharArray(bytes.size * 2)
    for (i in bytes.indices) {
        val v = bytes[i].toInt() and 0xFF
        chars[i * 2] = HEX_CHARS[v ushr 4]
        chars[i * 2 + 1] = HEX_CHARS[v and 0x0F]
    }
    return String(chars)
}

fun sha256Hex(raw: ByteArray): String {
    val digest = MessageDigest.getInstance("SHA-256").digest(raw)
    return bytesToHex(digest)
}

fun derive(tag: String, opId: String, k: Int): String {
    if (tag.isEmpty() || !isAsciiString(tag) || tag.contains(':') || hasIsolatedSurrogate(tag)) {
        throw VaultError("integrity", "Tag de derivação inválida.")
    }
    if (!isId(opId)) {
        throw VaultError("integrity", "op_id inválido para derivação.")
    }
    if (k < 0) {
        throw VaultError("integrity", "Índice k inválido para derivação.")
    }
    val raw = "vaultgram:$tag:$opId:$k".toByteArray(Charsets.UTF_8)
    return sha256Hex(raw).substring(0, 32)
}

fun deriveCollisionId(opId: String, k: Int): String = derive("collision", opId, k)

fun deriveConflictId(opId: String, k: Int): String = derive("conflict", opId, k)

fun computeImportKey(chatId: Long, messageId: Long, uniqueId: String): String {
    val payload = JsonObject(
        mapOf(
            "chat_id" to JsonInt(chatId),
            "message_id" to JsonInt(messageId),
            "unique_id" to JsonString(uniqueId),
        ),
    )
    return sha256Hex(CanonicalJson.encode(payload).toByteArray(Charsets.UTF_8))
}

fun volumeCaption(uploadUuid: String, index: Int, total: Int, sha256: String): String {
    // Ordem de inserção preservada byte a byte: v, u, i, n, h (src/vaultgram/poc/events.py:build_caption)
    return CAPTION_PREFIX + CanonicalJson.encodeOrdered(
        listOf(
            "v" to JsonInt(STORAGE_PROTOCOL_VERSION.toLong()),
            "u" to JsonString(uploadUuid),
            "i" to JsonInt(index.toLong()),
            "n" to JsonInt(total.toLong()),
            "h" to JsonString(sha256),
        ),
    )
}

fun copyCaption(namespace: String, nodeId: String, index: Int, importKey: String): String {
    val payload = JsonObject(
        mapOf(
            "v" to JsonInt(STORAGE_PROTOCOL_VERSION.toLong()),
            "t" to JsonString("copy"),
            "ns" to JsonString(namespace),
            "u" to JsonString(nodeId),
            "i" to JsonInt(index.toLong()),
            "h" to JsonString(importKey),
        ),
    )
    return CAPTION_PREFIX + CanonicalJson.encode(payload)
}

fun metadataCaption(kind: String, namespace: String, key: String, digest: String): String {
    val payload = JsonObject(
        mapOf(
            "v" to JsonInt(STORAGE_PROTOCOL_VERSION.toLong()),
            "t" to JsonString(kind),
            "ns" to JsonString(namespace),
            "u" to JsonString(key),
            "h" to JsonString(digest),
        ),
    )
    return CAPTION_PREFIX + CanonicalJson.encode(payload)
}

fun manifestCaption(namespace: String, nodeId: String, digest: String): String =
    metadataCaption("manifest", namespace, nodeId, digest)

fun opsCaption(namespace: String, key: String, digest: String): String =
    metadataCaption("ops", namespace, key, digest)

fun snapshotCaption(namespace: String, key: String, digest: String): String =
    metadataCaption("snapshot", namespace, key, digest)

fun storageCaption(namespace: String, key: String, digest: String): String =
    metadataCaption("storage", namespace, key, digest)

fun eventCaption(namespace: String, opId: String, digest: String): String {
    if (!isNamespace(namespace) || !isId(opId) || !isHex64(digest)) {
        throw VaultError("integrity", "Parâmetros inválidos para legenda de evento.")
    }
    return metadataCaption("ev", namespace, opId, digest)
}

fun checkpointCaption(namespace: String, upto: Long, opId: String, digest: String): String {
    if (!isNamespace(namespace) || upto < 1L || !isId(opId) || !isHex64(digest)) {
        throw VaultError("integrity", "Parâmetros inválidos para legenda de checkpoint.")
    }
    return metadataCaption("ckpt", namespace, "$upto-$opId", digest)
}

fun fenceCaption(namespace: String, seq: Long, token: String, digest: String): String {
    if (!isNamespace(namespace) || seq < 1L || !isId(token) || !isHex64(digest)) {
        throw VaultError("integrity", "Parâmetros inválidos para legenda de barreira.")
    }
    return metadataCaption("ops", namespace, "$seq-$token", digest)
}

fun parseCaption(caption: String): JsonObject? {
    if (!caption.startsWith(CAPTION_PREFIX)) return null
    val parsed = try {
        CanonicalJson.decode(caption.substring(CAPTION_PREFIX.length))
    } catch (_: VaultError) {
        return null
    }
    val version = parsed["v"]
    return if (version is JsonInt && version.value == STORAGE_PROTOCOL_VERSION.toLong()) parsed else null
}

private fun parsePositiveAsciiDigits(raw: String): Long? {
    if (raw.isEmpty() || !raw.all { it in '0'..'9' }) return null
    val parsed = raw.toLongOrNull() ?: return null
    return if (parsed >= 1L) parsed else null
}

fun verifyCaption(
    caption: String,
    rawBody: ByteArray,
    expectedKind: String,
    expectedNs: String,
): JsonObject {
    if (rawBody.isEmpty() || rawBody.size > MAX_METADATA_BYTES) {
        throw VaultError("integrity", "Tamanho do corpo fora dos limites.")
    }
    val cap = parseCaption(caption) ?: throw VaultError("integrity", "Legenda VG1 inválida.")
    if (cap.fields.keys != CAPTION_META_KEYS) {
        throw VaultError("integrity", "Chaves inesperadas na legenda VG1.")
    }
    val v = cap["v"]
    val t = cap["t"]
    val ns = cap["ns"]
    val h = cap["h"]
    val u = cap["u"]
    if (v !is JsonInt || v.value != STORAGE_PROTOCOL_VERSION.toLong() || t !is JsonString || t.value != expectedKind) {
        throw VaultError("integrity", "Tipo ou versão da legenda divergente.")
    }
    if (ns !is JsonString || ns.value != expectedNs || !isNamespace(expectedNs)) {
        throw VaultError("integrity", "Namespace da legenda divergente.")
    }
    val digest = sha256Hex(rawBody)
    if (h !is JsonString || h.value != digest) {
        throw VaultError("integrity", "Hash do corpo diverge da legenda.")
    }
    if (u !is JsonString) {
        throw VaultError("integrity", "Identificador u da legenda inválido.")
    }
    val recomposed = when (expectedKind) {
        "ev" -> eventCaption(expectedNs, u.value, digest)
        "ckpt" -> {
            val sep = u.value.indexOf('-')
            if (sep <= 0) throw VaultError("integrity", "Identificador u de checkpoint inválido.")
            val upto = parsePositiveAsciiDigits(u.value.substring(0, sep))
                ?: throw VaultError("integrity", "Identificador u de checkpoint inválido.")
            checkpointCaption(expectedNs, upto, u.value.substring(sep + 1), digest)
        }
        "ops" -> {
            val sep = u.value.indexOf('-')
            if (sep <= 0) throw VaultError("integrity", "Identificador u de barreira inválido.")
            val seq = parsePositiveAsciiDigits(u.value.substring(0, sep))
                ?: throw VaultError("integrity", "Identificador u de barreira inválido.")
            fenceCaption(expectedNs, seq, u.value.substring(sep + 1), digest)
        }
        else -> throw VaultError("integrity", "Tipo de legenda não suportado.")
    }
    if (caption != recomposed) {
        throw VaultError("integrity", "Legenda não está na forma canônica esperada.")
    }
    return cap
}

data class SyncEvent(
    val v: Int,
    val t: String,
    val ns: String,
    val opId: String,
    val device: String,
    val dseq: Long,
    val dprev: String,
    val base: Long,
    val at: Long,
    val ops: List<JsonObject>,
) {
    fun toJsonObject(): JsonObject = JsonObject(
        mapOf(
            "v" to JsonInt(v.toLong()),
            "t" to JsonString(t),
            "ns" to JsonString(ns),
            "op_id" to JsonString(opId),
            "device" to JsonString(device),
            "dseq" to JsonInt(dseq),
            "dprev" to JsonString(dprev),
            "base" to JsonInt(base),
            "at" to JsonInt(at),
            "ops" to JsonArray(ops.map { it.deepCopy() }),
        ),
    )
}

data class SyncCheckpoint(
    val v: Int,
    val t: String,
    val ns: String,
    val opId: String,
    val device: String,
    val upto: Long,
    val fence: Long,
    val state: JsonObject,
    val stateHash: String,
) {
    fun toJsonObject(): JsonObject = JsonObject(
        mapOf(
            "v" to JsonInt(v.toLong()),
            "t" to JsonString(t),
            "ns" to JsonString(ns),
            "op_id" to JsonString(opId),
            "device" to JsonString(device),
            "upto" to JsonInt(upto),
            "fence" to JsonInt(fence),
            "state" to state.deepCopy(),
            "state_hash" to JsonString(stateHash),
        ),
    )
}

data class SyncFence(
    val v: Int,
    val seq: Long,
    val prev: String,
    val token: String,
    val op: String,
    val device: String,
    val genesisHash: String,
) {
    fun toJsonObject(): JsonObject = JsonObject(
        mapOf(
            "v" to JsonInt(v.toLong()),
            "seq" to JsonInt(seq),
            "prev" to JsonString(prev),
            "token" to JsonString(token),
            "op" to JsonString(op),
            "device" to JsonString(device),
            "genesis_hash" to JsonString(genesisHash),
        ),
    )
}

fun validateOperation(raw: JsonValue, chatId: Long? = null): JsonObject {
    if (raw !is JsonObject) {
        throw VaultError("integrity", "Operação inválida.")
    }
    val opVal = raw["op"]
    if (opVal !is JsonString) {
        throw VaultError("integrity", "Operação inválida.")
    }
    when (val op = opVal.value) {
        "hello" -> {
            requireExactKeys(raw, OP_HELLO_KEYS, "op hello")
            val label = raw["label"]
            if (label !is JsonString ||
                hasIsolatedSurrogate(label.value) ||
                codePointLength(label.value) > MAX_LABEL_CODEPOINTS
            ) {
                throw VaultError("integrity", "Label de hello inválido.")
            }
        }
        "mkdir" -> {
            requireExactKeys(raw, OP_MKDIR_KEYS, "op mkdir")
            val node = raw["node"]
            if (node !is JsonString || !isId(node.value) || !isOptionalId(raw["parent"])) {
                throw VaultError("integrity", "Identificadores inválidos em mkdir.")
            }
            val name = raw["name"]
            if (name !is JsonString) throw VaultError("invalid_name", "Nome inválido.")
            validateName(name.value)
        }
        "put_file" -> {
            requireExactKeys(raw, OP_PUT_FILE_KEYS, "op put_file")
            val node = raw["node"]
            if (node !is JsonString || !isId(node.value) || !isOptionalId(raw["parent"])) {
                throw VaultError("integrity", "Identificadores inválidos em put_file.")
            }
            val name = raw["name"]
            if (name !is JsonString) throw VaultError("invalid_name", "Nome inválido.")
            validateName(name.value)
            val mime = raw["mime"]
            if (mime != JsonNull && (mime !is JsonString || hasIsolatedSurrogate(mime.value))) {
                throw VaultError("integrity", "MIME inválido em put_file.")
            }
            val integrity = raw["integrity"]
            if (integrity !is JsonString || (integrity.value != "known" && integrity.value != "unknown")) {
                throw VaultError("integrity", "Integridade inválida em put_file.")
            }
            val tgAt = raw["telegram_message_at"]
            if (tgAt != JsonNull && !isInt64(tgAt)) {
                throw VaultError("integrity", "telegram_message_at inválido em put_file.")
            }
            val manifest = raw["manifest"]
            if (manifest !is JsonObject) {
                throw VaultError("integrity", "Versão ou tipo de manifesto inválido.")
            }
            ManifestV1.validateJson(manifest, chatId = chatId)
        }
        "set_content" -> {
            requireExactKeys(raw, OP_SET_CONTENT_KEYS, "op set_content")
            val node = raw["node"]
            val expect = raw["expect"]
            if (node !is JsonString || !isId(node.value) || expect !is JsonString) {
                throw VaultError("integrity", "Campos inválidos em set_content.")
            }
            val manifest = raw["manifest"]
            if (manifest !is JsonObject) {
                throw VaultError("integrity", "Versão ou tipo de manifesto inválido.")
            }
            ManifestV1.validateJson(manifest, chatId = chatId)
        }
        "rename" -> {
            requireExactKeys(raw, OP_RENAME_KEYS, "op rename")
            val node = raw["node"]
            if (node !is JsonString || !isId(node.value)) {
                throw VaultError("integrity", "Identificador inválido em rename.")
            }
            val name = raw["name"]
            if (name !is JsonString) throw VaultError("invalid_name", "Nome inválido.")
            validateName(name.value)
        }
        "move" -> {
            requireExactKeys(raw, OP_MOVE_KEYS, "op move")
            val node = raw["node"]
            if (node !is JsonString || !isId(node.value) || !isOptionalId(raw["parent"])) {
                throw VaultError("integrity", "Identificadores inválidos em move.")
            }
        }
        in SIMPLE_NODE_OPS -> {
            requireExactKeys(raw, OP_SIMPLE_NODE_KEYS, "op $op")
            val node = raw["node"]
            if (node !is JsonString || !isId(node.value)) {
                throw VaultError("integrity", "Identificador inválido em $op.")
            }
        }
        "favorite" -> {
            requireExactKeys(raw, OP_FAVORITE_KEYS, "op favorite")
            val node = raw["node"]
            if (node !is JsonString || !isId(node.value) || raw["value"] !is JsonBool) {
                throw VaultError("integrity", "Campos inválidos em favorite.")
            }
        }
        "record_hash" -> {
            requireExactKeys(raw, OP_RECORD_HASH_KEYS, "op record_hash")
            val node = raw["node"]
            val expect = raw["expect"]
            val sha = raw["sha256"]
            if (node !is JsonString || !isId(node.value) || expect !is JsonString || sha !is JsonString || !isHex64(sha.value)) {
                throw VaultError("integrity", "Campos inválidos em record_hash.")
            }
        }
        "purge" -> {
            requireExactKeys(raw, OP_PURGE_KEYS, "op purge")
            val nodesVal = raw["nodes"]
            val expectVal = raw["expect"]
            if (nodesVal !is JsonArray || nodesVal.elements.isEmpty() || expectVal !is JsonObject) {
                throw VaultError("integrity", "Campos inválidos em purge.")
            }
            val nodeIds = ArrayList<String>(nodesVal.elements.size)
            for (item in nodesVal.elements) {
                if (item !is JsonString || !isId(item.value)) {
                    throw VaultError("integrity", "IDs inválidos em purge.nodes.")
                }
                nodeIds.add(item.value)
            }
            val nodeSet = nodeIds.toSet()
            if (nodeSet.size != nodeIds.size || nodeIds != nodeIds.sorted()) {
                throw VaultError("integrity", "purge.nodes deve conter IDs únicos em ordem crescente.")
            }
            if (expectVal.fields.keys != nodeSet || expectVal.fields.values.any { it !is JsonString }) {
                throw VaultError("integrity", "purge.expect deve corresponder exatamente a purge.nodes.")
            }
        }
        "ack" -> requireExactKeys(raw, OP_ACK_KEYS, "op ack")
        in DEVICE_TARGET_OPS -> {
            requireExactKeys(raw, OP_DEVICE_KEYS, "op $op")
            val dev = raw["device"]
            if (dev !is JsonString || !isId(dev.value)) {
                throw VaultError("integrity", "Dispositivo inválido em $op.")
            }
        }
        "mode" -> {
            requireExactKeys(raw, OP_MODE_KEYS, "op mode")
            val mode = raw["value"]
            if (mode !is JsonString || mode.value !in SYNC_MODES) {
                throw VaultError("integrity", "Modo de sincronização inválido.")
            }
        }
        else -> throw VaultError("unsupported_op", "Operação desconhecida: $op.")
    }
    return raw.deepCopy()
}

fun validateEvent(raw: JsonObject, chatId: Long? = null): SyncEvent {
    requireExactKeys(raw, EVENT_KEYS, "evento v2")
    val v = raw["v"]
    val t = raw["t"]
    if (v !is JsonInt || v.value != SYNC_PROTOCOL_VERSION.toLong() || t !is JsonString || t.value != "ev") {
        throw VaultError("integrity", "Versão ou tipo de evento v2 inválido.")
    }
    val ns = raw["ns"]
    if (ns !is JsonString || !isNamespace(ns.value)) {
        throw VaultError("integrity", "Namespace de evento inválido.")
    }
    val opId = raw["op_id"]
    val device = raw["device"]
    if (opId !is JsonString || !isId(opId.value) || device !is JsonString || !isId(device.value)) {
        throw VaultError("integrity", "op_id ou device inválido no evento.")
    }
    val dseq = raw["dseq"]
    if (dseq !is JsonInt || dseq.value < 1L) {
        throw VaultError("integrity", "dseq inválido no evento.")
    }
    val dprev = raw["dprev"]
    if (dprev !is JsonString || (dprev.value.isNotEmpty() && !isId(dprev.value))) {
        throw VaultError("integrity", "dprev inválido no evento.")
    }
    val base = raw["base"]
    if (base !is JsonInt || base.value < 1L) {
        throw VaultError("integrity", "base inválida no evento.")
    }
    val at = raw["at"]
    if (at !is JsonInt || !isInt64(at)) {
        throw VaultError("integrity", "Timestamp at inválido no evento.")
    }
    val opsVal = raw["ops"]
    if (opsVal !is JsonArray || opsVal.elements.isEmpty() || opsVal.elements.size > MAX_OPS_PER_EVENT) {
        throw VaultError("integrity", "Lista ops inválida no evento.")
    }
    val validatedOps = opsVal.elements.map { validateOperation(it, chatId = chatId) }
    val opNames = validatedOps.map { it.requireString("op") }
    if ("purge" in opNames && validatedOps.size != 1) {
        throw VaultError("integrity", "purge deve ser a única operação do evento.")
    }
    if ("hello" in opNames && (validatedOps.size != 1 || dseq.value != 1L || dprev.value.isNotEmpty())) {
        throw VaultError("integrity", "hello deve ser a única operação do evento dseq=1.")
    }
    return SyncEvent(
        v = SYNC_PROTOCOL_VERSION,
        t = "ev",
        ns = ns.value,
        opId = opId.value,
        device = device.value,
        dseq = dseq.value,
        dprev = dprev.value,
        base = base.value,
        at = at.value,
        ops = validatedOps,
    )
}

fun encodeEvent(event: SyncEvent, chatId: Long? = null): Pair<ByteArray, String> {
    val validated = validateEvent(event.toJsonObject(), chatId = chatId)
    val raw = CanonicalJson.encodeBytes(validated.toJsonObject())
    val caption = eventCaption(validated.ns, validated.opId, sha256Hex(raw))
    return raw to caption
}

fun decodeEvent(
    rawBody: ByteArray,
    caption: String? = null,
    expectedNs: String? = null,
    chatId: Long? = null,
): SyncEvent {
    val parsed = CanonicalJson.decode(rawBody)
    val event = validateEvent(parsed, chatId = chatId)
    if (expectedNs != null && event.ns != expectedNs) {
        throw VaultError("integrity", "Namespace do evento diverge do esperado.")
    }
    if (caption != null) {
        val cap = verifyCaption(
            caption = caption,
            rawBody = rawBody,
            expectedKind = "ev",
            expectedNs = expectedNs ?: event.ns,
        )
        if (cap.requireString("u") != event.opId) {
            throw VaultError("integrity", "op_id do evento diverge da legenda.")
        }
    }
    return event
}

fun decodeEvent(
    rawBody: String,
    caption: String? = null,
    expectedNs: String? = null,
    chatId: Long? = null,
): SyncEvent = decodeEvent(rawBody.toByteArray(Charsets.UTF_8), caption, expectedNs, chatId)

fun canonicalStatePayload(state: JsonObject): JsonObject {
    requireExactKeys(state, STATE_KEYS, "estado v2")
    val modeVal = state["mode"]
    if (modeVal !is JsonString || modeVal.value !in SYNC_MODES) {
        throw VaultError("integrity", "Modo inválido no estado.")
    }
    val writerVal = state["writer"]
    if (writerVal != JsonNull && (writerVal !is JsonString || !isId(writerVal.value))) {
        throw VaultError("integrity", "Writer inválido no estado.")
    }

    val rawNodes = state["nodes"]
    if (rawNodes !is JsonArray) {
        throw VaultError("integrity", "Lista de nós inválida no estado.")
    }
    val seenNodeIds = HashSet<String>(rawNodes.elements.size)
    val nodes = ArrayList<JsonObject>(rawNodes.elements.size)
    for (item in rawNodes.elements) {
        if (item !is JsonObject) throw VaultError("integrity", "Nó inválido no estado.")
        requireExactKeys(item, STATE_NODE_KEYS, "nó de estado")
        val idVal = item["id"]
        if (idVal !is JsonString || !isId(idVal.value) || !seenNodeIds.add(idVal.value)) {
            throw VaultError("integrity", "ID de nó inválido ou duplicado no estado.")
        }
        if (!isOptionalId(item["parent_id"])) {
            throw VaultError("integrity", "parent_id inválido no estado.")
        }
        val kindVal = item["kind"]
        if (kindVal !is JsonString || (kindVal.value != "folder" && kindVal.value != "file")) {
            throw VaultError("integrity", "kind inválido no estado.")
        }
        val nameVal = item["name"]
        if (nameVal !is JsonString) throw VaultError("invalid_name", "Nome inválido.")
        validateName(nameVal.value)
        if (item["favorite"] !is JsonBool) {
            throw VaultError("integrity", "favorite deve ser booleano no estado.")
        }
        if (item["rev"] !is JsonString || item["content_rev"] !is JsonString) {
            throw VaultError("integrity", "rev/content_rev inválidos no estado.")
        }
        val manifestVal = item["manifest"]
        if (manifestVal != JsonNull) {
            if (manifestVal !is JsonObject) {
                throw VaultError("integrity", "Versão ou tipo de manifesto inválido.")
            }
            ManifestV1.validateJson(manifestVal)
        }
        nodes.add(item.deepCopy())
    }
    nodes.sortBy { it.requireString("id") }

    val rawTombs = state["tombstones"]
    if (rawTombs !is JsonObject) {
        throw VaultError("integrity", "Tombstones inválidos no estado.")
    }
    val tombstones = LinkedHashMap<String, JsonValue>(rawTombs.fields.size)
    for (nodeId in rawTombs.fields.keys.sorted()) {
        if (!isId(nodeId)) throw VaultError("integrity", "ID de tombstone inválido.")
        val entry = rawTombs.fields[nodeId]
        if (entry !is JsonObject) throw VaultError("integrity", "Entrada de tombstone inválida.")
        requireExactKeys(entry, TOMBSTONE_KEYS, "tombstone")
        val vols = entry["volumes"]
        if (!isPositiveInt64(entry["msg"]) || !isOptionalId(entry["parent"]) || vols !is JsonArray) {
            throw VaultError("integrity", "Campos de tombstone inválidos.")
        }
        tombstones[nodeId] = JsonObject(
            mapOf(
                "msg" to entry.fields.getValue("msg"),
                "parent" to entry.fields.getValue("parent"),
                "volumes" to copyJsonValue(vols),
            ),
        )
    }

    val rawDevices = state["devices"]
    if (rawDevices !is JsonObject) {
        throw VaultError("integrity", "Dispositivos inválidos no estado.")
    }
    val devices = LinkedHashMap<String, JsonValue>(rawDevices.fields.size)
    for (devId in rawDevices.fields.keys.sorted()) {
        if (!isId(devId)) throw VaultError("integrity", "ID de dispositivo inválido.")
        val entry = rawDevices.fields[devId]
        if (entry !is JsonObject) throw VaultError("integrity", "Registro de dispositivo inválido.")
        requireExactKeys(entry, DEVICE_RECORD_KEYS, "device")
        val lastOp = entry["last_op"]
        val status = entry["status"]
        if (
            !isPositiveInt64(entry["hello_msg"]) ||
            !isPositiveInt64(entry["dseq"]) ||
            lastOp !is JsonString || !isId(lastOp.value) ||
            !isNonNegInt64(entry["ack_base"]) ||
            status !is JsonString || status.value !in DEVICE_STATUSES
        ) {
            throw VaultError("integrity", "Campos de dispositivo inválidos.")
        }
        devices[devId] = entry.deepCopy()
    }

    val rawConflicts = state["conflicts"]
    if (rawConflicts !is JsonArray) {
        throw VaultError("integrity", "Conflitos inválidos no estado.")
    }
    val conflicts = ArrayList<JsonValue>(rawConflicts.elements.size)
    for (item in rawConflicts.elements) {
        if (item !is JsonObject) throw VaultError("integrity", "Registro de conflito inválido.")
        requireExactKeys(item, CONFLICT_KEYS, "conflict")
        val code = item["code"]
        val detail = item["detail"]
        if (
            !isPositiveInt64(item["msg"]) ||
            !isNonNegInt64(item["index"]) ||
            code !is JsonString || code.value.isEmpty() ||
            !isOptionalId(item["node"]) ||
            detail !is JsonString
        ) {
            throw VaultError("integrity", "Campos de conflito inválidos.")
        }
        conflicts.add(item.deepCopy())
    }

    return JsonObject(
        mapOf(
            "conflicts" to JsonArray(conflicts),
            "devices" to JsonObject(devices),
            "mode" to modeVal,
            "nodes" to JsonArray(nodes),
            "tombstones" to JsonObject(tombstones),
            "writer" to (writerVal ?: JsonNull),
        ),
    )
}

fun computeStateHash(state: JsonObject): String {
    val normalized = canonicalStatePayload(state)
    return sha256Hex(CanonicalJson.encode(normalized).toByteArray(Charsets.UTF_8))
}

fun validateCheckpoint(raw: JsonObject): SyncCheckpoint {
    requireExactKeys(raw, CHECKPOINT_KEYS, "checkpoint v2")
    val v = raw["v"]
    val t = raw["t"]
    if (v !is JsonInt || v.value != SYNC_PROTOCOL_VERSION.toLong() || t !is JsonString || t.value != "ckpt") {
        throw VaultError("integrity", "Versão ou tipo de checkpoint inválido.")
    }
    val ns = raw["ns"]
    if (ns !is JsonString || !isNamespace(ns.value)) {
        throw VaultError("integrity", "Namespace de checkpoint inválido.")
    }
    val opId = raw["op_id"]
    val device = raw["device"]
    if (opId !is JsonString || !isId(opId.value) || device !is JsonString || !isId(device.value)) {
        throw VaultError("integrity", "op_id ou device inválido no checkpoint.")
    }
    val upto = raw["upto"]
    val fence = raw["fence"]
    if (upto !is JsonInt || upto.value < 1L || fence !is JsonInt || fence.value < 1L) {
        throw VaultError("integrity", "upto ou fence inválido no checkpoint.")
    }
    if (upto.value < fence.value) {
        throw VaultError("integrity", "upto do checkpoint não pode ser menor que fence.")
    }
    val stateHash = raw["state_hash"]
    if (stateHash !is JsonString || !isHex64(stateHash.value)) {
        throw VaultError("integrity", "state_hash inválido no checkpoint.")
    }
    val stateVal = raw["state"]
    if (stateVal !is JsonObject) {
        throw VaultError("integrity", "Estado deve ser um objeto.")
    }
    val normalizedState = canonicalStatePayload(stateVal)
    val expectedHash = sha256Hex(CanonicalJson.encode(normalizedState).toByteArray(Charsets.UTF_8))
    if (stateHash.value != expectedHash) {
        throw VaultError("checkpoint_mismatch", "state_hash do checkpoint diverge do estado.")
    }
    return SyncCheckpoint(
        v = SYNC_PROTOCOL_VERSION,
        t = "ckpt",
        ns = ns.value,
        opId = opId.value,
        device = device.value,
        upto = upto.value,
        fence = fence.value,
        state = normalizedState,
        stateHash = stateHash.value,
    )
}

fun encodeCheckpoint(checkpoint: SyncCheckpoint): Pair<ByteArray, String> {
    val validated = validateCheckpoint(checkpoint.toJsonObject())
    val raw = CanonicalJson.encodeBytes(validated.toJsonObject())
    val caption = checkpointCaption(validated.ns, validated.upto, validated.opId, sha256Hex(raw))
    return raw to caption
}

fun decodeCheckpoint(
    rawBody: ByteArray,
    caption: String? = null,
    expectedNs: String? = null,
): SyncCheckpoint {
    val parsed = CanonicalJson.decode(rawBody)
    val ckpt = validateCheckpoint(parsed)
    if (expectedNs != null && ckpt.ns != expectedNs) {
        throw VaultError("integrity", "Namespace do checkpoint diverge do esperado.")
    }
    if (caption != null) {
        val cap = verifyCaption(
            caption = caption,
            rawBody = rawBody,
            expectedKind = "ckpt",
            expectedNs = expectedNs ?: ckpt.ns,
        )
        if (cap.requireString("u") != "${ckpt.upto}-${ckpt.opId}") {
            throw VaultError("integrity", "Identificador do checkpoint diverge da legenda.")
        }
    }
    return ckpt
}

fun decodeCheckpoint(
    rawBody: String,
    caption: String? = null,
    expectedNs: String? = null,
): SyncCheckpoint = decodeCheckpoint(rawBody.toByteArray(Charsets.UTF_8), caption, expectedNs)

fun validateFence(raw: JsonObject): SyncFence {
    requireExactKeys(raw, FENCE_KEYS, "barreira v1→v2")
    val v = raw["v"]
    val op = raw["op"]
    if (v !is JsonInt || v.value != SYNC_PROTOCOL_VERSION.toLong() || op !is JsonString || op.value != "sync_v2_fence") {
        throw VaultError("integrity", "Versão ou operação de barreira inválida.")
    }
    val seq = raw["seq"]
    if (seq !is JsonInt || seq.value < 1L) {
        throw VaultError("integrity", "seq inválido na barreira.")
    }
    val prev = raw["prev"]
    if (prev !is JsonString || (prev.value.isNotEmpty() && !isId(prev.value))) {
        throw VaultError("integrity", "prev inválido na barreira.")
    }
    if (seq.value == 1L && prev.value.isNotEmpty()) {
        throw VaultError("integrity", "prev deve ser vazio quando seq=1 na barreira.")
    }
    if (seq.value > 1L && !isId(prev.value)) {
        throw VaultError("integrity", "prev deve ser um token válido quando seq>1 na barreira.")
    }
    val token = raw["token"]
    val device = raw["device"]
    val genesisHash = raw["genesis_hash"]
    if (
        token !is JsonString || !isId(token.value) ||
        device !is JsonString || !isId(device.value) ||
        genesisHash !is JsonString || !isHex64(genesisHash.value)
    ) {
        throw VaultError("integrity", "token, device ou genesis_hash inválido na barreira.")
    }
    return SyncFence(
        v = SYNC_PROTOCOL_VERSION,
        seq = seq.value,
        prev = prev.value,
        token = token.value,
        op = "sync_v2_fence",
        device = device.value,
        genesisHash = genesisHash.value,
    )
}

fun encodeFence(fence: SyncFence, namespace: String): Pair<ByteArray, String> {
    if (!isNamespace(namespace)) {
        throw VaultError("integrity", "Namespace inválido para barreira.")
    }
    val validated = validateFence(fence.toJsonObject())
    val raw = CanonicalJson.encodeBytes(validated.toJsonObject())
    val caption = fenceCaption(namespace, validated.seq, validated.token, sha256Hex(raw))
    return raw to caption
}

fun decodeFence(
    rawBody: ByteArray,
    caption: String? = null,
    expectedNs: String? = null,
): SyncFence {
    val parsed = CanonicalJson.decode(rawBody)
    val fence = validateFence(parsed)
    if (caption != null) {
        if (expectedNs == null) {
            throw VaultError("integrity", "expected_ns é obrigatório ao verificar legenda de barreira.")
        }
        val cap = verifyCaption(
            caption = caption,
            rawBody = rawBody,
            expectedKind = "ops",
            expectedNs = expectedNs,
        )
        if (cap.requireString("u") != "${fence.seq}-${fence.token}") {
            throw VaultError("integrity", "Identificador da barreira diverge da legenda.")
        }
    }
    return fence
}

fun decodeFence(
    rawBody: String,
    caption: String? = null,
    expectedNs: String? = null,
): SyncFence = decodeFence(rawBody.toByteArray(Charsets.UTF_8), caption, expectedNs)
