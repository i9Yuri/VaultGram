package com.vaultgram.transport

import com.vaultgram.core.MAX_METADATA_BYTES
import com.vaultgram.core.SERVER_ID_UNIT
import com.vaultgram.core.TDLIB_CHANNEL_ID_BASE
import com.vaultgram.core.copyCaption
import com.vaultgram.core.isHex64
import com.vaultgram.core.isId
import com.vaultgram.core.isNamespace
import com.vaultgram.core.parseCaption
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock
import kotlin.math.abs

private const val MAX_CHAT_ID_EXCLUSIVE: Long = 1L shl 53
private const val MAX_SERVER_MESSAGE_ID_EXCLUSIVE: Long = 1L shl 51
private val USERNAME_REGEX = Regex("^[A-Za-z0-9_]{1,32}$")

private val AUTH_OPS = setOf(
    "setTdlibParameters",
    "setAuthenticationPhoneNumber",
    "checkAuthenticationCode",
    "setAuthenticationEmailAddress",
    "checkAuthenticationEmailCode",
    "checkAuthenticationPassword",
    "close",
    "getOption",
)
private val CHAT_BOUND_OPS = setOf(
    "getChat",
    "getMessage",
    "getChatHistory",
    "searchChatMessages",
    "sendMessage",
)
private val FILE_OPS = setOf("downloadFile", "deleteFile")
private val PURGE_REQUESTS = setOf("getMessages", "deleteMessages")
private val CHAT_KEYS = setOf("chat_id", "from_chat_id")

private val PRELIM_UPLOAD_KEYS = setOf("@type", "file", "file_type", "priority")
private val CANCEL_PRELIM_KEYS = setOf("@type", "file_id")
private val CANCEL_DOWNLOAD_KEYS = setOf("@type", "file_id", "only_if_pending")
private val IMPORT_DOWNLOAD_KEYS = setOf("@type", "file_id", "priority", "offset", "limit", "synchronous")
private val SEARCH_CHAT_MESSAGES_KEYS = setOf(
    "@type",
    "chat_id",
    "query",
    "from_message_id",
    "offset",
    "limit",
    "filter",
)

class PolicyForbiddenException(message: String) : RuntimeException(message)

fun isServerMessageId(value: Long?): Boolean =
    value != null &&
        value > 0L &&
        value < MAX_SERVER_MESSAGE_ID_EXCLUSIVE &&
        value % SERVER_ID_UNIT == 0L

fun isValidImportChatId(chatId: Long?): Boolean =
    chatId != null && chatId != 0L && chatId != Long.MIN_VALUE && abs(chatId) < MAX_CHAT_ID_EXCLUSIVE

fun buildCopyRequest(chatId: Long, sourceChatId: Long, messageId: Long, caption: String): TdJsonObject =
    tdJsonObject(
        "@type" to TdJsonString("sendMessage"),
        "chat_id" to TdJsonLong(chatId),
        "input_message_content" to tdJsonObject(
            "@type" to TdJsonString("inputMessageForwarded"),
            "from_chat_id" to TdJsonLong(sourceChatId),
            "message_id" to TdJsonLong(messageId),
            "copy_options" to tdJsonObject(
                "@type" to TdJsonString("messageCopyOptions"),
                "send_copy" to TdJsonBool(true),
                "replace_caption" to TdJsonBool(true),
                "new_caption" to tdJsonObject(
                    "@type" to TdJsonString("formattedText"),
                    "text" to TdJsonString(caption),
                ),
            ),
        ),
    )

fun isValidCopyCaption(caption: String, namespace: String): Boolean {
    if (!isNamespace(namespace)) return false
    val cap = parseCaption(caption) ?: return false
    if (cap.getStringOrNull("t") != "copy" || cap.getStringOrNull("ns") != namespace) return false
    val u = cap.getStringOrNull("u") ?: return false
    val i = cap.getLongOrNull("i") ?: return false
    val h = cap.getStringOrNull("h") ?: return false
    return isId(u) &&
        i in 0L until MAX_METADATA_BYTES.toLong() &&
        isHex64(h) &&
        caption == copyCaption(namespace, u, i.toInt(), h)
}

/**
 * Política deny-by-default para toda chamada JSON enviada à TDLib 1.8.72.
 * Paridade estrita com `vaultgram.poc.policy.Policy` e `VaultChannelPolicy`:
 * - Escrita restrita ao canal autorizado fixo do perfil.
 * - `deleteMessages` e `getMessages` sempre negados.
 * - Leitura/cópia de importação permitida somente em escopo pontual de uso único.
 * - `file_id` só é autorizado após colheita em respostas do canal permitido.
 */
class VaultChannelPolicy private constructor(
    initialAllowedChats: Set<Long>,
    private val authorizedChannelId: Long?,
    private val allowCreateChannel: Boolean,
    private val allowLogout: Boolean,
    private val allowGetMe: Boolean,
    private val channelFixed: Boolean,
) {
    private val lock = ReentrantLock()
    private val _allowedChats: Set<Long> = initialAllowedChats.toSet()
    private val _allowedFiles = HashSet<Long>()
    private val _preliminaryPaths = HashSet<String>()
    private val _preliminaryIds = HashSet<Long>()
    private val _downloadIds = HashSet<Long>()
    private var _supergroupId: Long? = null

    private class ImportScope {
        var request: TdJsonObject? = null
        var fileId: Long? = null
    }

    private class InspectScope {
        var chatId: Long? = null
    }

    private val importScope = ThreadLocal.withInitial { ImportScope() }
    private val inspectScope = ThreadLocal.withInitial { InspectScope() }

    val allowedChats: Set<Long>
        get() = _allowedChats

    var supergroupId: Long?
        get() = lock.withLock { _supergroupId }
        set(value) {
            lock.withLock { _supergroupId = value }
        }

    fun isFileAllowed(fileId: Long): Boolean = lock.withLock { fileId in _allowedFiles }

    fun addPreliminaryPath(path: String) {
        lock.withLock { _preliminaryPaths.add(path) }
    }

    fun removePreliminaryPath(path: String) {
        lock.withLock { _preliminaryPaths.remove(path) }
    }

    fun addPreliminaryId(fileId: Long) {
        lock.withLock { _preliminaryIds.add(fileId) }
    }

    fun removePreliminaryId(fileId: Long) {
        lock.withLock { _preliminaryIds.remove(fileId) }
    }

    fun addDownloadId(fileId: Long) {
        lock.withLock { _downloadIds.add(fileId) }
    }

    fun removeDownloadId(fileId: Long) {
        lock.withLock { _downloadIds.remove(fileId) }
    }

    fun clearAllowedFiles() {
        lock.withLock { _allowedFiles.clear() }
    }

    fun <T> permitImportRequest(request: TdJsonObject, block: () -> T): T {
        val scope = importScope.get()
        if (scope.request != null) {
            throw PolicyForbiddenException("Já existe uma requisição de importação ativa.")
        }
        scope.request = request
        try {
            return block()
        } finally {
            scope.request = null
        }
    }

    fun <T> permitImportManifestDownload(fileId: Long, block: () -> T): T {
        val scope = importScope.get()
        if (scope.fileId != null) {
            throw PolicyForbiddenException("Já existe um download de manifesto ativo.")
        }
        scope.fileId = fileId
        try {
            return block()
        } finally {
            scope.fileId = null
        }
    }

    /**
     * Escopo exclusivo da política de provisionamento para inspecionar um único canal
     * indicado explicitamente (sem `getChats`, sem escrita e sem download de arquivos).
     */
    fun <T> permitInspectChat(chatId: Long, block: () -> T): T {
        if (channelFixed) {
            throw PolicyForbiddenException("O canal do perfil é fixo durante a sessão.")
        }
        if (!isValidImportChatId(chatId)) {
            throw PolicyForbiddenException("Identificador de canal inválido para inspeção.")
        }
        val scope = inspectScope.get()
        if (scope.chatId != null) {
            throw PolicyForbiddenException("Já existe uma inspeção de canal ativa.")
        }
        scope.chatId = chatId
        try {
            return block()
        } finally {
            scope.chatId = null
        }
    }

    fun check(req: TdJsonObject) {
        val kind = req.type ?: throw PolicyForbiddenException("Requisição sem @type.")

        // Exclusão física e getMessages seguem incondicionalmente bloqueados.
        if (kind in PURGE_REQUESTS) {
            throw PolicyForbiddenException("Operação destrutiva bloqueada pela política: $kind")
        }

        val impScope = importScope.get()
        if (impScope.request != null && req == impScope.request) {
            checkImport(req, impScope)
            return
        }

        val manifestFileId = impScope.fileId
        if (kind == "downloadFile" && manifestFileId != null) {
            val priority = req.longOrNull("priority")
            val valid = req.fields.keys == IMPORT_DOWNLOAD_KEYS &&
                req.longOrNull("file_id") == manifestFileId &&
                req.longOrNull("offset") == 0L &&
                req.longOrNull("limit") == 0L &&
                req.boolOrNull("synchronous") == true &&
                priority != null && priority in 1L..32L
            if (!valid) {
                throw PolicyForbiddenException("Download de manifesto fora do escopo permitido.")
            }
            return
        }

        val inspChatId = inspectScope.get().chatId
        if (inspChatId != null && checkInspect(req, kind, inspChatId)) {
            return
        }

        if (kind == "getMessageProperties") {
            throw PolicyForbiddenException("getMessageProperties fora do escopo de importação.")
        }
        if (kind == "getRemoteFile") {
            throw PolicyForbiddenException("getRemoteFile não permitido.")
        }

        lock.withLock {
            when (kind) {
                "preliminaryUploadFile" -> {
                    val fileObj = req.objOrNull("file")
                    val path = fileObj?.stringOrNull("path")
                    val fileType = req.objOrNull("file_type")
                    val priority = req.longOrNull("priority")
                    val valid = req.fields.keys == PRELIM_UPLOAD_KEYS &&
                        fileObj?.type == "inputFileLocal" &&
                        path != null && path in _preliminaryPaths &&
                        fileType?.type == "fileTypeDocument" &&
                        fileType.fields.size == 1 &&
                        priority != null && priority in 1L..32L
                    if (!valid) {
                        throw PolicyForbiddenException("preliminaryUploadFile fora do escopo permitido.")
                    }
                    return
                }
                "cancelPreliminaryUploadFile" -> {
                    val fid = req.longOrNull("file_id")
                    val valid = req.fields.keys == CANCEL_PRELIM_KEYS &&
                        fid != null && fid in _preliminaryIds
                    if (!valid) {
                        throw PolicyForbiddenException("cancelPreliminaryUploadFile fora do escopo permitido.")
                    }
                    return
                }
                "cancelDownloadFile" -> {
                    val fid = req.longOrNull("file_id")
                    val valid = req.fields.keys == CANCEL_DOWNLOAD_KEYS &&
                        fid != null && fid in _downloadIds && fid in _allowedFiles &&
                        req.boolOrNull("only_if_pending") == false
                    if (!valid) {
                        throw PolicyForbiddenException("cancelDownloadFile fora do escopo permitido.")
                    }
                    return
                }
                "getSupergroup" -> {
                    val gid = _supergroupId
                    if (gid == null || req.longOrNull("supergroup_id") != gid) {
                        throw PolicyForbiddenException("getSupergroup fora do canal autorizado.")
                    }
                    return
                }
                "createNewSupergroupChat" -> {
                    val autoDelete = req.longOrNull("message_auto_delete_time") ?: 0L
                    val valid = allowCreateChannel &&
                        req.boolOrNull("is_channel") == true &&
                        req.boolOrNull("is_forum") != true &&
                        req.boolOrNull("for_import") != true &&
                        autoDelete == 0L
                    if (!valid) {
                        throw PolicyForbiddenException("createNewSupergroupChat não permitido.")
                    }
                    return
                }
                "logOut" -> {
                    if (!allowLogout) {
                        throw PolicyForbiddenException("logOut não permitido.")
                    }
                    return
                }
                "getMe" -> {
                    if (!allowGetMe) {
                        throw PolicyForbiddenException("getMe não permitido.")
                    }
                    return
                }
            }

            if (kind in CHAT_BOUND_OPS && !req.containsKey("chat_id")) {
                throw PolicyForbiddenException("$kind: chat_id obrigatório.")
            }
            checkChatIdsRecursive(kind, req)

            when (kind) {
                in AUTH_OPS -> return
                "sendMessage" -> {
                    val content = req.objOrNull("input_message_content")
                    if (content?.type != "inputMessageDocument") {
                        throw PolicyForbiddenException("sendMessage restrito a inputMessageDocument.")
                    }
                    val inputDoc = content.objOrNull("document")
                    if (inputDoc?.type != "inputDocument") {
                        throw PolicyForbiddenException("sendMessage exige inputDocument.")
                    }
                    val innerFile = inputDoc.objOrNull("document")
                    when (innerFile?.type) {
                        "inputFileLocal" -> {
                            if (innerFile.stringOrNull("path").isNullOrEmpty()) {
                                throw PolicyForbiddenException("inputFileLocal sem path.")
                            }
                        }
                        "inputFileId" -> {
                            val fid = innerFile.longOrNull("id")
                            if (fid == null || fid !in _preliminaryIds) {
                                throw PolicyForbiddenException("Arquivo preliminar não pertence à operação ativa.")
                            }
                        }
                        else -> throw PolicyForbiddenException("Tipo de arquivo de envio não permitido.")
                    }
                    return
                }
                in CHAT_BOUND_OPS -> return
                in FILE_OPS -> {
                    val fid = req.longOrNull("file_id")
                    if (fid == null || fid !in _allowedFiles) {
                        throw PolicyForbiddenException("$kind: arquivo não veio de um chat permitido.")
                    }
                    return
                }
                else -> throw PolicyForbiddenException("Operação não permitida: $kind")
            }
        }
    }

    private fun checkInspect(req: TdJsonObject, kind: String, chatId: Long): Boolean {
        val expectedGroupId = TDLIB_CHANNEL_ID_BASE - chatId
        return when (kind) {
            "getChat" -> {
                if (req.longOrNull("chat_id") != chatId) {
                    throw PolicyForbiddenException("Inspeção restrita ao canal indicado.")
                }
                true
            }
            "getChatHistory" -> {
                if (req.longOrNull("chat_id") != chatId) {
                    throw PolicyForbiddenException("Histórico restrito ao canal indicado.")
                }
                true
            }
            "getSupergroup" -> {
                if (req.longOrNull("supergroup_id") != expectedGroupId) {
                    throw PolicyForbiddenException("Supergrupo fora do canal indicado.")
                }
                true
            }
            else -> false
        }
    }

    private fun checkImport(req: TdJsonObject, scope: ImportScope) {
        val kind = req.type
        val valid = when (kind) {
            "searchPublicChat" -> {
                val username = req.stringOrNull("username")
                req.fields.keys == setOf("@type", "username") &&
                    username != null &&
                    USERNAME_REGEX.matches(username)
            }
            "sendMessage" -> {
                val targetChatId = authorizedChannelId
                val content = req.objOrNull("input_message_content")
                val sourceChatId = content?.longOrNull("from_chat_id")
                val messageId = content?.longOrNull("message_id")
                val text = content?.objOrNull("copy_options")
                    ?.objOrNull("new_caption")
                    ?.stringOrNull("text")
                    ?: ""
                val ns = parseCaption(text)?.getStringOrNull("ns")
                targetChatId != null &&
                    isValidImportChatId(sourceChatId) &&
                    isServerMessageId(messageId) &&
                    ns != null &&
                    isValidCopyCaption(text, ns) &&
                    req == buildCopyRequest(targetChatId, sourceChatId!!, messageId!!, text)
            }
            "getChat" -> {
                val sourceChatId = req.longOrNull("chat_id")
                isValidImportChatId(sourceChatId) && req.fields.keys == setOf("@type", "chat_id")
            }
            "getMessage", "getMessageProperties" -> {
                val sourceChatId = req.longOrNull("chat_id")
                val messageId = req.longOrNull("message_id")
                isValidImportChatId(sourceChatId) &&
                    isServerMessageId(messageId) &&
                    req.fields.keys == setOf("@type", "chat_id", "message_id")
            }
            "searchChatMessages" -> {
                val sourceChatId = req.longOrNull("chat_id")
                val query = req.stringOrNull("query")
                val fromMessageId = req.longOrNull("from_message_id")
                val offset = req.longOrNull("offset")
                val limit = req.longOrNull("limit")
                val filter = req.objOrNull("filter")
                isValidImportChatId(sourceChatId) &&
                    req.fields.keys == SEARCH_CHAT_MESSAGES_KEYS &&
                    filter?.type == "searchMessagesFilterDocument" &&
                    filter.fields.size == 1 &&
                    offset == 0L &&
                    limit != null && limit in 1L..50L &&
                    query != null && query.length <= 256 &&
                    fromMessageId != null && (fromMessageId == 0L || isServerMessageId(fromMessageId))
            }
            else -> false
        }
        if (!valid) {
            throw PolicyForbiddenException("Requisição de importação fora do escopo permitido.")
        }
        // Consumo único: evita reutilizar o escopo em uma segunda requisição.
        scope.request = null
    }

    private fun checkChatIdsRecursive(kind: String, value: TdJsonValue) {
        when (value) {
            is TdJsonObject -> {
                for ((key, child) in value.fields) {
                    if (key in CHAT_KEYS) {
                        val cid = (child as? TdJsonLong)?.value
                        if (cid == null || cid !in _allowedChats) {
                            throw PolicyForbiddenException("$kind: chat fora da lista permitida.")
                        }
                    } else if (key == "chat_ids") {
                        val arr = child as? TdJsonArray
                            ?: throw PolicyForbiddenException("$kind: chat_ids inválido.")
                        for (elem in arr.elements) {
                            val cid = (elem as? TdJsonLong)?.value
                            if (cid == null || cid !in _allowedChats) {
                                throw PolicyForbiddenException("$kind: chat fora da lista permitida.")
                            }
                        }
                    }
                    if (child is TdJsonObject || child is TdJsonArray) {
                        checkChatIdsRecursive(kind, child)
                    }
                }
            }
            is TdJsonArray -> {
                for (elem in value.elements) {
                    if (elem is TdJsonObject || elem is TdJsonArray) {
                        checkChatIdsRecursive(kind, elem)
                    }
                }
            }
            else -> Unit
        }
    }

    /**
     * Registra `file.id` presentes em respostas de chats permitidos.
     * Nunca colhe IDs durante escopos de importação, inspeção ou páginas `messages`.
     */
    fun harvest(response: TdJsonObject) {
        val imp = importScope.get()
        if (imp.request != null || imp.fileId != null || inspectScope.get().chatId != null) {
            return
        }
        if (response.type == "messages") {
            return
        }
        lock.withLock {
            harvestRecursive(response)
        }
    }

    private fun harvestRecursive(value: TdJsonValue) {
        when (value) {
            is TdJsonObject -> {
                if (value.type == "file") {
                    value.longOrNull("id")?.let { _allowedFiles.add(it) }
                }
                for (child in value.fields.values) {
                    if (child is TdJsonObject || child is TdJsonArray) {
                        harvestRecursive(child)
                    }
                }
            }
            is TdJsonArray -> {
                for (elem in value.elements) {
                    if (elem is TdJsonObject || elem is TdJsonArray) {
                        harvestRecursive(elem)
                    }
                }
            }
            else -> Unit
        }
    }

    companion object {
        fun forChannel(chatId: Long): VaultChannelPolicy {
            if (!isValidImportChatId(chatId)) {
                throw PolicyForbiddenException("Identificador de canal autorizado inválido.")
            }
            return VaultChannelPolicy(
                initialAllowedChats = setOf(chatId),
                authorizedChannelId = chatId,
                allowCreateChannel = false,
                allowLogout = false,
                allowGetMe = false,
                channelFixed = true,
            )
        }

        fun forProvisioning(
            allowCreateChannel: Boolean = false,
            inspectChatId: Long? = null,
            allowLogout: Boolean = false,
        ): VaultChannelPolicy {
            val chats = if (inspectChatId != null) {
                if (!isValidImportChatId(inspectChatId)) {
                    throw PolicyForbiddenException("Identificador de canal inválido.")
                }
                setOf(inspectChatId)
            } else {
                emptySet()
            }
            return VaultChannelPolicy(
                initialAllowedChats = chats,
                authorizedChannelId = inspectChatId,
                allowCreateChannel = allowCreateChannel,
                allowLogout = allowLogout,
                allowGetMe = true,
                channelFixed = false,
            )
        }
    }
}
