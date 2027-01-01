package com.vaultgram.transport

import com.vaultgram.core.StorageIdentity
import com.vaultgram.core.TDLIB_CHANNEL_ID_BASE
import com.vaultgram.core.VaultError
import com.vaultgram.core.isId
import com.vaultgram.core.parseCaption
import java.io.Closeable
import java.util.Base64

private val CATALOG_TYPES = setOf("ops", "snapshot", "storage", "ev", "ckpt")

private val CODE_DELIVERY_HINTS = mapOf(
    "authenticationCodeTypeTelegramMessage" to "Abra a conversa de serviço do Telegram em um dispositivo conectado.",
    "authenticationCodeTypeSms" to "Confira as mensagens SMS do telefone informado.",
    "authenticationCodeTypeSmsWord" to "Digite a palavra enviada por SMS.",
    "authenticationCodeTypeSmsPhrase" to "Digite a frase enviada por SMS.",
    "authenticationCodeTypeCall" to "Aguarde a ligação do Telegram e use o código informado.",
    "authenticationCodeTypeFlashCall" to "Use o número que apareceu na chamada perdida do Telegram.",
    "authenticationCodeTypeMissedCall" to "Use os últimos dígitos do número da chamada perdida do Telegram.",
    "authenticationCodeTypeFragment" to "O Telegram enviou o código pelo Fragment. Consulte o código lá para continuar.",
)

private val BLOCKED_AUTH_MESSAGES = mapOf(
    "authorizationStateWaitPremiumPurchase" to "O Telegram exige uma compra para este login.",
    "authorizationStateWaitRegistration" to "Este número ainda precisa ser cadastrado no app oficial do Telegram.",
    "authorizationStateWaitOtherDeviceConfirmation" to "O Telegram pediu confirmação por QR. Entre pelo telefone da conta.",
    "authorizationStateLoggingOut" to "O Telegram está encerrando a sessão.",
    "authorizationStateClosing" to "A sessão está sendo fechada.",
    "authorizationStateClosed" to "A sessão foi fechada.",
)

private val RETRY_ERROR_MESSAGES = mapOf(
    "PHONE_NUMBER_INVALID" to "O Telegram recusou o número. Confira país, DDD e telefone.",
    "PHONE_CODE_INVALID" to "O código é inválido. Confira e tente novamente.",
    "PHONE_CODE_EMPTY" to "Digite o código recebido.",
    "PASSWORD_HASH_INVALID" to "A senha 2FA está incorreta. Tente novamente.",
    "EMAIL_INVALID" to "O Telegram recusou o endereço de e-mail. Confira e tente novamente.",
    "EMAIL_NOT_ALLOWED" to "O Telegram recusou este endereço. Tente outro e-mail.",
    "EMAIL_CODE_INVALID" to "O código do e-mail é inválido. Confira e tente novamente.",
    "CODE_INVALID" to "O código do e-mail é inválido. Confira e tente novamente.",
)

sealed interface AuthUiState {
    data object Idle : AuthUiState
    data object WaitingCredentials : AuthUiState
    data class WaitingPhone(val retryMessage: String? = null) : AuthUiState
    data class WaitingCode(val deliveryHint: String, val retryMessage: String? = null) : AuthUiState
    data class WaitingEmailAddress(val retryMessage: String? = null) : AuthUiState
    data class WaitingEmailCode(val retryMessage: String? = null) : AuthUiState
    data class WaitingPassword(val passwordHint: String, val retryMessage: String? = null) : AuthUiState
    data class Ready(val accountId: Long) : AuthUiState
    data class Blocked(val code: String, val message: String) : AuthUiState
    data object Closed : AuthUiState
}

data class DiscoveredChannel(
    val chatId: Long,
    val title: String,
    val description: String,
    val namespaces: Set<String>,
    val hasHistory: Boolean,
    val hasStorageMarker: Boolean,
)

/**
 * Máquina de estados assíncrona de onboarding, autenticação e provisionamento sem terminal.
 * Cobre credenciais, `setTdlibParameters` (chave aleatória de 32 bytes via `SecretStore`),
 * telefone, código, e-mail, senha 2FA, reuso de sessão, criação de canal privado dedicado
 * e descoberta/vinculação explícita por ID. Nunca expõe segredos em estados ou mensagens de erro.
 */
class AuthProvisioningService(
    val client: TdJsonClient,
    val secretStore: SecretStore,
    val profile: StorageProfileConfig,
    private val timeoutMs: Long = 20_000L,
    private val allowCreateChannel: Boolean = true,
) : Closeable {
    private val policy = VaultChannelPolicy.forProvisioning(allowCreateChannel = allowCreateChannel)
    private var session: TdClientSession? = null
    private var currentState: AuthUiState = AuthUiState.Idle
    private var lastAuthPayload: TdJsonObject? = null
    private var activeCredentials: VaultCredentials? = null

    val state: AuthUiState
        get() = currentState

    fun start(): AuthUiState {
        val creds = secretStore.loadCredentials(profile.profileKey)
        if (creds == null) {
            currentState = AuthUiState.WaitingCredentials
            return currentState
        }
        activeCredentials = creds
        return openSessionAndAdvance()
    }

    fun submitCredentials(apiId: Int, apiHash: String): AuthUiState {
        val creds = VaultCredentials(apiId = apiId, apiHash = apiHash.trim())
        secretStore.saveCredentials(profile.profileKey, creds)
        activeCredentials = creds
        return openSessionAndAdvance()
    }

    fun submitPhone(phone: String): AuthUiState = submitAuthStep(
        expectedType = "authorizationStateWaitPhoneNumber",
        request = tdJsonObject(
            "@type" to TdJsonString("setAuthenticationPhoneNumber"),
            "phone_number" to TdJsonString(phone.trim()),
        ),
        retryBuilder = { msg -> AuthUiState.WaitingPhone(retryMessage = msg) },
    )

    fun submitCode(code: String): AuthUiState = submitAuthStep(
        expectedType = "authorizationStateWaitCode",
        request = tdJsonObject(
            "@type" to TdJsonString("checkAuthenticationCode"),
            "code" to TdJsonString(code.trim()),
        ),
        retryBuilder = { msg ->
            AuthUiState.WaitingCode(
                deliveryHint = deliveryHintFor(lastAuthPayload),
                retryMessage = msg,
            )
        },
    )

    fun submitEmailAddress(email: String): AuthUiState = submitAuthStep(
        expectedType = "authorizationStateWaitEmailAddress",
        request = tdJsonObject(
            "@type" to TdJsonString("setAuthenticationEmailAddress"),
            "email_address" to TdJsonString(email.trim()),
        ),
        retryBuilder = { msg -> AuthUiState.WaitingEmailAddress(retryMessage = msg) },
    )

    fun submitEmailCode(code: String): AuthUiState = submitAuthStep(
        expectedType = "authorizationStateWaitEmailCode",
        request = tdJsonObject(
            "@type" to TdJsonString("checkAuthenticationEmailCode"),
            "code" to tdJsonObject(
                "@type" to TdJsonString("emailAddressAuthenticationCode"),
                "code" to TdJsonString(code.trim()),
            ),
        ),
        retryBuilder = { msg -> AuthUiState.WaitingEmailCode(retryMessage = msg) },
    )

    fun submitPassword(password: String): AuthUiState = submitAuthStep(
        expectedType = "authorizationStateWaitPassword",
        request = tdJsonObject(
            "@type" to TdJsonString("checkAuthenticationPassword"),
            "password" to TdJsonString(password),
        ),
        retryBuilder = { msg ->
            AuthUiState.WaitingPassword(
                passwordHint = lastAuthPayload?.stringOrNull("password_hint") ?: "",
                retryMessage = msg,
            )
        },
    )

    fun createDedicatedPrivateChannel(
        title: String,
        requestId: String,
        confirm: Boolean = false,
    ): StorageIdentity {
        if (!confirm) {
            throw VaultError("confirmation_required", "Confirme a criação do canal privado.")
        }
        val activeSession = requireReadySession()
        val trimmedTitle = title.trim()
        if (trimmedTitle.isEmpty() || trimmedTitle.length > 128) {
            throw VaultError("config", "Informe um título válido para o canal.")
        }
        if (!isId(requestId)) {
            throw VaultError("config", "Identificador de requisição inválido.")
        }
        val marker = "VaultGram storage setup v1 $requestId"
        val created = try {
            activeSession.call(
                tdJsonObject(
                    "@type" to TdJsonString("createNewSupergroupChat"),
                    "title" to TdJsonString(trimmedTitle),
                    "is_forum" to TdJsonBool(false),
                    "is_channel" to TdJsonBool(true),
                    "description" to TdJsonString(marker),
                    "for_import" to TdJsonBool(false),
                    "message_auto_delete_time" to TdJsonLong(0L),
                ),
                timeoutMs = timeoutMs,
            )
        } catch (exc: TdRequestException) {
            throw translateTdError(exc.code, exc.tdMessage)
        } catch (_: TdTimeoutException) {
            throw VaultError("create_unconfirmed", "A criação do canal ficou sem confirmação.")
        }
        val chatId = created.longOrNull("id")
            ?: throw VaultError("create_unconfirmed", "A criação do canal não retornou chat_id.")
        validatePrivateChannel(activeSession, chatId)
        return StorageIdentity(
            environment = profile.environment,
            chatId = chatId,
            namespace = profile.namespace,
        )
    }

    fun discoverChannelById(chatId: Long): DiscoveredChannel {
        val activeSession = requireReadySession()
        return policy.permitInspectChat(chatId) {
            val chat = validatePrivateChannelInScope(activeSession, chatId)
            val title = chat.stringOrNull("title") ?: chatId.toString()
            val description = chat.stringOrNull("description") ?: ""
            val namespaces = LinkedHashSet<String>()
            var hasHistory = false
            var hasStorageMarker = false
            var cursor = 0L

            while (true) {
                val page = try {
                    activeSession.call(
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
                } catch (exc: TdRequestException) {
                    throw translateTdError(exc.code, exc.tdMessage)
                }
                val messages = page.arrayOrNull("messages")
                    ?.elements
                    ?.mapNotNull { it as? TdJsonObject }
                    ?.filter { msg ->
                        msg.longOrNull("chat_id") == chatId &&
                            (cursor == 0L || (msg.longOrNull("id") ?: Long.MAX_VALUE) < cursor)
                    }
                    .orEmpty()
                if (messages.isEmpty()) break
                for (msg in messages) {
                    val caption = msg.objOrNull("content")?.objOrNull("caption")?.stringOrNull("text") ?: continue
                    val cap = parseCaption(caption) ?: continue
                    val kind = cap.getStringOrNull("t") ?: continue
                    if (kind !in CATALOG_TYPES) continue
                    cap.getStringOrNull("ns")?.let { namespaces.add(it) }
                    if (kind == "storage") {
                        hasStorageMarker = true
                    } else {
                        hasHistory = true
                    }
                }
                cursor = messages.minOf { it.longOrNull("id") ?: Long.MAX_VALUE }
            }

            DiscoveredChannel(
                chatId = chatId,
                title = title,
                description = description,
                namespaces = namespaces,
                hasHistory = hasHistory,
                hasStorageMarker = hasStorageMarker,
            )
        }
    }

    fun verifyAndBindChannel(chatId: Long): StorageIdentity {
        val activeSession = requireReadySession()
        policy.permitInspectChat(chatId) {
            validatePrivateChannelInScope(activeSession, chatId)
        }
        return StorageIdentity(
            environment = profile.environment,
            chatId = chatId,
            namespace = profile.namespace,
        )
    }

    private fun validatePrivateChannel(activeSession: TdClientSession, chatId: Long): TdJsonObject =
        policy.permitInspectChat(chatId) {
            validatePrivateChannelInScope(activeSession, chatId)
        }

    private fun validatePrivateChannelInScope(activeSession: TdClientSession, chatId: Long): TdJsonObject {
        val chat = try {
            activeSession.call(
                tdJsonObject(
                    "@type" to TdJsonString("getChat"),
                    "chat_id" to TdJsonLong(chatId),
                ),
                timeoutMs = timeoutMs,
            )
        } catch (exc: TdRequestException) {
            throw translateTdError(exc.code, exc.tdMessage)
        }
        val typeObj = chat.objOrNull("type")
        val groupId = TDLIB_CHANNEL_ID_BASE - chatId
        if (chat.longOrNull("id") != chatId ||
            typeObj?.type != "chatTypeSupergroup" ||
            typeObj.boolOrNull("is_channel") != true ||
            typeObj.longOrNull("supergroup_id") != groupId
        ) {
            throw VaultError("forbidden", "O canal configurado não corresponde à identidade autorizada.")
        }
        val group = try {
            activeSession.call(
                tdJsonObject(
                    "@type" to TdJsonString("getSupergroup"),
                    "supergroup_id" to TdJsonLong(groupId),
                ),
                timeoutMs = timeoutMs,
            )
        } catch (exc: TdRequestException) {
            throw translateTdError(exc.code, exc.tdMessage)
        }
        val activeUsernames = group.objOrNull("usernames")?.arrayOrNull("active_usernames")?.elements
        val statusObj = group.objOrNull("status")
        if (group.type != "supergroup" ||
            group.longOrNull("id") != groupId ||
            group.boolOrNull("is_channel") != true ||
            !activeUsernames.isNullOrEmpty() ||
            group.boolOrNull("has_linked_chat") == true
        ) {
            throw VaultError("forbidden", "O armazenamento exige um canal privado sem grupo vinculado.")
        }
        if (statusObj?.type != "chatMemberStatusCreator" || statusObj.boolOrNull("is_member") != true) {
            throw VaultError("forbidden", "A conta precisa ser proprietária e membro do canal.")
        }
        val autoDelete = chat.longOrNull("message_auto_delete_time")
        if (autoDelete == null || autoDelete != 0L) {
            throw VaultError("forbidden", "A expiração automática de mensagens precisa estar desativada.")
        }
        return chat
    }

    private fun openSessionAndAdvance(): AuthUiState {
        if (session == null) {
            session = TdClientSession(client = client, policy = policy, defaultTimeoutMs = timeoutMs)
        }
        return pumpAuthState()
    }

    private fun submitAuthStep(
        expectedType: String,
        request: TdJsonObject,
        retryBuilder: (String) -> AuthUiState,
    ): AuthUiState {
        val activeSession = session ?: throw VaultError("auth_required", "Sessão de autenticação não iniciada.")
        if (lastAuthPayload?.type != expectedType) {
            throw VaultError("invalid_state", "Etapa de autenticação divergente do estado atual.")
        }
        try {
            activeSession.call(request, timeoutMs = timeoutMs)
        } catch (exc: TdRequestException) {
            val retryMsg = RETRY_ERROR_MESSAGES[exc.tdMessage]
            if (retryMsg != null) {
                currentState = retryBuilder(retryMsg)
                return currentState
            }
            currentState = AuthUiState.Blocked(
                code = "auth_error",
                message = "Falha na autenticação (código ${exc.code}).",
            )
            return currentState
        } catch (_: TdTimeoutException) {
            currentState = AuthUiState.Blocked(
                code = "timeout",
                message = "Tempo esgotado aguardando resposta do Telegram.",
            )
            return currentState
        }
        return pumpAuthState()
    }

    private fun pumpAuthState(): AuthUiState {
        val activeSession = session ?: throw VaultError("auth_required", "Sessão não iniciada.")
        while (true) {
            val authObj = try {
                activeSession.pumpUntil(
                    predicate = { msg ->
                        if (msg.type == "updateAuthorizationState") {
                            msg.objOrNull("authorization_state")
                        } else {
                            null
                        }
                    },
                    timeoutMs = timeoutMs,
                )
            } catch (_: TdTimeoutException) {
                currentState = AuthUiState.Blocked(
                    code = "timeout",
                    message = "Tempo esgotado aguardando estado de autenticação.",
                )
                return currentState
            }

            lastAuthPayload = authObj
            when (val authType = authObj.type ?: "unknown") {
                "authorizationStateWaitTdlibParameters" -> sendTdlibParameters(activeSession)
                "authorizationStateWaitPhoneNumber" -> {
                    currentState = AuthUiState.WaitingPhone()
                    return currentState
                }
                "authorizationStateWaitCode" -> {
                    val deliveryType = authObj.objOrNull("code_info")?.objOrNull("type")?.type
                    if (deliveryType == "authenticationCodeTypeFirebaseAndroid" ||
                        deliveryType == "authenticationCodeTypeFirebaseIos"
                    ) {
                        currentState = AuthUiState.Blocked(
                            code = "auth_step",
                            message = "O Telegram pediu confirmação pelo aplicativo oficial móvel.",
                        )
                        return currentState
                    }
                    currentState = AuthUiState.WaitingCode(deliveryHint = deliveryHintFor(authObj))
                    return currentState
                }
                "authorizationStateWaitEmailAddress" -> {
                    currentState = AuthUiState.WaitingEmailAddress()
                    return currentState
                }
                "authorizationStateWaitEmailCode" -> {
                    currentState = AuthUiState.WaitingEmailCode()
                    return currentState
                }
                "authorizationStateWaitPassword" -> {
                    currentState = AuthUiState.WaitingPassword(
                        passwordHint = authObj.stringOrNull("password_hint") ?: "",
                    )
                    return currentState
                }
                "authorizationStateReady" -> {
                    val me = try {
                        activeSession.call(tdJsonObject("@type" to TdJsonString("getMe")), timeoutMs = timeoutMs)
                    } catch (exc: TdRequestException) {
                        currentState = AuthUiState.Blocked(
                            code = "auth_error",
                            message = "Falha ao confirmar conta autenticada (código ${exc.code}).",
                        )
                        return currentState
                    }
                    val accountId = me.longOrNull("id") ?: 0L
                    if (accountId <= 0L) {
                        currentState = AuthUiState.Blocked(
                            code = "auth_required",
                            message = "Não foi possível confirmar a conta autenticada.",
                        )
                        return currentState
                    }
                    currentState = AuthUiState.Ready(accountId = accountId)
                    return currentState
                }
                "authorizationStateClosed" -> {
                    currentState = AuthUiState.Closed
                    return currentState
                }
                else -> {
                    val message = BLOCKED_AUTH_MESSAGES[authType]
                        ?: "O Telegram pediu uma etapa de acesso indisponível nesta versão."
                    currentState = AuthUiState.Blocked(code = "auth_step", message = message)
                    return currentState
                }
            }
        }
    }

    private fun sendTdlibParameters(activeSession: TdClientSession) {
        val creds = activeCredentials ?: secretStore.loadCredentials(profile.profileKey)
            ?: throw VaultError("auth_required", "Credenciais do perfil indisponíveis.")
        val keyBase64 = secretStore.loadOrCreateDbEncryptionKeyBase64(profile.profileKey)
        val decodedKey = runCatching { Base64.getDecoder().decode(keyBase64) }.getOrNull()
        if (decodedKey == null || decodedKey.size != 32) {
            throw VaultError("config", "Chave do banco TDLib deve conter exatamente 32 bytes.")
        }
        activeSession.call(
            tdJsonObject(
                "@type" to TdJsonString("setTdlibParameters"),
                "use_test_dc" to TdJsonBool(false),
                "database_directory" to TdJsonString(profile.databaseDir.toAbsolutePath().normalize().toString()),
                "files_directory" to TdJsonString(profile.filesDir.toAbsolutePath().normalize().toString()),
                "database_encryption_key" to TdJsonString(keyBase64),
                "use_file_database" to TdJsonBool(true),
                "use_chat_info_database" to TdJsonBool(true),
                "use_message_database" to TdJsonBool(true),
                "use_secret_chats" to TdJsonBool(false),
                "api_id" to TdJsonLong(creds.apiId.toLong()),
                "api_hash" to TdJsonString(creds.apiHash),
                "system_language_code" to TdJsonString("pt-BR"),
                "device_model" to TdJsonString("VaultGram Android"),
                "application_version" to TdJsonString("0.1.0"),
            ),
            timeoutMs = timeoutMs,
        )
    }

    private fun requireReadySession(): TdClientSession {
        val activeSession = session
        if (activeSession == null || currentState !is AuthUiState.Ready) {
            throw VaultError("auth_required", "Autentique a conta antes de provisionar o canal.")
        }
        return activeSession
    }

    private fun deliveryHintFor(authObj: TdJsonObject?): String {
        val delivery = authObj?.objOrNull("code_info")?.objOrNull("type")?.type ?: ""
        return CODE_DELIVERY_HINTS[delivery] ?: "Confira onde o Telegram entregou seu código."
    }

    override fun close() {
        session?.close()
        session = null
        currentState = AuthUiState.Closed
    }
}
