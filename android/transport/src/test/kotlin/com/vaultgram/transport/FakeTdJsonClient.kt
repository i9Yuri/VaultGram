package com.vaultgram.transport

import com.vaultgram.core.SERVER_ID_UNIT
import com.vaultgram.core.TDLIB_CHANNEL_ID_BASE
import java.nio.file.Files
import java.nio.file.Path
import java.util.Collections
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * Simulador determinístico da TDLib 1.8.72 JSON para testes de `:transport`.
 * Imita o comportamento real de permanecer mudo até a primeira requisição enviada.
 */
class FakeTdJsonClient(
    private val cacheDir: Path,
    private val accountId: Long = 42_000_001L,
    private val sessionAlreadyAuthorized: Boolean = false,
) : TdJsonClient {
    data class StoredMessage(
        val chatId: Long,
        val messageId: Long,
        val fileId: Long,
        val fileName: String,
        val caption: String,
        val uniqueId: String,
        val data: ByteArray,
        val date: Long = 1_700_000_000L,
        val mimeType: String = "application/octet-stream",
        val sendingPending: Boolean = false,
        val canBeCopied: Boolean = true,
        val canBeForwarded: Boolean = true,
        val canBeSaved: Boolean = true,
        val protectedByUser: Boolean = false,
    )

    data class StoredChat(
        val chatId: Long,
        val title: String,
        val description: String = "",
        val chatType: String = "chatTypeSupergroup",
        val isChannel: Boolean = true,
        val publicUsernames: List<String> = emptyList(),
        val hasLinkedChat: Boolean = false,
        val isCreator: Boolean = true,
        val isMember: Boolean = true,
        val autoDeleteTime: Long = 0L,
        val hasProtectedContent: Boolean = false,
    )

    private val nextClientId = AtomicInteger(1)
    private val nextServerId = AtomicLong(1L)
    private val nextFileId = AtomicLong(100L)
    private val nextChannelSeq = AtomicLong(500_000L)
    private val outbox = LinkedBlockingQueue<String>()

    val sentRequests: MutableList<TdJsonObject> = Collections.synchronizedList(ArrayList())
    val executedRequests: MutableList<TdJsonObject> = Collections.synchronizedList(ArrayList())

    val chats = ConcurrentHashMap<Long, StoredChat>()
    val publicUsernames = ConcurrentHashMap<String, Long>()
    val messages = ConcurrentHashMap<Pair<Long, Long>, StoredMessage>()
    private val files = ConcurrentHashMap<Long, ByteArray>()
    private val downloadedPaths = ConcurrentHashMap<Long, Path>()
    private val prelimUploads = ConcurrentHashMap<Long, ByteArray>()

    @Volatile var rejectNextCodeOnce: Boolean = false
    @Volatile var rejectNextPasswordOnce: Boolean = false
    @Volatile var requireEmailFlow: Boolean = false
    @Volatile var sendReturnsPendingThenSucceeds: Boolean = false
    @Volatile var sendReturnsPendingThenFails: Boolean = false
    @Volatile var rejectNextSendMessageCode: Int? = null
    @Volatile var dropSendMessageResponse: Boolean = false
    @Volatile var dropSendOutcomeUpdate: Boolean = false
    @Volatile var preuploadEmitsProgressOnly: Boolean = false
    @Volatile var cancelPreuploadReturnsError: Boolean = false
    @Volatile var downloadReturnsPathOutsideCache: Path? = null
    @Volatile var downloadCanBeDeleted: Boolean = true
    @Volatile var onPreliminaryUpload: ((fileId: Long) -> Unit)? = null
    @Volatile var onSendMessage: ((req: TdJsonObject) -> Unit)? = null
    @Volatile var lastDbEncryptionKey: String? = null
    @Volatile var lastApiHash: String? = null

    private var kicked = false

    fun addChat(chat: StoredChat, username: String? = null) {
        chats[chat.chatId] = chat
        if (username != null) {
            publicUsernames[username] = chat.chatId
        }
    }

    fun addMessage(
        chatId: Long,
        caption: String,
        data: ByteArray,
        fileName: String = "doc.bin",
        messageId: Long? = null,
        uniqueId: String? = null,
        sendingPending: Boolean = false,
        canBeCopied: Boolean = true,
        canBeForwarded: Boolean = true,
        canBeSaved: Boolean = true,
        protectedByUser: Boolean = false,
    ): StoredMessage {
        val mid = messageId ?: (nextServerId.getAndIncrement() * SERVER_ID_UNIT)
        val fid = nextFileId.getAndIncrement()
        val uid = uniqueId ?: "uid_${chatId}_$mid"
        val msg = StoredMessage(
            chatId = chatId,
            messageId = mid,
            fileId = fid,
            fileName = fileName,
            caption = caption,
            uniqueId = uid,
            data = data.copyOf(),
            sendingPending = sendingPending,
            canBeCopied = canBeCopied,
            canBeForwarded = canBeForwarded,
            canBeSaved = canBeSaved,
            protectedByUser = protectedByUser,
        )
        messages[chatId to mid] = msg
        files[fid] = data.copyOf()
        return msg
    }

    override fun createClientId(): Int = nextClientId.getAndIncrement()

    override fun execute(requestJson: String): String? {
        val req = TdJson.parseObject(requestJson)
        executedRequests.add(req)
        return TdJson.encode(tdJsonObject("@type" to TdJsonString("ok")))
    }

    override fun receive(timeoutSeconds: Double): String? {
        val ms = (timeoutSeconds * 1_000.0).toLong().coerceAtLeast(1L)
        return outbox.poll(ms, TimeUnit.MILLISECONDS)
    }

    override fun send(clientId: Int, requestJson: String) {
        val req = TdJson.parseObject(requestJson)
        sentRequests.add(req)
        val extra = req.stringOrNull("@extra")
        when (val kind = req.type) {
            "getOption" -> {
                if (!kicked) {
                    kicked = true
                    pushAuthState(tdJsonObject("@type" to TdJsonString("authorizationStateWaitTdlibParameters")))
                }
                reply(extra, tdJsonObject("@type" to TdJsonString("optionValueString"), "value" to TdJsonString("1.8.72")))
            }
            "setTdlibParameters" -> {
                lastDbEncryptionKey = req.stringOrNull("database_encryption_key")
                lastApiHash = req.stringOrNull("api_hash")
                replyOk(extra)
                if (sessionAlreadyAuthorized) {
                    pushAuthState(tdJsonObject("@type" to TdJsonString("authorizationStateReady")))
                } else {
                    pushAuthState(tdJsonObject("@type" to TdJsonString("authorizationStateWaitPhoneNumber")))
                }
            }
            "setAuthenticationPhoneNumber" -> {
                val phone = req.stringOrNull("phone_number") ?: ""
                if (phone.isBlank()) {
                    replyError(extra, 400, "PHONE_NUMBER_INVALID")
                } else {
                    replyOk(extra)
                    pushAuthState(
                        tdJsonObject(
                            "@type" to TdJsonString("authorizationStateWaitCode"),
                            "code_info" to tdJsonObject(
                                "type" to tdJsonObject("@type" to TdJsonString("authenticationCodeTypeTelegramMessage")),
                            ),
                        ),
                    )
                }
            }
            "checkAuthenticationCode" -> {
                if (rejectNextCodeOnce) {
                    rejectNextCodeOnce = false
                    replyError(extra, 400, "PHONE_CODE_INVALID")
                } else {
                    replyOk(extra)
                    if (requireEmailFlow) {
                        pushAuthState(tdJsonObject("@type" to TdJsonString("authorizationStateWaitEmailAddress")))
                    } else {
                        pushAuthState(
                            tdJsonObject(
                                "@type" to TdJsonString("authorizationStateWaitPassword"),
                                "password_hint" to TdJsonString("dica-teste"),
                            ),
                        )
                    }
                }
            }
            "setAuthenticationEmailAddress" -> {
                replyOk(extra)
                pushAuthState(tdJsonObject("@type" to TdJsonString("authorizationStateWaitEmailCode")))
            }
            "checkAuthenticationEmailCode" -> {
                replyOk(extra)
                pushAuthState(
                    tdJsonObject(
                        "@type" to TdJsonString("authorizationStateWaitPassword"),
                        "password_hint" to TdJsonString("dica-teste"),
                    ),
                )
            }
            "checkAuthenticationPassword" -> {
                if (rejectNextPasswordOnce) {
                    rejectNextPasswordOnce = false
                    replyError(extra, 400, "PASSWORD_HASH_INVALID")
                } else {
                    replyOk(extra)
                    pushAuthState(tdJsonObject("@type" to TdJsonString("authorizationStateReady")))
                }
            }
            "getMe" -> {
                reply(extra, tdJsonObject("@type" to TdJsonString("user"), "id" to TdJsonLong(accountId)))
            }
            "close" -> {
                replyOk(extra)
                pushAuthState(tdJsonObject("@type" to TdJsonString("authorizationStateClosed")))
            }
            "createNewSupergroupChat" -> {
                val seq = nextChannelSeq.getAndIncrement()
                val cid = TDLIB_CHANNEL_ID_BASE - seq
                val chat = StoredChat(
                    chatId = cid,
                    title = req.stringOrNull("title") ?: "VaultGram",
                    description = req.stringOrNull("description") ?: "",
                    isChannel = req.boolOrNull("is_channel") == true,
                    autoDeleteTime = req.longOrNull("message_auto_delete_time") ?: 0L,
                )
                chats[cid] = chat
                reply(extra, chatJson(chat))
            }
            "searchPublicChat" -> {
                val username = req.stringOrNull("username") ?: ""
                val cid = publicUsernames[username]
                val chat = cid?.let { chats[it] }
                if (chat == null) {
                    replyError(extra, 400, "USERNAME_NOT_OCCUPIED")
                } else {
                    reply(extra, chatJson(chat))
                }
            }
            "getChat" -> {
                val cid = req.longOrNull("chat_id") ?: 0L
                val chat = chats[cid]
                if (chat == null) {
                    replyError(extra, 404, "Chat not found")
                } else {
                    reply(extra, chatJson(chat))
                }
            }
            "getSupergroup" -> {
                val gid = req.longOrNull("supergroup_id") ?: 0L
                val chat = chats[TDLIB_CHANNEL_ID_BASE - gid]
                if (chat == null) {
                    replyError(extra, 404, "Supergroup not found")
                } else {
                    reply(extra, supergroupJson(gid, chat))
                }
            }
            "getChatHistory" -> {
                val cid = req.longOrNull("chat_id") ?: 0L
                val cursor = req.longOrNull("from_message_id") ?: 0L
                val limit = req.intOrNull("limit") ?: 100
                val list = messages.values
                    .filter { it.chatId == cid && (cursor == 0L || it.messageId < cursor) }
                    .sortedByDescending { it.messageId }
                    .take(limit)
                    .map(::messageJson)
                reply(
                    extra,
                    tdJsonObject(
                        "@type" to TdJsonString("messages"),
                        "messages" to TdJsonArray(list),
                    ),
                )
            }
            "searchChatMessages" -> {
                val cid = req.longOrNull("chat_id") ?: 0L
                val query = req.stringOrNull("query") ?: ""
                val cursor = req.longOrNull("from_message_id") ?: 0L
                val limit = req.intOrNull("limit") ?: 50
                val matches = messages.values
                    .filter {
                        it.chatId == cid &&
                            (cursor == 0L || it.messageId <= cursor) &&
                            (query.isEmpty() || it.fileName.contains(query))
                    }
                    .sortedByDescending { it.messageId }
                val page = matches.take(limit)
                val next = if (matches.size > limit) matches[limit].messageId else 0L
                reply(
                    extra,
                    tdJsonObject(
                        "@type" to TdJsonString("messages"),
                        "messages" to TdJsonArray(page.map(::messageJson)),
                        "next_from_message_id" to TdJsonLong(next),
                    ),
                )
            }
            "getMessage" -> {
                val cid = req.longOrNull("chat_id") ?: 0L
                val mid = req.longOrNull("message_id") ?: 0L
                val msg = messages[cid to mid]
                if (msg == null) {
                    replyError(extra, 404, "Message not found")
                } else {
                    reply(extra, messageJson(msg))
                }
            }
            "getMessageProperties" -> {
                val cid = req.longOrNull("chat_id") ?: 0L
                val mid = req.longOrNull("message_id") ?: 0L
                val msg = messages[cid to mid]
                if (msg == null) {
                    replyError(extra, 404, "Message not found")
                } else {
                    reply(
                        extra,
                        tdJsonObject(
                            "@type" to TdJsonString("messageProperties"),
                            "can_be_forwarded" to TdJsonBool(msg.canBeForwarded),
                            "can_be_copied" to TdJsonBool(msg.canBeCopied),
                            "can_be_saved" to TdJsonBool(msg.canBeSaved),
                            "has_protected_content_by_current_user" to TdJsonBool(msg.protectedByUser),
                            "has_protected_content_by_other_user" to TdJsonBool(false),
                        ),
                    )
                }
            }
            "preliminaryUploadFile" -> {
                val pathStr = req.objOrNull("file")?.stringOrNull("path") ?: ""
                val data = Files.readAllBytes(Path.of(pathStr))
                val fid = nextFileId.getAndIncrement()
                prelimUploads[fid] = data
                files[fid] = data
                if (preuploadEmitsProgressOnly) {
                    reply(extra, fileJson(fid, data.size.toLong(), uploaded = data.size.toLong() / 2, uploadDone = false, uploadActive = true))
                    onPreliminaryUpload?.invoke(fid)
                } else {
                    reply(extra, fileJson(fid, data.size.toLong(), uploaded = 0L, uploadDone = false, uploadActive = true))
                    push(
                        tdJsonObject(
                            "@type" to TdJsonString("updateFile"),
                            "file" to fileJson(fid, data.size.toLong(), uploaded = data.size.toLong(), uploadDone = true, uploadActive = false),
                        ),
                    )
                    onPreliminaryUpload?.invoke(fid)
                }
            }
            "cancelPreliminaryUploadFile" -> {
                if (cancelPreuploadReturnsError) {
                    replyError(extra, 500, "cancel failed")
                } else {
                    replyOk(extra)
                }
            }
            "sendMessage" -> {
                onSendMessage?.invoke(req)
                val rejectCode = rejectNextSendMessageCode
                if (rejectCode != null) {
                    rejectNextSendMessageCode = null
                    replyError(extra, rejectCode, "SEND_REJECTED")
                    return
                }
                val targetChatId = req.longOrNull("chat_id") ?: 0L
                val content = req.objOrNull("input_message_content")
                val stored = if (content?.type == "inputMessageForwarded") {
                    val srcChat = content.longOrNull("from_chat_id") ?: 0L
                    val srcMid = content.longOrNull("message_id") ?: 0L
                    val srcMsg = messages[srcChat to srcMid]
                        ?: run {
                            replyError(extra, 404, "Message not found")
                            return
                        }
                    val newCap = content.objOrNull("copy_options")?.objOrNull("new_caption")?.stringOrNull("text") ?: ""
                    val newMid = nextServerId.getAndIncrement() * SERVER_ID_UNIT
                    val newFid = nextFileId.getAndIncrement()
                    val copy = srcMsg.copy(
                        chatId = targetChatId,
                        messageId = newMid,
                        fileId = newFid,
                        caption = newCap,
                    )
                    messages[targetChatId to newMid] = copy
                    files[newFid] = copy.data.copyOf()
                    copy
                } else {
                    val fid = content?.objOrNull("document")?.objOrNull("document")?.longOrNull("id") ?: 0L
                    val data = prelimUploads[fid] ?: files[fid] ?: ByteArray(0)
                    val cap = content?.objOrNull("caption")?.stringOrNull("text") ?: ""
                    val newMid = nextServerId.getAndIncrement() * SERVER_ID_UNIT
                    val msg = StoredMessage(
                        chatId = targetChatId,
                        messageId = newMid,
                        fileId = fid,
                        fileName = "vol.bin",
                        caption = cap,
                        uniqueId = "uid_${targetChatId}_$newMid",
                        data = data.copyOf(),
                    )
                    messages[targetChatId to newMid] = msg
                    files[fid] = data.copyOf()
                    msg
                }

                if (dropSendMessageResponse) {
                    dropSendMessageResponse = false
                    return
                }
                if (sendReturnsPendingThenSucceeds || sendReturnsPendingThenFails) {
                    val pendingId = stored.messageId + 1L
                    val pendingMsg = messageJson(stored.copy(messageId = pendingId, sendingPending = true))
                    reply(extra, pendingMsg)
                    if (dropSendOutcomeUpdate) {
                        dropSendOutcomeUpdate = false
                        return
                    }
                    if (sendReturnsPendingThenFails) {
                        sendReturnsPendingThenFails = false
                        messages.remove(stored.chatId to stored.messageId)
                        push(
                            tdJsonObject(
                                "@type" to TdJsonString("updateMessageSendFailed"),
                                "old_message_id" to TdJsonLong(pendingId),
                                "message" to messageJson(stored),
                                "error" to tdJsonObject(
                                    "@type" to TdJsonString("error"),
                                    "code" to TdJsonLong(403L),
                                    "message" to TdJsonString("CHAT_WRITE_FORBIDDEN"),
                                ),
                            ),
                        )
                    } else {
                        sendReturnsPendingThenSucceeds = false
                        push(
                            tdJsonObject(
                                "@type" to TdJsonString("updateMessageSendSucceeded"),
                                "old_message_id" to TdJsonLong(pendingId),
                                "message" to messageJson(stored),
                            ),
                        )
                    }
                } else {
                    reply(extra, messageJson(stored))
                }
            }
            "downloadFile" -> {
                val fid = req.longOrNull("file_id") ?: 0L
                val data = files[fid]
                if (data == null) {
                    replyError(extra, 404, "File not found")
                    return
                }
                val outPath = downloadReturnsPathOutsideCache ?: run {
                    Files.createDirectories(cacheDir)
                    cacheDir.resolve("dl_$fid.bin").also { Files.write(it, data) }
                }
                downloadedPaths[fid] = outPath
                reply(
                    extra,
                    tdJsonObject(
                        "@type" to TdJsonString("file"),
                        "id" to TdJsonLong(fid),
                        "size" to TdJsonLong(data.size.toLong()),
                        "local" to tdJsonObject(
                            "@type" to TdJsonString("localFile"),
                            "path" to TdJsonString(outPath.toAbsolutePath().normalize().toString()),
                            "is_downloading_completed" to TdJsonBool(true),
                            "downloaded_size" to TdJsonLong(data.size.toLong()),
                            "can_be_deleted" to TdJsonBool(downloadCanBeDeleted),
                        ),
                    ),
                )
            }
            "cancelDownloadFile" -> replyOk(extra)
            "deleteFile" -> {
                val fid = req.longOrNull("file_id") ?: 0L
                downloadedPaths.remove(fid)?.let { runCatching { Files.deleteIfExists(it) } }
                replyOk(extra)
            }
            else -> replyError(extra, 400, "UNSUPPORTED_TEST_REQUEST:$kind")
        }
    }

    private fun pushAuthState(stateObj: TdJsonObject) {
        push(
            tdJsonObject(
                "@type" to TdJsonString("updateAuthorizationState"),
                "authorization_state" to stateObj,
            ),
        )
    }

    private fun replyOk(extra: String?) =
        reply(extra, tdJsonObject("@type" to TdJsonString("ok")))

    private fun replyError(extra: String?, code: Int, message: String) =
        reply(
            extra,
            tdJsonObject(
                "@type" to TdJsonString("error"),
                "code" to TdJsonLong(code.toLong()),
                "message" to TdJsonString(message),
            ),
        )

    private fun reply(extra: String?, body: TdJsonObject) {
        val withExtra = if (extra != null) body.withField("@extra", TdJsonString(extra)) else body
        push(withExtra)
    }

    private fun push(obj: TdJsonObject) {
        outbox.offer(TdJson.encode(obj))
    }

    private fun chatJson(chat: StoredChat): TdJsonObject = tdJsonObject(
        "@type" to TdJsonString("chat"),
        "id" to TdJsonLong(chat.chatId),
        "title" to TdJsonString(chat.title),
        "description" to TdJsonString(chat.description),
        "has_protected_content" to TdJsonBool(chat.hasProtectedContent),
        "message_auto_delete_time" to TdJsonLong(chat.autoDeleteTime),
        "type" to tdJsonObject(
            "@type" to TdJsonString(chat.chatType),
            "is_channel" to TdJsonBool(chat.isChannel),
            "supergroup_id" to TdJsonLong(TDLIB_CHANNEL_ID_BASE - chat.chatId),
        ),
    )

    private fun supergroupJson(gid: Long, chat: StoredChat): TdJsonObject = tdJsonObject(
        "@type" to TdJsonString("supergroup"),
        "id" to TdJsonLong(gid),
        "is_channel" to TdJsonBool(chat.isChannel),
        "has_linked_chat" to TdJsonBool(chat.hasLinkedChat),
        "usernames" to tdJsonObject(
            "@type" to TdJsonString("usernames"),
            "active_usernames" to TdJsonArray(chat.publicUsernames.map(::TdJsonString)),
        ),
        "status" to tdJsonObject(
            "@type" to TdJsonString(if (chat.isCreator) "chatMemberStatusCreator" else "chatMemberStatusMember"),
            "is_member" to TdJsonBool(chat.isMember),
        ),
    )

    private fun messageJson(msg: StoredMessage): TdJsonObject {
        val fields = LinkedHashMap<String, TdJsonValue>()
        fields["@type"] = TdJsonString("message")
        fields["id"] = TdJsonLong(msg.messageId)
        fields["chat_id"] = TdJsonLong(msg.chatId)
        fields["date"] = TdJsonLong(msg.date)
        if (msg.sendingPending) {
            fields["sending_state"] = tdJsonObject("@type" to TdJsonString("messageSendingStatePending"))
        }
        fields["content"] = tdJsonObject(
            "@type" to TdJsonString("messageDocument"),
            "document" to tdJsonObject(
                "@type" to TdJsonString("document"),
                "file_name" to TdJsonString(msg.fileName),
                "mime_type" to TdJsonString(msg.mimeType),
                "document" to fileJson(
                    fid = msg.fileId,
                    size = msg.data.size.toLong(),
                    uploaded = msg.data.size.toLong(),
                    uploadDone = !msg.sendingPending,
                    uploadActive = msg.sendingPending,
                    uniqueId = msg.uniqueId,
                ),
            ),
            "caption" to tdJsonObject(
                "@type" to TdJsonString("formattedText"),
                "text" to TdJsonString(msg.caption),
            ),
        )
        return TdJsonObject(fields)
    }

    private fun fileJson(
        fid: Long,
        size: Long,
        uploaded: Long,
        uploadDone: Boolean,
        uploadActive: Boolean,
        uniqueId: String = "uid_$fid",
    ): TdJsonObject = tdJsonObject(
        "@type" to TdJsonString("file"),
        "id" to TdJsonLong(fid),
        "size" to TdJsonLong(size),
        "remote" to tdJsonObject(
            "@type" to TdJsonString("remoteFile"),
            "unique_id" to TdJsonString(uniqueId),
            "uploaded_size" to TdJsonLong(uploaded),
            "is_uploading_completed" to TdJsonBool(uploadDone),
            "is_uploading_active" to TdJsonBool(uploadActive),
        ),
        "local" to tdJsonObject(
            "@type" to TdJsonString("localFile"),
            "is_downloading_completed" to TdJsonBool(false),
            "downloaded_size" to TdJsonLong(0L),
        ),
    )
}
