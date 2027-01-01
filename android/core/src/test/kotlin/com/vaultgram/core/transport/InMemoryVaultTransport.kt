package com.vaultgram.core.transport

import com.vaultgram.core.VaultError
import java.io.InputStream
import java.io.OutputStream
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

class InMemoryVaultTransport(
    override val chatId: Long,
    override val environment: String = "simulation",
) : VaultTransport {
    private val nextMsgId = AtomicLong(1L)
    private val docs = ConcurrentHashMap<Long, Pair<RemoteDocument, ByteArray>>()
    private val sendCalls = AtomicInteger(0)
    private val findCalls = AtomicInteger(0)

    @Volatile var failNextSendAfterPublish: VaultError? = null
    @Volatile var rejectNextSend: VaultError? = null
    @Volatile var failNextFindWithNetwork: VaultError? = null

    val sendCallCount: Int get() = sendCalls.get()
    val findCallCount: Int get() = findCalls.get()

    fun injectRawDocument(caption: String, data: ByteArray, chatIdOverride: Long = chatId, uniqueId: String? = null): RemoteDocument {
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
        sendCalls.incrementAndGet()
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
        control.checkCancelled()
        val entry = docs[ref.messageId] ?: throw VaultError("not_found", "Documento remoto não encontrado.")
        val (doc, data) = entry
        if (doc.ref != ref || doc.caption != caption) {
            throw VaultError("remote_identity", "Identidade do documento divergente no download.")
        }
        output.write(data)
        output.flush()
        control.onProgress(data.size.toLong(), data.size.toLong())
    }

    override fun copyDocument(
        sourceRef: MessageRef,
        sourceCaption: String,
        size: Long,
        targetCaption: String,
        control: TransferControl,
    ): RemoteDocument {
        control.checkCancelled()
        val entry = docs[sourceRef.messageId] ?: throw VaultError("not_found", "Origem não encontrada.")
        val (doc, data) = entry
        if (doc.ref != sourceRef || doc.caption != sourceCaption || doc.size != size) {
            throw VaultError("remote_identity", "Origem divergente na cópia.")
        }
        control.beforePublish()
        val msgId = nextMsgId.getAndIncrement()
        val copied = RemoteDocument(
            ref = MessageRef(chatId = chatId, messageId = msgId, uniqueId = sourceRef.uniqueId),
            caption = targetCaption,
            size = data.size.toLong(),
        )
        docs[msgId] = copied to data.copyOf()
        return copied
    }
}
