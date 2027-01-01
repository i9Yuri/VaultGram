package com.vaultgram.core

import com.vaultgram.core.transport.MessageRef
import com.vaultgram.core.transport.RemoteDocument
import com.vaultgram.core.transport.TelegramDocument
import com.vaultgram.core.transport.TelegramImportTransport
import com.vaultgram.core.transport.TelegramPage
import com.vaultgram.core.transport.TelegramSource
import com.vaultgram.core.transport.TransferControl
import java.security.SecureRandom
import kotlin.math.abs

private const val MAX_TELEGRAM_ID_EXCLUSIVE: Long = 1L shl 53
private const val MAX_TELEGRAM_DATE_EXCLUSIVE: Long = 1L shl 31
private val IMPORT_UUID_GENERATOR = SecureRandom()

fun validateSourceChat(chatId: Long): Long {
    if (chatId == 0L || chatId == Long.MIN_VALUE || abs(chatId) >= MAX_TELEGRAM_ID_EXCLUSIVE) {
        throw VaultError("import_source", "Selecione uma conversa válida do Telegram.")
    }
    return chatId
}

fun requireImportTransport(remote: RemoteSyncService): TelegramImportTransport =
    remote.transport as? TelegramImportTransport
        ?: throw VaultError("import_unavailable", "A sessão atual não oferece importação do Telegram.")

/**
 * Importação server-side de documentos do Telegram sem reupload de payload.
 * Suporta documentos avulsos (hash desconhecido até primeira leitura completa) e conjuntos
 * VaultGram com manifesto v1 (preservando hashes), mantendo retomada persistente na fila.
 */
class TelegramImportService(
    val catalog: CatalogStore,
    val remote: RemoteSyncService,
    private val idGenerator: () -> String = ::randomImportHexId,
) {
    fun resolveImportSource(address: String): TelegramSource {
        val transport = requireImportTransport(remote)
        val source = remote.call { transport.resolveImportSource(address) }
        validateSourceChat(source.chatId)
        if (source.protectedContent) {
            throw VaultError("import_protected", "O conteúdo desta conversa é protegido pelo Telegram.")
        }
        return source
    }

    fun listImportDocuments(chatId: Long, query: String = "", cursor: Long = 0L): TelegramPage {
        validateSourceChat(chatId)
        if (cursor < 0L) {
            throw VaultError("import_source", "Cursor de paginação inválido.")
        }
        val transport = requireImportTransport(remote)
        val page = remote.call { transport.importDocuments(chatId, query, cursor) }
        val filtered = page.documents.filter { it.ref.chatId == chatId }
        return TelegramPage(documents = filtered, nextCursor = page.nextCursor)
    }

    fun enqueue(
        chatId: Long,
        documents: List<TelegramDocument>,
        parentId: String? = null,
    ): List<Long> {
        validateSourceChat(chatId)
        val jobs = ArrayList<Long>()
        catalog.transaction { tx ->
            catalog.requirePurgeTombstoneInTx(tx)
            catalog.requireParentInTx(tx, parentId)
            for (doc in documents) {
                val ref = doc.ref
                if (
                    ref.chatId != chatId ||
                    ref.messageId !in 1L until MAX_TELEGRAM_ID_EXCLUSIVE ||
                    ref.uniqueId.isEmpty() ||
                    (doc.date != null && doc.date !in 1L until MAX_TELEGRAM_DATE_EXCLUSIVE)
                ) {
                    throw VaultError("import_source", "O documento não pertence à origem selecionada.")
                }
                if (doc.protectedContent || !doc.canBeCopied) {
                    throw VaultError("import_protected", "Documento protegido ou com cópia restrita pelo Telegram.")
                }
                val kind = doc.kind
                if (kind == "protocol") {
                    throw VaultError("import_protocol", "Selecione o manifesto VaultGram do conjunto.")
                }
                val size = doc.size
                if (size == null || size <= 0L) {
                    throw VaultError("import_size", "O Telegram não informou o tamanho do documento.")
                }
                validateName(doc.name)

                val key = computeImportKey(ref.chatId, ref.messageId, ref.uniqueId)
                val existingNode = tx.queryOne(
                    "SELECT 1 FROM node WHERE json_extract(manifest, '$.import_key') = ? LIMIT 1",
                    listOf(key),
                ) { it.getInt(0) }
                if (existingNode != null) {
                    continue
                }

                val previous = tx.queryOne(
                    "SELECT id, state, node_id FROM transfer WHERE json_extract(telegram_import, '$.key') = ?",
                    listOf(key),
                ) { c -> Triple(c.getLong(0), c.getString(1)!!, c.getString(2)!!) }
                if (previous != null) {
                    val (prevId, prevState, prevNodeId) = previous
                    if (prevState == "cancelled") {
                        tx.execute(
                            "UPDATE node SET parent_id = ?, trashed_at = NULL WHERE id = ?",
                            listOf(parentId, prevNodeId),
                        )
                        tx.execute(
                            "UPDATE transfer SET state = 'queued', command = NULL, pause_reason = NULL, " +
                                "retry_at = 0, attempts = 0, error = NULL WHERE id = ?",
                            listOf(prevId),
                        )
                    }
                    if (prevId !in jobs) {
                        jobs.add(prevId)
                    }
                    continue
                }

                val nodeId = catalog.createNodeInTx(
                    tx = tx,
                    name = doc.name,
                    parentId = parentId,
                    id = idGenerator(),
                    size = size,
                    mime = doc.mime,
                    nowNs = remote.clockNsProvider(),
                )
                val stateObj = JsonObject(
                    mapOf(
                        "entry" to encodeTelegramDocument(doc),
                        "key" to JsonString(key),
                        "kind" to JsonString(kind),
                    ),
                )
                val stateJson = CanonicalJson.encode(stateObj)
                tx.execute(
                    "INSERT INTO transfer(node_id, direction, state, path, volume_size, telegram_import) " +
                        "VALUES(?, 'up', 'queued', '', ?, ?)",
                    listOf(nodeId, MAX_VOLUME, stateJson),
                )
                val jobId = tx.queryOne("SELECT last_insert_rowid()") { it.getLong(0) }
                    ?: throw VaultError("integrity", "Falha ao registrar job de importação.")
                jobs.add(jobId)
            }
        }
        return jobs
    }

    fun prepare(
        transferId: Long,
        nodeId: String,
        createdAt: Long,
        state: JsonObject,
    ): JsonObject {
        val entry = decodeTelegramDocument(state.requireObject("entry"))
        val kind = state.requireString("kind")
        val importKey = state.requireString("key")

        val baseManifest = LinkedHashMap<String, JsonValue>()
        val volumes = ArrayList<JsonValue>()

        if (kind == "manifest") {
            if (entry.protectedContent || !entry.canBeCopied || !entry.canBeSaved) {
                throw VaultError("import_protected", "O manifesto mudou ou o Telegram restringiu sua leitura.")
            }
            val rawManifest = readProtocolManifest(entry)
            val volElements = rawManifest.requireArray("volumes").elements
            for ((index, volElem) in volElements.withIndex()) {
                val volObj = volElem as JsonObject
                val volMap = LinkedHashMap<String, JsonValue>(volObj.fields)
                volMap["caption"] = JsonString(ManifestV1.volumeCaptionFor(rawManifest, index))
                volumes.add(JsonObject(volMap))
            }
            for (field in listOf("v", "type", "name", "sha256", "size", "volume_size")) {
                baseManifest[field] = rawManifest.fields.getValue(field)
            }
            for (field in listOf("mime", "src_created_ns", "src_modified_ns", "storage")) {
                val value = rawManifest.fields[field]
                if (value != null && value != JsonNull) {
                    baseManifest[field] = value
                }
            }
        } else {
            val size = entry.size
                ?: throw VaultError("import_size", "O Telegram não informou o tamanho do documento.")
            baseManifest["v"] = JsonInt(1L)
            baseManifest["type"] = JsonString("file")
            baseManifest["storage"] = JsonString("telegram")
            baseManifest["name"] = JsonString(entry.name)
            baseManifest["sha256"] = JsonNull
            baseManifest["size"] = JsonInt(size)
            baseManifest["mime"] = entry.mime?.let(::JsonString) ?: JsonNull
            baseManifest["volume_size"] = JsonInt(MAX_VOLUME)
            volumes.add(
                JsonObject(
                    mapOf(
                        "i" to JsonInt(0L),
                        "size" to JsonInt(size),
                        "sha256" to JsonNull,
                        "chat" to JsonInt(entry.ref.chatId),
                        "msg" to JsonInt(entry.ref.messageId),
                        "uid" to JsonString(entry.ref.uniqueId),
                        "caption" to JsonString(entry.caption),
                    ),
                ),
            )
        }

        baseManifest["id"] = JsonString(nodeId)
        baseManifest["import_key"] = JsonString(importKey)
        baseManifest["import_ns"] = JsonString(remote.config.namespace)
        baseManifest["telegram_date"] = entry.date?.let(::JsonInt) ?: JsonNull
        baseManifest["created"] = JsonInt(createdAt)

        val mimeVal = baseManifest["mime"]
        if (mimeVal != null && mimeVal != JsonNull && mimeVal !is JsonString) {
            throw VaultError("integrity", "Tipo de arquivo inválido no manifesto.")
        }

        val updatedState = catalog.transaction { tx ->
            val current = catalog.requireNodeInTx(tx, nodeId, visible = false)
            catalog.requireParentInTx(tx, current.parentId)
            baseManifest["parent"] = current.parentId?.let(::JsonString) ?: JsonNull

            val manifestObj = JsonObject(baseManifest)
            val probeMap = LinkedHashMap<String, JsonValue>(manifestObj.fields)
            probeMap["volumes"] = JsonArray(volumes)
            val probeEncoded = CanonicalJson.encodeBytes(JsonObject(probeMap))
            if (probeEncoded.size > MAX_METADATA_BYTES) {
                throw VaultError("metadata_size", "O conjunto excede o limite de metadados de importação.")
            }

            val name = manifestObj.requireString("name")
            val size = manifestObj.requireLong("size")
            val volumeSize = manifestObj.requireLong("volume_size")
            val mime = manifestObj.getStringOrNull("mime")
            val srcCreatedNs = manifestObj.getLongOrNull("src_created_ns")
            val srcModifiedNs = manifestObj.getLongOrNull("src_modified_ns")

            tx.execute(
                "UPDATE node SET name = ?, name_key = ?, size = ?, mime = ?, " +
                    "source_created_at = ?, source_modified_at = ?, telegram_message_at = ? WHERE id = ?",
                listOf(name, nameKey(name), size, mime, srcCreatedNs, srcModifiedNs, entry.date, nodeId),
            )

            val stateMap = LinkedHashMap<String, JsonValue>(state.fields)
            stateMap["manifest"] = manifestObj
            stateMap["volumes"] = JsonArray(volumes)
            val finalState = JsonObject(stateMap)
            tx.execute(
                "UPDATE transfer SET telegram_import = ?, volume_size = ? WHERE id = ?",
                listOf(CanonicalJson.encode(finalState), volumeSize, transferId),
            )
            finalState
        }
        return updatedState
    }

    fun copyVolume(
        volume: JsonObject,
        targetCaption: String,
        control: TransferControl = TransferControl(),
        reconcile: Boolean = false,
    ): MessageRef? {
        val transport = requireImportTransport(remote)
        val sourceRef = MessageRef(
            chatId = volume.requireLong("chat"),
            messageId = volume.requireLong("msg"),
            uniqueId = volume.requireString("uid"),
        )
        val sourceCaption = volume.requireString("caption")
        val size = volume.requireLong("size")
        val marker = "send:$targetCaption"

        val existing = catalog.transaction { tx ->
            val value = tx.queryOne("SELECT value FROM meta WHERE key = ?", listOf(marker)) {
                it.getString(0) ?: ""
            }
            if (value == null) {
                tx.execute("INSERT INTO meta(key, value) VALUES(?, '')", listOf(marker))
            }
            value
        }
        if (!existing.isNullOrEmpty()) {
            return MessageRef.fromJson(CanonicalJson.decode(existing), expectedChatId = remote.config.chatId)
        }

        var doc: RemoteDocument? = if (existing != null) remote.find(targetCaption, control) else null
        if (doc == null) {
            if (reconcile) {
                return null
            }
            val pubControl = remote.publicationControl(targetCaption, control)
            doc = remote.call {
                transport.copyDocument(
                    sourceRef = sourceRef,
                    sourceCaption = sourceCaption,
                    size = size,
                    targetCaption = targetCaption,
                    control = pubControl,
                )
            }
        }

        val copied = remote.check(doc, targetCaption, size)
        if (copied.uniqueId != sourceRef.uniqueId || copied == sourceRef) {
            throw VaultError("remote_identity", "A cópia não confirmou o documento esperado.")
        }
        catalog.transaction { tx ->
            tx.execute(
                "UPDATE meta SET value = ? WHERE key = ?",
                listOf(CanonicalJson.encode(copied.toCanonicalJson()), marker),
            )
            tx.execute("DELETE FROM meta WHERE key = ?", listOf("flight:$targetCaption"))
        }
        return copied
    }

    private fun readProtocolManifest(entry: TelegramDocument): JsonObject {
        val cap = parseCaption(entry.caption)
            ?: throw VaultError("integrity", "Identificação inválida do manifesto VaultGram.")
        val ns = cap.getStringOrNull("ns")
        val u = cap.getStringOrNull("u")
        val h = cap.getStringOrNull("h")
        val t = cap.getStringOrNull("t")
        if (t != "manifest" || ns == null || !isNamespace(ns) || u == null || !isId(u) || h == null || !isHex64(h)) {
            throw VaultError("integrity", "Identificação inválida do manifesto VaultGram.")
        }
        val size = entry.size
        if (size == null || size !in 1L..MAX_METADATA_BYTES.toLong()) {
            throw VaultError("import_protocol", "Arquivo fora dos limites de manifesto.")
        }
        val transport = requireImportTransport(remote)
        val raw = remote.call { transport.readImportManifest(entry, MAX_METADATA_BYTES) }
        if (raw.isEmpty() || raw.size.toLong() != size || sha256Hex(raw) != h) {
            throw VaultError("integrity", "Hash ou tamanho do manifesto remoto divergente.")
        }
        val manifest = CanonicalJson.decode(raw)
        ManifestV1.validateJson(manifest, chatId = entry.ref.chatId)
        val nameVal = manifest["name"]
        if (nameVal !is JsonString) {
            throw VaultError("integrity", "O manifesto não corresponde à origem selecionada.")
        }
        validateName(nameVal.value)
        val manifestImportNs = manifest.getStringOrNull("import_ns") ?: ns
        val manifestId = manifest.requireString("id")
        val refsManifestMsg = manifest.requireArray("volumes").elements.any { elem ->
            (elem as JsonObject).requireLong("msg") == entry.ref.messageId
        }
        if (manifestId != u || manifestImportNs != ns || refsManifestMsg) {
            throw VaultError("integrity", "O manifesto não corresponde à origem selecionada.")
        }
        return manifest
    }

    companion object {
        fun encodeTelegramDocument(doc: TelegramDocument): JsonObject = JsonObject(
            mapOf(
                "can_be_copied" to JsonBool(doc.canBeCopied),
                "can_be_saved" to JsonBool(doc.canBeSaved),
                "caption" to JsonString(doc.caption),
                "date" to (doc.date?.let(::JsonInt) ?: JsonNull),
                "mime" to (doc.mime?.let(::JsonString) ?: JsonNull),
                "name" to JsonString(doc.name),
                "protected_content" to JsonBool(doc.protectedContent),
                "ref" to doc.ref.toCanonicalJson(),
                "size" to (doc.size?.let(::JsonInt) ?: JsonNull),
            ),
        )

        fun decodeTelegramDocument(obj: JsonObject): TelegramDocument {
            val ref = MessageRef.fromJson(obj.requireObject("ref"))
            return TelegramDocument(
                ref = ref,
                name = obj.requireString("name"),
                size = obj.getLongOrNull("size"),
                date = obj.getLongOrNull("date"),
                mime = obj.getStringOrNull("mime"),
                caption = obj.getStringOrNull("caption") ?: "",
                protectedContent = obj.getBoolOrNull("protected_content") ?: false,
                canBeCopied = obj.getBoolOrNull("can_be_copied") ?: true,
                canBeSaved = obj.getBoolOrNull("can_be_saved") ?: true,
            )
        }
    }
}

private fun JsonObject.getBoolOrNull(key: String): Boolean? = (fields[key] as? JsonBool)?.value

private fun randomImportHexId(): String {
    val bytes = ByteArray(16)
    IMPORT_UUID_GENERATOR.nextBytes(bytes)
    return bytesToHex(bytes)
}
