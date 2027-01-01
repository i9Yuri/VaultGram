package com.vaultgram.core.transport

import com.vaultgram.core.VaultError
import com.vaultgram.core.VolumeStreaming
import java.io.InputStream
import java.io.OutputStream
import java.util.Collections
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

class InMemoryVaultTransport(
    override val chatId: Long,
    override val environment: String = "simulation",
) : TelegramImportTransport {
    private val nextMsgId = AtomicLong(1L)
    private val nextOriginMsgId = AtomicLong(100L)
    private val docs = ConcurrentHashMap<Long, Pair<RemoteDocument, ByteArray>>()
    private val importSources = ConcurrentHashMap<String, TelegramSource>()
    private val importSourcesById = ConcurrentHashMap<Long, TelegramSource>()
    private val originDocs = ConcurrentHashMap<Pair<Long, Long>, Pair<TelegramDocument, ByteArray>>()

    private val sendCalls = AtomicInteger(0)
    private val findCalls = AtomicInteger(0)
    private val copyCalls = AtomicInteger(0)
    private val downloadCalls = AtomicInteger(0)
    private val sourcePayloadReads = AtomicInteger(0)
    private val uploadedNames = Collections.synchronizedList(ArrayList<String>())
    private val sentCaptionsList = Collections.synchronizedList(ArrayList<String>())

    @Volatile var failNextSendAfterPublish: VaultError? = null
    @Volatile var rejectNextSend: VaultError? = null
    @Volatile var failNextFindWithNetwork: VaultError? = null
    @Volatile var failNextCopyAfterPublish: VaultError? = null
    @Volatile var hideCopiesOnFind: Boolean = false
    @Volatile var corruptNextCopyUniqueId: Boolean = false
    @Volatile var returnSameRefOnCopy: Boolean = false
    @Volatile var pageLimit: Int = 50
    @Volatile var onBeforeSend: ((fileName: String, caption: String) -> Unit)? = null
    @Volatile var onBeforeDownload: ((ref: MessageRef, caption: String) -> Unit)? = null
    @Volatile var onSendComplete: ((doc: RemoteDocument) -> Unit)? = null

    val sendCallCount: Int get() = sendCalls.get()
    val findCallCount: Int get() = findCalls.get()
    val copyCallCount: Int get() = copyCalls.get()
    val downloadCallCount: Int get() = downloadCalls.get()
    val sourcePayloadReadCount: Int get() = sourcePayloadReads.get()
    val uploadedFileNames: List<String> get() = synchronized(uploadedNames) { uploadedNames.toList() }
    val sentCaptions: List<String> get() = synchronized(sentCaptionsList) { sentCaptionsList.toList() }

    fun registerImportSource(
        source: TelegramSource,
        address: String = source.chatId.toString(),
    ) {
        importSources[address] = source
        importSourcesById[source.chatId] = source
    }

    fun addImportDocument(
        chatId: Long,
        name: String,
        data: ByteArray,
        caption: String = "",
        date: Long? = 123L,
        mime: String? = "text/plain",
        sizeOverride: Long? = data.size.toLong(),
        messageId: Long? = null,
        protectedContent: Boolean = false,
        canBeCopied: Boolean = true,
        canBeSaved: Boolean = true,
        uniqueIdOverride: String? = null,
    ): TelegramDocument {
        val mid = messageId ?: nextOriginMsgId.getAndIncrement()
        val doc = TelegramDocument(
            ref = MessageRef(chatId = chatId, messageId = mid, uniqueId = uniqueIdOverride ?: "orig_uid_${chatId}_$mid"),
            name = name,
            size = sizeOverride,
            date = date,
            mime = mime,
            caption = caption,
            protectedContent = protectedContent,
            canBeCopied = canBeCopied,
            canBeSaved = canBeSaved,
        )
        originDocs[chatId to mid] = doc to data.copyOf()
        return doc
    }

    fun clearImportOrigin(chatId: Long? = null) {
        if (chatId == null) {
            originDocs.clear()
        } else {
            originDocs.keys.removeIf { it.first == chatId }
        }
    }

    fun corruptDocumentBytes(messageId: Long, newBytes: ByteArray) {
        val entry = docs[messageId] ?: throw VaultError("not_found", "Documento não encontrado.")
        docs[messageId] = entry.first to newBytes.copyOf()
    }

    fun injectRawDocument(
        caption: String,
        data: ByteArray,
        chatIdOverride: Long = chatId,
        uniqueId: String? = null,
    ): RemoteDocument {
        val msgId = nextMsgId.getAndIncrement()
        val uid = uniqueId ?: "uid_$msgId"
        val doc = RemoteDocument(
            ref = MessageRef(chatId = chatIdOverride, messageId = msgId, uniqueId = uid),
            caption = caption,
            size = data.size.toLong(),
        )
        docs[msgId] = doc to data.copyOf()
        return doc
    }

    override fun sendDocument(
        fileName: String,
        content: () -> InputStream,
        size: Long,
        caption: String,
        control: TransferControl,
    ): RemoteDocument {
        onBeforeSend?.invoke(fileName, caption)
        sendCalls.incrementAndGet()
        uploadedNames.add(fileName)
        sentCaptionsList.add(caption)
        control.checkCancelled()

        rejectNextSend?.let { err ->
            rejectNextSend = null
            control.onPublicationFailed()
            throw err
        }

        control.beforePublish()
        val payload = content().use { it.readBytes() }
        val msgId = nextMsgId.getAndIncrement()
        val doc = RemoteDocument(
            ref = MessageRef(chatId = chatId, messageId = msgId, uniqueId = "uid_$msgId"),
            caption = caption,
            size = payload.size.toLong(),
        )
        docs[msgId] = doc to payload
        control.onProgress(payload.size.toLong(), payload.size.toLong())
        onSendComplete?.invoke(doc)

        failNextSendAfterPublish?.let { err ->
            failNextSendAfterPublish = null
            throw err
        }
        return doc
    }

    override fun listDocuments(): List<RemoteDocument> =
        docs.entries.sortedBy { it.key }.map { it.value.first }

    override fun findDocument(caption: String): RemoteDocument? {
        findCalls.incrementAndGet()
        if (hideCopiesOnFind && "\"t\":\"copy\"" in caption) {
            return null
        }
        failNextFindWithNetwork?.let { err ->
            failNextFindWithNetwork = null
            throw err
        }
        return docs.entries.sortedBy { it.key }.firstOrNull { it.value.first.caption == caption }?.value?.first
    }

    override fun downloadDocument(
        ref: MessageRef,
        caption: String,
        output: OutputStream,
        control: TransferControl,
    ) {
        onBeforeDownload?.invoke(ref, caption)
        downloadCalls.incrementAndGet()
        if (ref.chatId != chatId) {
            sourcePayloadReads.incrementAndGet()
        }
        control.checkCancelled()
        val entry = docs[ref.messageId] ?: throw VaultError("not_found", "Documento remoto não encontrado.")
        val (doc, data) = entry
        if (doc.ref != ref || doc.caption != caption) {
            throw VaultError("remote_identity", "Identidade do documento divergente no download.")
        }
        val chunk = VolumeStreaming.DEFAULT_BUFFER_SIZE
        var offset = 0
        while (offset < data.size) {
            control.checkCancelled()
            val len = minOf(chunk, data.size - offset)
            output.write(data, offset, len)
            offset += len
            control.onProgress(offset.toLong(), data.size.toLong())
        }
        output.flush()
    }

    override fun resolveImportSource(address: String): TelegramSource {
        val src = importSources[address.trim()]
            ?: address.trim().toLongOrNull()?.let { importSourcesById[it] }
            ?: throw VaultError("import_source", "Origem não encontrada.")
        if (src.protectedContent) {
            throw VaultError("import_protected", "O conteúdo desta conversa é protegido pelo Telegram.")
        }
        return src
    }

    override fun importDocuments(chatId: Long, query: String, cursor: Long): TelegramPage {
        val src = importSourcesById[chatId]
            ?: throw VaultError("import_source", "Origem não encontrada.")
        if (src.protectedContent) {
            throw VaultError("import_protected", "O conteúdo desta conversa é protegido pelo Telegram.")
        }
        val matching = originDocs.entries
            .filter { (key, pair) -> key.first == chatId && (query.isEmpty() || pair.first.name.contains(query)) }
            .sortedByDescending { it.key.second }
            .filter { cursor == 0L || it.key.second <= cursor }
            .map { it.value.first }
        val limit = maxOf(1, pageLimit)
        val page = matching.take(limit)
        val nextCursor = if (matching.size > limit) matching[limit].ref.messageId else null
        return TelegramPage(documents = page, nextCursor = nextCursor)
    }

    override fun readImportManifest(expected: TelegramDocument, maxBytes: Int): ByteArray {
        val entry = originDocs[expected.ref.chatId to expected.ref.messageId]
            ?: throw VaultError("not_found", "Manifesto de origem não encontrado.")
        val (doc, data) = entry
        if (doc.protectedContent || !doc.canBeSaved) {
            throw VaultError("import_protected", "Manifesto protegido pelo Telegram.")
        }
        if (doc != expected) {
            throw VaultError("remote_identity", "Manifesto de origem divergiu.")
        }
        if (data.size > maxBytes) {
            throw VaultError("integrity", "Manifesto excede o limite de tamanho.")
        }
        return data.copyOf()
    }

    override fun copyDocument(
        sourceRef: MessageRef,
        sourceCaption: String,
        size: Long,
        targetCaption: String,
        control: TransferControl,
    ): RemoteDocument {
        control.checkCancelled()
        val originEntry = originDocs[sourceRef.chatId to sourceRef.messageId]
        val payload: ByteArray
        if (originEntry != null) {
            val (doc, data) = originEntry
            val src = importSourcesById[sourceRef.chatId]
            if (src?.protectedContent == true || doc.protectedContent || !doc.canBeCopied) {
                throw VaultError("import_protected", "Documento protegido ou com cópia restrita.")
            }
            if (doc.ref != sourceRef || doc.caption != sourceCaption || doc.size != size) {
                throw VaultError("remote_identity", "Origem divergente na cópia.")
            }
            payload = data
        } else {
            val entry = docs[sourceRef.messageId] ?: throw VaultError("not_found", "Origem não encontrada.")
            val (doc, data) = entry
            if (doc.ref != sourceRef || doc.caption != sourceCaption || doc.size != size) {
                throw VaultError("remote_identity", "Origem divergente na cópia.")
            }
            payload = data
        }

        copyCalls.incrementAndGet()
        control.beforePublish()

        if (returnSameRefOnCopy) {
            returnSameRefOnCopy = false
            return RemoteDocument(ref = sourceRef, caption = targetCaption, size = payload.size.toLong())
        }

        val uid = if (corruptNextCopyUniqueId) {
            corruptNextCopyUniqueId = false
            "tampered_uid"
        } else {
            sourceRef.uniqueId
        }
        val msgId = nextMsgId.getAndIncrement()
        val copied = RemoteDocument(
            ref = MessageRef(chatId = chatId, messageId = msgId, uniqueId = uid),
            caption = targetCaption,
            size = payload.size.toLong(),
        )
        docs[msgId] = copied to payload.copyOf()
        control.onProgress(payload.size.toLong(), payload.size.toLong())

        failNextCopyAfterPublish?.let { err ->
            failNextCopyAfterPublish = null
            throw err
        }
        return copied
    }
}
