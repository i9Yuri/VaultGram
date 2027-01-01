package com.vaultgram.transport

import com.vaultgram.core.MAX_METADATA_BYTES
import com.vaultgram.core.StorageIdentity
import com.vaultgram.core.VaultError
import com.vaultgram.core.VolumeStreaming
import com.vaultgram.core.parseCaption
import com.vaultgram.core.transport.MessageRef
import com.vaultgram.core.transport.RemoteDocument
import com.vaultgram.core.transport.TelegramDocument
import com.vaultgram.core.transport.TelegramImportTransport
import com.vaultgram.core.transport.TelegramPage
import com.vaultgram.core.transport.TelegramSource
import com.vaultgram.core.transport.TransferControl
import com.vaultgram.core.transport.VaultTransport
import com.vaultgram.core.transport.telegramDocumentKind
import java.io.InputStream
import java.io.OutputStream
import java.nio.file.Files
import java.nio.file.Path
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock
import kotlin.math.abs

private const val MAX_TELEGRAM_ID_EXCLUSIVE: Long = 1L shl 53
private const val MAX_TELEGRAM_DATE_EXCLUSIVE: Long = 1L shl 31
private val FLOOD_WAIT_REGEX = Regex("(?:FLOOD_WAIT_?|retry after\\s+)(\\d+)", RegexOption.IGNORE_CASE)
private val ADDRESS_ID_REGEX = Regex("^-?[0-9]{1,16}$")
private val ADDRESS_USERNAME_REGEX = Regex("^@[A-Za-z0-9_]{1,32}$")
private val ALLOWED_SOURCE_CHAT_TYPES = setOf("chatTypePrivate", "chatTypeBasicGroup", "chatTypeSupergroup")
private val REJECTABLE_HTTP_CODES = setOf(400, 401, 403, 429)

fun translateTdError(code: Int, message: String, lookup: Boolean = false): VaultError {
    if (code == 429 || message.startsWith("FLOOD_WAIT", ignoreCase = true)) {
        val retryAfter = FLOOD_WAIT_REGEX.find(message)?.groupValues?.getOrNull(1)?.toDoubleOrNull() ?: 60.0
        return VaultError("flood_wait", "Limite temporário do Telegram.", retryAfter = retryAfter)
    }
    return when {
        code == 401 -> VaultError("auth_required", "Sessão do Telegram indisponível.")
        code == 403 -> VaultError("forbidden", "A operação foi negada pelo Telegram.")
        lookup && (code == 404 || (code == 400 && message in setOf("Message not found", "MESSAGE_ID_INVALID"))) ->
            VaultError("remote_missing", "Documento remoto ausente.")
        code in setOf(408, 500, 502, 503, 504) ->
            VaultError("network", "Falha temporária na comunicação com o Telegram.")
        else -> VaultError("transport", "Telegram recusou a operação (código $code).")
    }
}

/**
 * Adaptador `VaultTransport` e `TelegramImportTransport` sobre a TDLib 1.8.72 JSON.
 * Toda requisição passa por `VaultChannelPolicy`; uploads respeitam `beforePublish()`/`onPublicationFailed()`
 * para preservar o protocolo `flight:`/`send:`/`find(VG1)` sem duplicação.
 */
class TdlibTransport(
    val session: TdClientSession,
    override val chatId: Long,
    val cacheDir: Path,
    val storageIdentity: StorageIdentity? = null,
    private val tempDir: Path? = null,
    private val transferTimeoutMs: Long = 3_600_000L,
    private val publicationTimeoutMs: Long = 20_000L,
) : VaultTransport, TelegramImportTransport {

    override val environment: String = storageIdentity?.environment ?: "test"

    private val policy = session.policy
    private val normalizedCacheDir = cacheDir.toAbsolutePath().normalize()
    private val downloadLocks = ConcurrentHashMap<Long, ReentrantLock>()
    private val opsLock = ReentrantLock()
    private var activeOps: Int = 0

    init {
        if (policy.allowedChats != setOf(chatId) ||
            (storageIdentity != null && storageIdentity.chatId != chatId)
        ) {
            throw VaultError("forbidden", "O transporte exige a política do canal autorizado.")
        }
    }

    private fun <T> withOperation(control: TransferControl? = null, block: () -> T): T {
        opsLock.withLock { activeOps++ }
        try {
            control?.checkCancelled()
            return try {
                block()
            } catch (exc: TdRequestException) {
                throw translateTdError(exc.code, exc.tdMessage)
            } catch (_: TdTimeoutException) {
                throw VaultError("network", "Tempo de resposta do Telegram excedido.")
            } catch (_: PolicyForbiddenException) {
                throw VaultError("forbidden", "Operação fora do armazenamento autorizado.")
            }
        } finally {
            opsLock.withLock {
                activeOps--
                if (activeOps == 0) {
                    policy.clearAllowedFiles()
                }
            }
        }
    }

    private fun <T> withDownloadSlot(fileId: Long, block: () -> T): T {
        val slot = downloadLocks.computeIfAbsent(fileId) { ReentrantLock() }
        return slot.withLock(block)
    }

    override fun sendDocument(
        fileName: String,
        content: () -> InputStream,
        size: Long,
        caption: String,
        control: TransferControl,
    ): RemoteDocument {
        if (parseCaption(caption) == null) {
            throw VaultError("forbidden", "Documento sem identificação do VaultGram.")
        }
        return withOperation(control) {
            val stagedFile = stageUploadToTempFile(fileName, content, size, control)
            var prelimFileId: Long? = null
            try {
                val (inputFile, fid) = preupload(stagedFile, size, control)
                prelimFileId = fid
                try {
                    control.beforePublish()
                } catch (exc: VaultError) {
                    cancelFile(
                        tdJsonObject(
                            "@type" to TdJsonString("cancelPreliminaryUploadFile"),
                            "file_id" to TdJsonLong(fid),
                        ),
                    )
                    throw exc
                }

                val sendReq = tdJsonObject(
                    "@type" to TdJsonString("sendMessage"),
                    "chat_id" to TdJsonLong(chatId),
                    "input_message_content" to tdJsonObject(
                        "@type" to TdJsonString("inputMessageDocument"),
                        "document" to tdJsonObject(
                            "@type" to TdJsonString("inputDocument"),
                            "document" to inputFile,
                            "disable_content_type_detection" to TdJsonBool(true),
                        ),
                        "caption" to tdJsonObject(
                            "@type" to TdJsonString("formattedText"),
                            "text" to TdJsonString(caption),
                        ),
                    ),
                )

                val sent = try {
                    session.call(sendReq, timeoutMs = publicationTimeoutMs)
                } catch (exc: TdRequestException) {
                    if (exc.code in REJECTABLE_HTTP_CODES) {
                        control.onPublicationFailed()
                    }
                    throw exc
                } catch (_: TdTimeoutException) {
                    throw VaultError("send_unconfirmed", "Resposta de publicação indisponível.")
                } finally {
                    prelimFileId?.let { policy.removePreliminaryId(it) }
                    prelimFileId = null
                }

                val finalMessage = awaitSendOutcome(sent, size, control)
                val doc = parseRemoteDocument(finalMessage)
                if (doc == null || doc.ref.chatId != chatId || doc.caption != caption) {
                    throw VaultError("send_unconfirmed", "O Telegram não confirmou o documento enviado.")
                }
                control.onProgress(doc.size, doc.size)
                doc
            } finally {
                prelimFileId?.let { policy.removePreliminaryId(it) }
                runCatching { Files.deleteIfExists(stagedFile) }
            }
        }
    }

    private fun awaitSendOutcome(
        sent: TdJsonObject,
        expectedSize: Long,
        control: TransferControl,
    ): TdJsonObject {
        if (sent["sending_state"] == null || sent["sending_state"] is TdJsonNull) {
            return sent
        }
        val pendingId = sent.longOrNull("id")
            ?: throw VaultError("send_unconfirmed", "Resposta de envio sem message_id.")
        val pendingFileId = sent.objOrNull("content")
            ?.objOrNull("document")
            ?.objOrNull("document")
            ?.longOrNull("id")

        val releaseWatch = pendingFileId?.let { fid ->
            session.watchFile(fid) { fileObj ->
                val uploaded = fileObj.objOrNull("remote")?.longOrNull("uploaded_size") ?: 0L
                control.onProgress(uploaded, expectedSize)
            }
        }
        // A publicação já começou: aguarda o ID definitivo sem cancelar/apagar a mensagem.
        val update = try {
            session.pumpUntil(
                predicate = { msg ->
                    val kind = msg.type
                    val matchesChat = msg.objOrNull("message")?.longOrNull("chat_id") == chatId
                    val matchesId = msg.longOrNull("old_message_id") == pendingId
                    if (matchesChat && matchesId &&
                        (kind == "updateMessageSendSucceeded" || kind == "updateMessageSendFailed")
                    ) {
                        msg
                    } else {
                        null
                    }
                },
                timeoutMs = publicationTimeoutMs,
            )
        } catch (_: TdTimeoutException) {
            throw VaultError("send_unconfirmed", "Confirmação de publicação indisponível.")
        } finally {
            releaseWatch?.invoke()
        }

        if (update.type == "updateMessageSendFailed") {
            control.onPublicationFailed()
            val err = update.objOrNull("error")
            throw translateTdError(
                code = err?.intOrNull("code") ?: 500,
                message = err?.stringOrNull("message") ?: "",
            )
        }
        return update.objOrNull("message")
            ?: throw VaultError("send_unconfirmed", "Confirmação de publicação incompleta.")
    }

    private fun preupload(
        stagedFile: Path,
        size: Long,
        control: TransferControl,
    ): Pair<TdJsonObject, Long> {
        control.checkCancelled()
        val priority = control.priority.coerceIn(1, 32)
        val pathStr = stagedFile.toAbsolutePath().normalize().toString()
        policy.addPreliminaryPath(pathStr)
        val fileObj = try {
            session.call(
                tdJsonObject(
                    "@type" to TdJsonString("preliminaryUploadFile"),
                    "file" to tdJsonObject(
                        "@type" to TdJsonString("inputFileLocal"),
                        "path" to TdJsonString(pathStr),
                    ),
                    "file_type" to tdJsonObject("@type" to TdJsonString("fileTypeDocument")),
                    "priority" to TdJsonLong(priority.toLong()),
                ),
                timeoutMs = transferTimeoutMs,
                checkCancelled = control.checkCancelled,
            )
        } catch (exc: TdTimeoutException) {
            policy.removePreliminaryPath(pathStr)
            checkAmbiguousInterruption(control)
            throw exc
        } catch (t: Throwable) {
            policy.removePreliminaryPath(pathStr)
            throw t
        }

        val fileId = fileObj.longOrNull("id")
            ?: run {
                policy.removePreliminaryPath(pathStr)
                throw VaultError("transport", "TDLib não retornou file_id para upload preliminar.")
            }
        policy.addPreliminaryId(fileId)

        var active = false
        fun isReady(info: TdJsonObject, fromUpdate: Boolean): Boolean {
            val remote = info.objOrNull("remote")
            val uploaded = remote?.longOrNull("uploaded_size") ?: 0L
            control.onProgress(uploaded, size)
            val completed = remote?.boolOrNull("is_uploading_completed") == true
            if (completed || uploaded >= size) {
                return true
            }
            val isActive = remote?.boolOrNull("is_uploading_active") == true
            if (fromUpdate && active && !isActive) {
                throw VaultError("network", "O upload preliminar terminou antes do fim do volume.")
            }
            active = isActive
            return false
        }

        val releaseWatch = session.watchFile(fileId)
        try {
            if (!isReady(fileObj, fromUpdate = false)) {
                session.waitFile(
                    fileId = fileId,
                    predicate = { info -> if (isReady(info, fromUpdate = true)) true else null },
                    timeoutMs = transferTimeoutMs,
                    checkCancelled = control.checkCancelled,
                )
            }
            control.checkCancelled()
        } catch (exc: VaultError) {
            try {
                cancelFile(
                    tdJsonObject(
                        "@type" to TdJsonString("cancelPreliminaryUploadFile"),
                        "file_id" to TdJsonLong(fileId),
                    ),
                )
            } finally {
                policy.removePreliminaryId(fileId)
                policy.removePreliminaryPath(pathStr)
            }
            throw exc
        } catch (exc: TdTimeoutException) {
            try {
                cancelFile(
                    tdJsonObject(
                        "@type" to TdJsonString("cancelPreliminaryUploadFile"),
                        "file_id" to TdJsonLong(fileId),
                    ),
                )
            } finally {
                policy.removePreliminaryId(fileId)
                policy.removePreliminaryPath(pathStr)
            }
            throw exc
        } finally {
            releaseWatch()
            policy.removePreliminaryPath(pathStr)
        }

        return tdJsonObject(
            "@type" to TdJsonString("inputFileId"),
            "id" to TdJsonLong(fileId),
        ) to fileId
    }

    private fun stageUploadToTempFile(
        fileName: String,
        content: () -> InputStream,
        size: Long,
        control: TransferControl,
    ): Path {
        val baseDir = tempDir?.also { Files.createDirectories(it) }
        val safeSuffix = fileName.replace(Regex("[^A-Za-z0-9._-]"), "_").take(48).ifEmpty { "part" }
        val tempFile = if (baseDir != null) {
            Files.createTempFile(baseDir, "vg-up-", "-$safeSuffix")
        } else {
            Files.createTempFile("vg-up-", "-$safeSuffix")
        }
        try {
            val buffer = ByteArray(VolumeStreaming.DEFAULT_BUFFER_SIZE)
            var written = 0L
            content().use { input ->
                Files.newOutputStream(tempFile).use { output ->
                    while (true) {
                        control.checkCancelled()
                        val read = input.read(buffer)
                        if (read < 0) break
                        if (read == 0) continue
                        output.write(buffer, 0, read)
                        written += read.toLong()
                    }
                    output.flush()
                }
            }
            if (size >= 0L && written != size) {
                throw VaultError("source_changed", "Tamanho lido no upload diverge do esperado.")
            }
            return tempFile
        } catch (t: Throwable) {
            runCatching { Files.deleteIfExists(tempFile) }
            throw t
        }
    }

    override fun listDocuments(): List<RemoteDocument> = withOperation {
        val docs = ArrayList<RemoteDocument>()
        for (msg in iterateHistory(deadlineNs = null)) {
            parseRemoteDocument(msg)?.let(docs::add)
        }
        docs
    }

    override fun findDocument(caption: String): RemoteDocument? = withOperation {
        var sawPending = false
        val deadlineNs = System.nanoTime() + publicationTimeoutMs * 1_000_000L
        for (msg in iterateHistory(deadlineNs = deadlineNs)) {
            val text = msg.objOrNull("content")?.objOrNull("caption")?.stringOrNull("text")
            if (text != caption) continue
            parseRemoteDocument(msg)?.let { return@withOperation it }
            val sendingType = msg.objOrNull("sending_state")?.type
            if (sendingType == "messageSendingStatePending") {
                sawPending = true
            }
        }
        if (sawPending) {
            throw VaultError("network", "O Telegram ainda processa o envio anterior.")
        }
        null
    }

    private fun iterateHistory(deadlineNs: Long?): Sequence<TdJsonObject> = sequence {
        var cursor = 0L
        while (true) {
            val timeoutMs = if (deadlineNs != null) {
                val rem = (deadlineNs - System.nanoTime()) / 1_000_000L
                if (rem <= 0L) throw TdTimeoutException("getChatHistory")
                rem
            } else {
                session.defaultTimeoutMs
            }
            val page = session.call(
                tdJsonObject(
                    "@type" to TdJsonString("getChatHistory"),
                    "chat_id" to TdJsonLong(chatId),
                    "from_message_id" to TdJsonLong(cursor),
                    "offset" to TdJsonLong(0L),
                    "limit" to TdJsonLong(100L),
                    "only_local" to TdJsonBool(false),
                ),
                timeoutMs = timeoutMs,
            )
            val messages = page.arrayOrNull("messages")
                ?.elements
                ?.mapNotNull { it as? TdJsonObject }
                ?.filter { msg ->
                    msg.longOrNull("chat_id") == chatId &&
                        (cursor == 0L || (msg.longOrNull("id") ?: Long.MAX_VALUE) < cursor)
                }
                .orEmpty()
            if (messages.isEmpty()) return@sequence
            yieldAll(messages)
            cursor = messages.minOf { it.longOrNull("id") ?: Long.MAX_VALUE }
        }
    }

    override fun downloadDocument(
        ref: MessageRef,
        caption: String,
        output: OutputStream,
        control: TransferControl,
    ) {
        if (ref.chatId != chatId || ref.messageId <= 0L) {
            throw VaultError("forbidden", "Referência fora do armazenamento autorizado.")
        }
        withOperation(control) {
            val message = try {
                session.call(
                    tdJsonObject(
                        "@type" to TdJsonString("getMessage"),
                        "chat_id" to TdJsonLong(chatId),
                        "message_id" to TdJsonLong(ref.messageId),
                    ),
                    checkCancelled = control.checkCancelled,
                )
            } catch (exc: TdRequestException) {
                throw translateTdError(exc.code, exc.tdMessage, lookup = true)
            }
            val doc = parseRemoteDocument(message)
            if (doc == null || doc.ref != ref || doc.caption != caption) {
                throw VaultError("remote_identity", "Referência ou legenda remota divergente.")
            }
            val fileObj = message.objOrNull("content")
                ?.objOrNull("document")
                ?.objOrNull("document")
                ?: throw VaultError("remote_identity", "Mensagem remota sem objeto file.")
            val fileId = fileObj.longOrNull("id")
                ?: throw VaultError("remote_identity", "Arquivo remoto sem file_id.")

            withDownloadSlot(fileId) {
                downloadFileToStream(fileObj, doc, output, control, maxBytes = null)
            }
        }
    }

    private fun downloadFileToStream(
        fileObj: TdJsonObject,
        doc: RemoteDocument,
        output: OutputStream,
        control: TransferControl?,
        maxBytes: Int?,
    ) {
        val fileId = fileObj.longOrNull("id")
            ?: throw VaultError("remote_identity", "Arquivo remoto sem file_id.")
        val wasCached = fileObj.objOrNull("local")?.boolOrNull("is_downloading_completed") == true
        val priority = (control?.priority ?: 16).coerceIn(1, 32)

        val releaseWatch = session.watchFile(fileId) { update ->
            val downloaded = update.objOrNull("local")?.longOrNull("downloaded_size") ?: 0L
            control?.onProgress(downloaded, doc.size)
        }
        policy.addDownloadId(fileId)
        val result = try {
            session.call(
                tdJsonObject(
                    "@type" to TdJsonString("downloadFile"),
                    "file_id" to TdJsonLong(fileId),
                    "priority" to TdJsonLong(priority.toLong()),
                    "offset" to TdJsonLong(0L),
                    "limit" to TdJsonLong(0L),
                    "synchronous" to TdJsonBool(true),
                ),
                timeoutMs = transferTimeoutMs,
                checkCancelled = control?.checkCancelled,
            )
        } catch (exc: VaultError) {
            if (control != null && exc.code in setOf("paused", "cancelled")) {
                cancelFile(
                    tdJsonObject(
                        "@type" to TdJsonString("cancelDownloadFile"),
                        "file_id" to TdJsonLong(fileId),
                        "only_if_pending" to TdJsonBool(false),
                    ),
                )
            }
            throw exc
        } catch (exc: TdTimeoutException) {
            if (control != null) {
                cancelFile(
                    tdJsonObject(
                        "@type" to TdJsonString("cancelDownloadFile"),
                        "file_id" to TdJsonLong(fileId),
                        "only_if_pending" to TdJsonBool(false),
                    ),
                )
            }
            throw exc
        } finally {
            releaseWatch()
            policy.removeDownloadId(fileId)
        }

        val local = result.objOrNull("local")
        val completed = local?.boolOrNull("is_downloading_completed") == true
        val localPathRaw = local?.stringOrNull("path")
        if (!completed || localPathRaw.isNullOrEmpty()) {
            throw VaultError("network", "Download incompleto no TDLib.")
        }
        val localPath = Path.of(localPathRaw).toAbsolutePath().normalize()
        if (!Files.isRegularFile(localPath) || !localPath.startsWith(normalizedCacheDir)) {
            throw VaultError("forbidden", "Arquivo retornado fora do cache do TDLib.")
        }

        val buffer = ByteArray(VolumeStreaming.DEFAULT_BUFFER_SIZE)
        var totalRead = 0L
        Files.newInputStream(localPath).use { input ->
            while (true) {
                control?.checkCancelled()
                val read = input.read(buffer)
                if (read < 0) break
                if (read == 0) continue
                totalRead += read.toLong()
                if (maxBytes != null && totalRead > maxBytes.toLong()) {
                    throw VaultError("integrity", "Documento remoto excede o limite de tamanho.")
                }
                output.write(buffer, 0, read)
            }
        }
        output.flush()
        control?.onProgress(doc.size, doc.size)

        if (!wasCached && local.boolOrNull("can_be_deleted") == true) {
            runCatching {
                session.call(
                    tdJsonObject(
                        "@type" to TdJsonString("deleteFile"),
                        "file_id" to TdJsonLong(fileId),
                    ),
                )
            }
        }
    }

    // ---- TelegramImportTransport (cópia remota autorizada sem reupload) ----

    override fun resolveImportSource(address: String): TelegramSource {
        val value = address.trim()
        return withOperation {
            val chat = when {
                ADDRESS_ID_REGEX.matches(value) -> fetchImportChat(value.toLong())
                ADDRESS_USERNAME_REGEX.matches(value) -> {
                    val req = tdJsonObject(
                        "@type" to TdJsonString("searchPublicChat"),
                        "username" to TdJsonString(value.substring(1)),
                    )
                    importRequest(req)
                }
                else -> throw VaultError("import_source", "Informe o @usuário público ou o ID da conversa.")
            }
            parseImportSource(chat)
        }
    }

    override fun importDocuments(chatId: Long, query: String, cursor: Long): TelegramPage = withOperation {
        if (!isValidImportChatId(chatId)) {
            throw VaultError("import_source", "Selecione uma conversa válida do Telegram.")
        }
        parseImportSource(fetchImportChat(chatId))
        val page = importRequest(
            tdJsonObject(
                "@type" to TdJsonString("searchChatMessages"),
                "chat_id" to TdJsonLong(chatId),
                "query" to TdJsonString(query),
                "from_message_id" to TdJsonLong(cursor),
                "offset" to TdJsonLong(0L),
                "limit" to TdJsonLong(50L),
                "filter" to tdJsonObject("@type" to TdJsonString("searchMessagesFilterDocument")),
            ),
        )
        val docs = page.arrayOrNull("messages")
            ?.elements
            ?.mapNotNull { it as? TdJsonObject }
            ?.mapNotNull { parseImportDocument(it, chatId) }
            .orEmpty()
        val after = page.longOrNull("next_from_message_id")
        val nextCursor = if (isServerMessageId(after) && (cursor == 0L || after!! < cursor)) after else null
        TelegramPage(documents = docs, nextCursor = nextCursor)
    }

    override fun readImportManifest(expected: TelegramDocument, maxBytes: Int): ByteArray {
        val size = expected.size
        if (expected.kind != "manifest" || size == null || size !in 1L..MAX_METADATA_BYTES.toLong() || size > maxBytes.toLong()) {
            throw VaultError("import_protocol", "Arquivo fora dos limites de manifesto.")
        }
        return withOperation {
            val (doc, fileObj, props) = fetchImportSourceMessage(
                ref = expected.ref,
                caption = expected.caption,
                size = size,
                control = null,
            )
            if (doc != expected || props.boolOrNull("can_be_saved") != true) {
                throw VaultError("import_protected", "O manifesto mudou ou o Telegram restringiu sua leitura.")
            }
            val fileId = fileObj.longOrNull("id")
                ?: throw VaultError("remote_identity", "Manifesto sem file_id.")
            val out = java.io.ByteArrayOutputStream()
            withDownloadSlot(fileId) {
                policy.permitImportManifestDownload(fileId) {
                    downloadFileToStream(
                        fileObj = fileObj,
                        doc = RemoteDocument(doc.ref, doc.caption, size),
                        output = out,
                        control = null,
                        maxBytes = size.toInt(),
                    )
                }
            }
            val raw = out.toByteArray()
            if (raw.size.toLong() != size) {
                throw VaultError("integrity", "Tamanho do manifesto recebido divergente.")
            }
            raw
        }
    }

    override fun copyDocument(
        sourceRef: MessageRef,
        sourceCaption: String,
        size: Long,
        targetCaption: String,
        control: TransferControl,
    ): RemoteDocument = withOperation(control) {
        val ns = storageIdentity?.namespace ?: parseCaption(targetCaption)?.getStringOrNull("ns")
        if (ns == null || !isValidCopyCaption(targetCaption, ns)) {
            throw VaultError("forbidden", "A cópia precisa de identificação do perfil ativo.")
        }
        fetchImportSourceMessage(sourceRef, sourceCaption, size, control)
        val req = buildCopyRequest(chatId, sourceRef.chatId, sourceRef.messageId, targetCaption)
        control.beforePublish()
        val sent = try {
            importRequest(req, control)
        } catch (exc: TdRequestException) {
            if (exc.code in REJECTABLE_HTTP_CODES) {
                control.onPublicationFailed()
            }
            throw exc
        } catch (_: TdTimeoutException) {
            throw VaultError("send_unconfirmed", "O Telegram ainda não confirmou a cópia.")
        }
        val finalMessage = awaitSendOutcome(sent, size, control)
        val result = parseRemoteDocument(finalMessage)
        if (result == null || !isServerMessageId(result.ref.messageId)) {
            throw VaultError("send_unconfirmed", "O Telegram ainda não confirmou a cópia.")
        }
        control.onProgress(result.size, size)
        result
    }

    private fun importRequest(req: TdJsonObject, control: TransferControl? = null): TdJsonObject =
        policy.permitImportRequest(req) {
            session.call(req, timeoutMs = publicationTimeoutMs, checkCancelled = control?.checkCancelled)
        }

    private fun fetchImportChat(sourceChatId: Long): TdJsonObject {
        if (!isValidImportChatId(sourceChatId)) {
            throw VaultError("import_source", "Selecione uma conversa válida do Telegram.")
        }
        val chat = importRequest(
            tdJsonObject(
                "@type" to TdJsonString("getChat"),
                "chat_id" to TdJsonLong(sourceChatId),
            ),
        )
        if (chat.longOrNull("id") != sourceChatId) {
            throw VaultError("import_source", "O Telegram retornou outra conversa.")
        }
        return chat
    }

    private fun parseImportSource(chat: TdJsonObject): TelegramSource {
        val chatType = chat.objOrNull("type")?.type
        if (chatType !in ALLOWED_SOURCE_CHAT_TYPES) {
            throw VaultError("import_source", "Tipo de conversa indisponível para importação.")
        }
        if (chat.boolOrNull("has_protected_content") == true) {
            throw VaultError("import_protected", "O conteúdo desta conversa é protegido pelo Telegram.")
        }
        val id = chat.longOrNull("id") ?: throw VaultError("import_source", "Conversa inválida.")
        if (!isValidImportChatId(id)) {
            throw VaultError("import_source", "Conversa inválida.")
        }
        return TelegramSource(
            chatId = id,
            title = chat.stringOrNull("title")?.takeIf { it.isNotBlank() } ?: id.toString(),
            protectedContent = false,
        )
    }

    private fun fetchImportSourceMessage(
        ref: MessageRef,
        caption: String,
        size: Long,
        control: TransferControl?,
    ): Triple<TelegramDocument, TdJsonObject, TdJsonObject> {
        parseImportSource(fetchImportChat(ref.chatId))
        val msg = importRequest(
            tdJsonObject(
                "@type" to TdJsonString("getMessage"),
                "chat_id" to TdJsonLong(ref.chatId),
                "message_id" to TdJsonLong(ref.messageId),
            ),
            control,
        )
        val doc = parseImportDocument(msg, ref.chatId)
        if (doc == null || doc.ref != ref || doc.caption != caption || doc.size != size) {
            throw VaultError("remote_identity", "O documento de origem mudou ou está indisponível.")
        }
        val props = importRequest(
            tdJsonObject(
                "@type" to TdJsonString("getMessageProperties"),
                "chat_id" to TdJsonLong(ref.chatId),
                "message_id" to TdJsonLong(ref.messageId),
            ),
            control,
        )
        if (props.boolOrNull("can_be_forwarded") != true ||
            props.boolOrNull("can_be_copied") != true ||
            props.boolOrNull("has_protected_content_by_current_user") == true ||
            props.boolOrNull("has_protected_content_by_other_user") == true
        ) {
            throw VaultError("import_protected", "Documento protegido ou com cópia restrita pelo Telegram.")
        }
        val fileObj = msg.objOrNull("content")
            ?.objOrNull("document")
            ?.objOrNull("document")
            ?: throw VaultError("remote_identity", "Mensagem de origem sem arquivo.")
        return Triple(doc, fileObj, props)
    }

    private fun cancelFile(request: TdJsonObject) {
        val ok = runCatching {
            session.call(request, timeoutMs = 15_000L).type == "ok"
        }.getOrDefault(false)
        if (!ok) {
            throw VaultError("interrupt_unconfirmed", "TDLib não confirmou a interrupção da transferência.")
        }
    }

    private fun checkAmbiguousInterruption(control: TransferControl) {
        try {
            control.checkCancelled()
        } catch (_: VaultError) {
            throw VaultError("interrupt_unconfirmed", "TDLib ainda não confirmou o resultado do envio.")
        }
    }

    companion object {
        fun parseRemoteDocument(message: TdJsonObject): RemoteDocument? {
            if (message["sending_state"] != null && message["sending_state"] !is TdJsonNull) {
                return null
            }
            val content = message.objOrNull("content") ?: return null
            if (content.type != "messageDocument") return null
            val docObj = content.objOrNull("document") ?: return null
            val fileObj = docObj.objOrNull("document") ?: return null
            val remoteObj = fileObj.objOrNull("remote") ?: return null
            if (remoteObj.boolOrNull("is_uploading_completed") != true) return null
            val chatId = message.longOrNull("chat_id") ?: return null
            val messageId = message.longOrNull("id") ?: return null
            val uniqueId = remoteObj.stringOrNull("unique_id") ?: return null
            if (messageId <= 0L || uniqueId.isEmpty()) return null
            val caption = content.objOrNull("caption")?.stringOrNull("text") ?: ""
            if (parseCaption(caption) == null) return null
            val size = fileObj.longOrNull("size") ?: 0L
            return RemoteDocument(
                ref = MessageRef(chatId = chatId, messageId = messageId, uniqueId = uniqueId),
                caption = caption,
                size = size,
            )
        }

        fun parseImportDocument(message: TdJsonObject, expectedChatId: Long): TelegramDocument? {
            val chatId = message.longOrNull("chat_id") ?: return null
            val messageId = message.longOrNull("id") ?: return null
            if (chatId != expectedChatId || !isServerMessageId(messageId)) return null
            if (message["sending_state"] != null && message["sending_state"] !is TdJsonNull) return null
            val content = message.objOrNull("content") ?: return null
            if (content.type != "messageDocument") return null
            val docObj = content.objOrNull("document") ?: return null
            val fileObj = docObj.objOrNull("document") ?: return null
            val remoteObj = fileObj.objOrNull("remote") ?: return null
            if (remoteObj.boolOrNull("is_uploading_completed") != true) return null
            val uniqueId = remoteObj.stringOrNull("unique_id") ?: return null
            if (uniqueId.isEmpty()) return null
            val rawCaption = content.objOrNull("caption")?.stringOrNull("text") ?: ""
            val kind = telegramDocumentKind(rawCaption)
            val rawSize = fileObj.longOrNull("size")
            val validSize = if (rawSize != null && rawSize > 0L) rawSize else null
            val rawDate = message.longOrNull("date")
            val validDate = if (rawDate != null && rawDate in 1L until MAX_TELEGRAM_DATE_EXCLUSIVE) rawDate else null
            val name = docObj.stringOrNull("file_name") ?: ""
            val mime = docObj.stringOrNull("mime_type")?.takeIf { it.isNotEmpty() }
            return TelegramDocument(
                ref = MessageRef(chatId = chatId, messageId = messageId, uniqueId = uniqueId),
                name = name,
                size = validSize,
                date = validDate,
                mime = mime,
                caption = if (kind != "document") rawCaption else "",
            )
        }
    }
}
