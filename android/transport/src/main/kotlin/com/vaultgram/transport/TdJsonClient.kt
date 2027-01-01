package com.vaultgram.transport

import java.io.Closeable
import java.util.ArrayDeque
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * Interface mínima sobre as 4 funções C da `libtdjson.so` 1.8.72.
 * A implementação JNI real será fornecida por `:platform` na etapa 32.4b.
 */
interface TdJsonClient {
    fun createClientId(): Int

    fun send(clientId: Int, requestJson: String)

    fun receive(timeoutSeconds: Double): String?

    fun execute(requestJson: String): String?
}

/**
 * Erro retornado pela TDLib. `message` omite payload/segredos da requisição original.
 */
class TdRequestException(
    val requestType: String,
    val code: Int,
    val tdMessage: String,
) : RuntimeException("$requestType failed with code $code")

class TdTimeoutException(val operation: String) : RuntimeException("Timeout waiting for $operation")

private val KEEP_UPDATES = setOf(
    "updateAuthorizationState",
    "updateConnectionState",
    "updateFile",
    "updateMessageSendSucceeded",
    "updateMessageSendFailed",
)

/**
 * Sessão multiplexada de leitor único (`@extra`) sobre `TdJsonClient`.
 * Toda requisição passa obrigatoriamente por `policy.check(req)` antes de `client.send`.
 */
class TdClientSession(
    val client: TdJsonClient,
    val policy: VaultChannelPolicy,
    val defaultTimeoutMs: Long = 20_000L,
) : Closeable {
    private val lock = ReentrantLock()
    private val cond = lock.newCondition()
    private val clientId: Int
    private var nextExtra: Long = 0L
    private var pumping: Boolean = false
    private val waiters = HashSet<String>()
    private val pending = HashMap<String, TdJsonObject>()
    private val updates = ArrayDeque<TdJsonObject>()
    private val fileQueues = HashMap<Long, ArrayDeque<TdJsonObject>>()
    private val fileObservers = HashMap<Long, (TdJsonObject) -> Unit>()
    private val latestFiles = HashMap<Long, TdJsonObject>()

    @Volatile
    var authState: String = "nenhum"
        private set

    @Volatile
    var connectionState: String = "desconhecido"
        private set

    @Volatile
    var retainFileEvents: Boolean = false

    @Volatile
    private var closed: Boolean = false

    init {
        // Nível 0 = apenas erros fatais (evita vazar IDs de usuários ou detalhes em stderr/logcat).
        client.execute(
            TdJson.encode(
                tdJsonObject(
                    "@type" to TdJsonString("setLogVerbosityLevel"),
                    "new_verbosity_level" to TdJsonLong(0L),
                ),
            ),
        )
        clientId = client.createClientId()
        // A TDLib fica muda (nem emite authorizationStateWaitTdlibParameters) até a 1ª requisição.
        send(
            tdJsonObject(
                "@type" to TdJsonString("getOption"),
                "name" to TdJsonString("version"),
            ),
        )
    }

    fun send(request: TdJsonObject): String = lock.withLock {
        policy.check(request)
        nextExtra++
        val extra = nextExtra.toString()
        val withExtra = request.withField("@extra", TdJsonString(extra))
        client.send(clientId, TdJson.encode(withExtra))
        extra
    }

    fun call(
        request: TdJsonObject,
        timeoutMs: Long = defaultTimeoutMs,
        checkCancelled: (() -> Unit)? = null,
    ): TdJsonObject {
        checkCancelled?.invoke()
        val deadlineNs = System.nanoTime() + timeoutMs * 1_000_000L
        val reqType = request.type ?: "unknown"
        lock.withLock {
            val extra = send(request)
            waiters.add(extra)
            try {
                while (true) {
                    if (checkCancelled != null) {
                        lock.unlock()
                        try {
                            checkCancelled()
                        } finally {
                            lock.lock()
                        }
                    }
                    val response = pending.remove(extra)
                    if (response != null) {
                        if (response.type == "error") {
                            throw TdRequestException(
                                requestType = reqType,
                                code = response.intOrNull("code") ?: 500,
                                tdMessage = response.stringOrNull("message") ?: "",
                            )
                        }
                        policy.harvest(response)
                        return response
                    }
                    val remainingMs = (deadlineNs - System.nanoTime()) / 1_000_000L
                    if (remainingMs <= 0L) {
                        throw TdTimeoutException(reqType)
                    }
                    val stepMs = minOf(if (checkCancelled != null) 100L else 200L, remainingMs)
                    pumpOnceLocked(stepMs)
                }
            } finally {
                waiters.remove(extra)
                pending.remove(extra)
            }
        }
    }

    fun watchFile(fileId: Long, observer: ((TdJsonObject) -> Unit)? = null): () -> Unit {
        lock.withLock {
            val queue = fileQueues.getOrPut(fileId) { ArrayDeque() }
            if (observer != null) {
                fileObservers[fileId] = observer
            }
            latestFiles.remove(fileId)?.let { queue.addLast(it) }
        }
        return {
            lock.withLock {
                fileQueues.remove(fileId)
                fileObservers.remove(fileId)
                latestFiles.remove(fileId)
            }
        }
    }

    fun <T> waitFile(
        fileId: Long,
        predicate: (TdJsonObject) -> T?,
        timeoutMs: Long = defaultTimeoutMs,
        checkCancelled: (() -> Unit)? = null,
    ): T {
        val deadlineNs = System.nanoTime() + timeoutMs * 1_000_000L
        lock.withLock {
            val queue = fileQueues.getOrPut(fileId) { ArrayDeque() }
            latestFiles.remove(fileId)?.let { queue.addLast(it) }
            while (true) {
                if (checkCancelled != null) {
                    lock.unlock()
                    try {
                        checkCancelled()
                    } finally {
                        lock.lock()
                    }
                }
                while (queue.isNotEmpty()) {
                    val info = queue.removeFirst()
                    val matched = predicate(info)
                    if (matched != null) {
                        return matched
                    }
                }
                val remainingMs = (deadlineNs - System.nanoTime()) / 1_000_000L
                if (remainingMs <= 0L) {
                    throw TdTimeoutException("waitFile")
                }
                val stepMs = minOf(if (checkCancelled != null) 100L else 200L, remainingMs)
                pumpOnceLocked(stepMs)
            }
        }
    }

    fun <T> pumpUntil(
        predicate: (TdJsonObject) -> T?,
        timeoutMs: Long = defaultTimeoutMs,
        checkCancelled: (() -> Unit)? = null,
    ): T {
        val deadlineNs = System.nanoTime() + timeoutMs * 1_000_000L
        val seen = java.util.Collections.newSetFromMap(java.util.IdentityHashMap<TdJsonObject, Boolean>())
        lock.withLock {
            while (true) {
                if (checkCancelled != null) {
                    lock.unlock()
                    try {
                        checkCancelled()
                    } finally {
                        lock.lock()
                    }
                }
                val iter = updates.iterator()
                while (iter.hasNext()) {
                    val msg = iter.next()
                    if (!seen.add(msg)) continue
                    val matched = predicate(msg)
                    if (matched != null) {
                        iter.remove()
                        return matched
                    }
                }
                val remainingMs = (deadlineNs - System.nanoTime()) / 1_000_000L
                if (remainingMs <= 0L) {
                    throw TdTimeoutException("pumpUntil")
                }
                val stepMs = minOf(if (checkCancelled != null) 100L else 200L, remainingMs)
                pumpOnceLocked(stepMs)
            }
        }
    }

    private fun pumpOnceLocked(stepMs: Long) {
        if (pumping) {
            cond.awaitNanos(stepMs * 1_000_000L)
            return
        }
        pumping = true
        val raw = try {
            lock.unlock()
            try {
                client.receive(stepMs.toDouble() / 1_000.0)
            } finally {
                lock.lock()
            }
        } finally {
            pumping = false
        }
        if (!raw.isNullOrBlank()) {
            val msg = TdJson.parseObject(raw)
            val extra = msg.stringOrNull("@extra")
            if (extra != null && extra in waiters) {
                pending[extra] = msg
            } else {
                onUpdateLocked(msg)
            }
        }
        cond.signalAll()
    }

    private fun onUpdateLocked(msg: TdJsonObject) {
        if (!shouldKeepUpdate(msg)) return
        when (msg.type) {
            "updateAuthorizationState" -> {
                authState = msg.objOrNull("authorization_state")?.type ?: authState
            }
            "updateConnectionState" -> {
                connectionState = msg.objOrNull("state")?.type ?: connectionState
            }
            "updateFile" -> {
                val file = msg.objOrNull("file") ?: return
                val fid = file.longOrNull("id") ?: return
                val queue = fileQueues[fid]
                if (queue != null) {
                    queue.addLast(file)
                } else {
                    latestFiles[fid] = file
                }
                fileObservers[fid]?.invoke(file)
                if (!retainFileEvents) {
                    return
                }
            }
        }
        updates.addLast(msg)
    }

    private fun shouldKeepUpdate(msg: TdJsonObject): Boolean {
        val kind = msg.type ?: return false
        if (kind == "updateMessageSendSucceeded" || kind == "updateMessageSendFailed") {
            val chatId = msg.objOrNull("message")?.longOrNull("chat_id")
            return chatId != null && chatId in policy.allowedChats
        }
        return !kind.startsWith("update") || kind in KEEP_UPDATES
    }

    override fun close() {
        if (closed) return
        closed = true
        if (authState == "authorizationStateClosed") {
            return
        }
        runCatching {
            send(tdJsonObject("@type" to TdJsonString("close")))
            pumpUntil(
                predicate = { msg ->
                    if (msg.type == "updateAuthorizationState" &&
                        msg.objOrNull("authorization_state")?.type == "authorizationStateClosed"
                    ) {
                        true
                    } else {
                        null
                    }
                },
                timeoutMs = minOf(defaultTimeoutMs, 30_000L),
            )
        }
    }
}
