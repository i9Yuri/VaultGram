package com.vaultgram.transport

import com.vaultgram.core.VaultError
import com.vaultgram.core.isNamespace
import java.io.InputStream
import java.io.OutputStream
import java.nio.file.Path

/**
 * Credenciais da API do Telegram. `toString()` nunca expõe `apiHash`.
 */
data class VaultCredentials(
    val apiId: Int,
    val apiHash: String,
) {
    init {
        if (apiId <= 0 || apiHash.isBlank()) {
            throw VaultError("config", "Credenciais da API inválidas.")
        }
    }

    override fun toString(): String = "VaultCredentials(apiId=$apiId, apiHash=<redacted>)"
}

/**
 * Contrato de cofre de segredos que `:platform` implementará com AndroidKeyStore (AES/GCM/NoPadding).
 */
interface SecretStore {
    fun loadCredentials(profileKey: String): VaultCredentials?

    fun saveCredentials(profileKey: String, credentials: VaultCredentials)

    fun deleteCredentials(profileKey: String)

    /** Retorna chave aleatória de 32 bytes em Base64 (persistida por perfil). */
    fun loadOrCreateDbEncryptionKeyBase64(profileKey: String): String

    fun deleteDbEncryptionKey(profileKey: String)
}

data class SafDocumentMeta(
    val uri: String,
    val displayName: String,
    val size: Long,
    val mimeType: String?,
    val lastModifiedNs: Long?,
)

/**
 * Contrato de streaming SAF / Scoped Storage para arquivos >2 GB sem carregar em RAM.
 */
interface SafStreamProvider {
    fun hasPersistedReadPermission(uri: String): Boolean

    fun hasPersistedWritePermission(uri: String): Boolean

    fun stat(uri: String): SafDocumentMeta

    fun openInputStream(uri: String): InputStream

    fun openOutputStream(uri: String): OutputStream
}

data class TransferNotificationState(
    val activeCount: Int,
    val queuedCount: Int,
    val currentTitle: String?,
    val stageDetail: String,
    val bytesDone: Long,
    val totalBytes: Long,
    val determinate: Boolean,
    val paused: Boolean,
)

/**
 * Contrato de agendamento em segundo plano (WorkManager + ForegroundService dataSync).
 */
interface BackgroundTransferScheduler {
    fun enqueueWork(profileKey: String, expedited: Boolean = false)

    fun cancelWork(profileKey: String)

    fun updateNotification(profileKey: String, state: TransferNotificationState)

    fun clearNotification(profileKey: String)
}

/**
 * Configuração isolada por perfil (`test` ou `production`).
 */
data class StorageProfileConfig(
    val profileKey: String,
    val environment: String,
    val namespace: String,
    val databaseDir: Path,
    val filesDir: Path,
) {
    init {
        if (profileKey.isBlank()) {
            throw VaultError("config", "Chave de perfil inválida.")
        }
        if (environment !in setOf("test", "production")) {
            throw VaultError("config", "Ambiente de perfil inválido.")
        }
        if (!isNamespace(namespace)) {
            throw VaultError("config", "Namespace de perfil inválido.")
        }
    }

    companion object {
        fun validateIsolation(
            first: StorageProfileConfig,
            second: StorageProfileConfig,
            firstChatId: Long? = null,
            secondChatId: Long? = null,
        ) {
            if (first.profileKey == second.profileKey) {
                throw VaultError("config", "Perfis devem usar chaves distintas.")
            }
            val firstDb = first.databaseDir.toAbsolutePath().normalize()
            val secondDb = second.databaseDir.toAbsolutePath().normalize()
            val firstFiles = first.filesDir.toAbsolutePath().normalize()
            val secondFiles = second.filesDir.toAbsolutePath().normalize()

            if (overlaps(firstDb, secondDb) ||
                overlaps(firstFiles, secondFiles) ||
                overlaps(firstDb, secondFiles) ||
                overlaps(firstFiles, secondDb)
            ) {
                throw VaultError("config", "Diretórios de perfis não podem se sobrepor.")
            }
            if (firstChatId != null && secondChatId != null && firstChatId == secondChatId) {
                throw VaultError("config", "Perfis isolados não podem compartilhar o mesmo canal.")
            }
        }

        private fun overlaps(a: Path, b: Path): Boolean = a.startsWith(b) || b.startsWith(a)
    }
}
