package com.vaultgram.core.transport

import com.vaultgram.core.JsonInt
import com.vaultgram.core.JsonObject
import com.vaultgram.core.JsonString
import com.vaultgram.core.MAX_METADATA_BYTES
import com.vaultgram.core.VaultError
import com.vaultgram.core.parseCaption
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.io.OutputStream

data class MessageRef(
    val chatId: Long,
    val messageId: Long,
    val uniqueId: String,
) {
    fun toCanonicalJson(): JsonObject = JsonObject(
        mapOf(
            "chat_id" to JsonInt(chatId),
            "message_id" to JsonInt(messageId),
            "unique_id" to JsonString(uniqueId),
        ),
    )

    companion object {
        fun fromJson(obj: JsonObject, expectedChatId: Long? = null): MessageRef {
            val chatId = obj.requireLong("chat_id")
            val messageId = obj.requireLong("message_id")
            val uniqueId = obj.requireString("unique_id")
            if (chatId == 0L ||
                (expectedChatId != null && chatId != expectedChatId) ||
                messageId <= 0L ||
                uniqueId.isEmpty()
            ) {
                throw VaultError("integrity", "Referência de mensagem remota inválida.")
            }
            return MessageRef(chatId = chatId, messageId = messageId, uniqueId = uniqueId)
        }
    }
}

data class RemoteDocument(
    val ref: MessageRef,
    val caption: String,
    val size: Long,
)

data class TransferControl(
    val onProgress: (done: Long, total: Long) -> Unit = { _, _ -> },
    val checkCancelled: () -> Unit = {},
    val beforePublish: () -> Unit = {},
    val onPublicationFailed: () -> Unit = {},
    val priority: Int = 16,
)

/**
 * Contrato de transporte agnóstico de plataforma para `:core`.
 * Implementado por JNI/TDLib na etapa 32.4 e por `InMemoryVaultTransport` nos testes.
 */
interface VaultTransport {
    val chatId: Long
    val environment: String

    fun sendDocument(
        fileName: String,
        content: () -> InputStream,
        size: Long,
        caption: String,
        control: TransferControl = TransferControl(),
    ): RemoteDocument

    fun sendBytes(
        fileName: String,
        data: ByteArray,
        caption: String,
        control: TransferControl = TransferControl(),
    ): RemoteDocument = sendDocument(
        fileName = fileName,
        content = { ByteArrayInputStream(data) },
        size = data.size.toLong(),
        caption = caption,
        control = control,
    )

    fun listDocuments(): List<RemoteDocument>

    fun findDocument(caption: String): RemoteDocument?

    fun downloadDocument(
        ref: MessageRef,
        caption: String,
        output: OutputStream,
        control: TransferControl = TransferControl(),
    )

    fun downloadBytes(
        ref: MessageRef,
        caption: String,
        maxBytes: Int = MAX_METADATA_BYTES,
    ): ByteArray {
        require(maxBytes in 1..MAX_METADATA_BYTES) { "maxBytes fora do intervalo permitido." }
        val baos = ByteArrayOutputStream()
        val limitedOut = object : OutputStream() {
            override fun write(b: Int) {
                if (baos.size() >= maxBytes) {
                    throw VaultError("integrity", "Documento remoto excede o limite de tamanho.")
                }
                baos.write(b)
            }

            override fun write(b: ByteArray, off: Int, len: Int) {
                if (len < 0 || off < 0 || off + len > b.size) {
                    throw IndexOutOfBoundsException()
                }
                if (baos.size().toLong() + len.toLong() > maxBytes.toLong()) {
                    throw VaultError("integrity", "Documento remoto excede o limite de tamanho.")
                }
                baos.write(b, off, len)
            }
        }
        downloadDocument(ref = ref, caption = caption, output = limitedOut)
        return baos.toByteArray()
    }

    fun copyDocument(
        sourceRef: MessageRef,
        sourceCaption: String,
        size: Long,
        targetCaption: String,
        control: TransferControl = TransferControl(),
    ): RemoteDocument {
        throw VaultError("unsupported", "Cópia remota não suportada por este transporte.")
    }
}

private val TELEGRAM_PROTOCOL_PREFIX = Regex("^VG[0-9]+ ")

fun telegramDocumentKind(caption: String): String {
    if (!TELEGRAM_PROTOCOL_PREFIX.containsMatchIn(caption)) {
        return "document"
    }
    val cap = parseCaption(caption)
    return if (cap != null && cap.getStringOrNull("t") == "manifest") "manifest" else "protocol"
}

data class TelegramSource(
    val chatId: Long,
    val title: String,
    val protectedContent: Boolean = false,
)

data class TelegramDocument(
    val ref: MessageRef,
    val name: String,
    val size: Long?,
    val date: Long?,
    val mime: String?,
    val caption: String = "",
    val protectedContent: Boolean = false,
    val canBeCopied: Boolean = true,
    val canBeSaved: Boolean = true,
) {
    val kind: String
        get() = telegramDocumentKind(caption)
}

data class TelegramPage(
    val documents: List<TelegramDocument>,
    val nextCursor: Long? = null,
)

interface TelegramImportTransport : VaultTransport {
    fun resolveImportSource(address: String): TelegramSource

    fun importDocuments(chatId: Long, query: String = "", cursor: Long = 0L): TelegramPage

    fun readImportManifest(expected: TelegramDocument, maxBytes: Int = MAX_METADATA_BYTES): ByteArray
}
