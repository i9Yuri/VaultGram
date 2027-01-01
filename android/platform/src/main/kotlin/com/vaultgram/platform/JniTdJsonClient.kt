package com.vaultgram.platform

import com.vaultgram.core.VaultError
import com.vaultgram.transport.TdJsonClient
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * Cliente singleton por processo que expõe as 4 funções C da `libtdjson.so` 1.8.72 (`arm64-v8a`,
 * commit `13dc0eb1222c037858df722cb0141ec436bb23b2`) via bridge JNI `vaultgram_tdjni`.
 * Carrega a biblioteca nativa sob demanda e falha com [VaultError] (`tdlib_unavailable`)
 * caso não esteja disponível no runtime atual (ex.: testes JVM ou build sem artefato nativo).
 *
 * Usa `ByteArray` UTF-8 nas fronteiras JNI para evitar falhas de CheckJNI com Modified UTF-8
 * em caracteres Unicode astrais (emojis, CJK Ext B).
 */
class JniTdJsonClient internal constructor(
    private val libraryLoader: (String) -> Unit,
) : TdJsonClient {
    private val loadLock = ReentrantLock()

    @Volatile
    private var loaded: Boolean = false

    @Volatile
    private var loadError: String? = null

    fun isLoaded(): Boolean = loaded

    fun lastLoadError(): String? = loadError

    private fun ensureLoaded() {
        if (loaded) return
        loadLock.withLock {
            if (loaded) return
            val previousError = loadError
            if (previousError != null) {
                throw VaultError("tdlib_unavailable", previousError)
            }
            try {
                libraryLoader(NATIVE_LIB_NAME)
                loaded = true
            } catch (exc: UnsatisfiedLinkError) {
                val msg = "Biblioteca nativa $NATIVE_LIB_NAME indisponível (TDLib $EXPECTED_TDLIB_VERSION / $SUPPORTED_ABI)."
                loadError = msg
                throw VaultError("tdlib_unavailable", msg)
            } catch (exc: SecurityException) {
                val msg = "Carregamento da biblioteca nativa $NATIVE_LIB_NAME negado pelo runtime."
                loadError = msg
                throw VaultError("tdlib_unavailable", msg)
            }
        }
    }

    override fun createClientId(): Int {
        ensureLoaded()
        return nativeCreateClientId()
    }

    override fun send(clientId: Int, requestJson: String) {
        ensureLoaded()
        require(clientId > 0) { "clientId inválido." }
        nativeSend(clientId, requestJson.toByteArray(Charsets.UTF_8))
    }

    override fun receive(timeoutSeconds: Double): String? {
        ensureLoaded()
        require(timeoutSeconds.isFinite() && timeoutSeconds >= 0.0) { "timeoutSeconds inválido." }
        val bytes = nativeReceive(timeoutSeconds) ?: return null
        return bytes.toString(Charsets.UTF_8)
    }

    override fun execute(requestJson: String): String? {
        ensureLoaded()
        val bytes = nativeExecute(requestJson.toByteArray(Charsets.UTF_8)) ?: return null
        return bytes.toString(Charsets.UTF_8)
    }

    private external fun nativeCreateClientId(): Int

    private external fun nativeSend(clientId: Int, requestUtf8: ByteArray)

    private external fun nativeReceive(timeoutSeconds: Double): ByteArray?

    private external fun nativeExecute(requestUtf8: ByteArray): ByteArray?

    companion object {
        const val NATIVE_LIB_NAME: String = "vaultgram_tdjni"
        const val EXPECTED_TDLIB_VERSION: String = "1.8.72"
        const val EXPECTED_TDLIB_COMMIT: String = "13dc0eb1222c037858df722cb0141ec436bb23b2"
        const val SUPPORTED_ABI: String = "arm64-v8a"

        val instance: JniTdJsonClient by lazy {
            JniTdJsonClient { libName -> System.loadLibrary(libName) }
        }
    }
}
