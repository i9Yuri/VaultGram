package com.vaultgram.platform

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import com.vaultgram.core.VaultError
import com.vaultgram.transport.SecretStore
import com.vaultgram.transport.TdJson
import com.vaultgram.transport.TdJsonLong
import com.vaultgram.transport.TdJsonString
import com.vaultgram.transport.VaultCredentials
import com.vaultgram.transport.tdJsonObject
import java.io.File
import java.nio.ByteBuffer
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.KeyStore
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

interface SecretKeyProvider {
    fun getOrCreateKey(alias: String): SecretKey
}

/**
 * Provedor de chave AES-256 em `AndroidKeyStore`.
 * Não exige prompt biométrico para permitir execução contínua de `WorkManager`
 * em segundo plano após o primeiro desbloqueio do dispositivo.
 */
class AndroidKeyStoreKeyProvider : SecretKeyProvider {
    override fun getOrCreateKey(alias: String): SecretKey {
        val keyStore = KeyStore.getInstance(KEYSTORE_PROVIDER).apply { load(null) }
        val existing = keyStore.getKey(alias, null) as? SecretKey
        if (existing != null) {
            return existing
        }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER)
        val spec = KeyGenParameterSpec.Builder(
            alias,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
        )
            .setKeySize(256)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setRandomizedEncryptionRequired(true)
            .setUserAuthenticationRequired(false)
            .build()
        generator.init(spec)
        return generator.generateKey()
    }

    companion object {
        const val KEYSTORE_PROVIDER: String = "AndroidKeyStore"
    }
}

/**
 * Envelope binário versionado AES-256-GCM:
 * `[4 bytes magic "VGS1"][1 byte version=1][1 byte ivLen=12][ivLen bytes IV][ciphertext+tag16]`.
 * Usa AAD vinculado a `purpose` e `profileKey` para impedir troca entre perfis.
 */
object AesGcmSecretEnvelope {
    val MAGIC: ByteArray = byteArrayOf(0x56, 0x47, 0x53, 0x31) // "VGS1"
    const val VERSION: Byte = 1
    const val IV_LENGTH: Int = 12
    const val TAG_LENGTH_BITS: Int = 128
    const val HEADER_LENGTH: Int = 6 // 4 magic + 1 version + 1 ivLen
    private const val MIN_TAG_BYTES: Int = 16
    private const val TRANSFORMATION: String = "AES/GCM/NoPadding"

    fun buildAad(purpose: String, profileKey: String): ByteArray =
        "vaultgram-secret:v1:$purpose:$profileKey".toByteArray(Charsets.UTF_8)

    fun encrypt(plaintext: ByteArray, key: SecretKey, aad: ByteArray): ByteArray {
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, key)
        cipher.updateAAD(aad)
        val iv = cipher.iv
            ?: throw VaultError("crypto", "Provedor AES-GCM não retornou IV.")
        if (iv.size != IV_LENGTH) {
            throw VaultError("crypto", "Tamanho de IV AES-GCM inesperado.")
        }
        val ciphertext = cipher.doFinal(plaintext)
        val out = ByteBuffer.allocate(HEADER_LENGTH + iv.size + ciphertext.size)
        out.put(MAGIC)
        out.put(VERSION)
        out.put(iv.size.toByte())
        out.put(iv)
        out.put(ciphertext)
        return out.array()
    }

    fun decrypt(blob: ByteArray, key: SecretKey, aad: ByteArray): ByteArray {
        if (blob.size < HEADER_LENGTH + IV_LENGTH + MIN_TAG_BYTES) {
            throw VaultError("crypto", "Blob de segredo inválido ou truncado.")
        }
        for (i in MAGIC.indices) {
            if (blob[i] != MAGIC[i]) {
                throw VaultError("crypto", "Cabeçalho de segredo inválido.")
            }
        }
        if (blob[4] != VERSION) {
            throw VaultError("crypto", "Versão de envelope de segredo não suportada.")
        }
        val ivLen = blob[5].toInt() and 0xFF
        if (ivLen != IV_LENGTH) {
            throw VaultError("crypto", "Tamanho de IV inválido no envelope de segredo.")
        }
        val ciphertextStart = HEADER_LENGTH + ivLen
        if (blob.size < ciphertextStart + MIN_TAG_BYTES) {
            throw VaultError("crypto", "Payload de segredo truncado.")
        }
        val iv = blob.copyOfRange(HEADER_LENGTH, ciphertextStart)
        val ciphertext = blob.copyOfRange(ciphertextStart, blob.size)
        return try {
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(TAG_LENGTH_BITS, iv))
            cipher.updateAAD(aad)
            cipher.doFinal(ciphertext)
        } catch (_: Exception) {
            throw VaultError("crypto", "Falha ao decifrar segredo armazenado.")
        }
    }
}

/**
 * Implementação de [SecretStore] usando `AndroidKeyStore` (`AES/GCM/NoPadding`).
 * Grava exclusivamente em `context.noBackupFilesDir/vaultgram_secrets` e nunca loga segredos.
 */
class AndroidKeystoreSecretStore(
    private val storageDir: File,
    private val keyProvider: SecretKeyProvider = AndroidKeyStoreKeyProvider(),
    private val keyAlias: String = DEFAULT_KEY_ALIAS,
) : SecretStore {
    private val secureRandom = SecureRandom()

    constructor(context: Context) : this(
        storageDir = File(context.noBackupFilesDir, SECRETS_DIR_NAME),
        keyProvider = AndroidKeyStoreKeyProvider(),
        keyAlias = DEFAULT_KEY_ALIAS,
    )

    override fun loadCredentials(profileKey: String): VaultCredentials? {
        val raw = readSecret(profileKey, PURPOSE_CREDENTIALS) ?: return null
        return try {
            val obj = TdJson.parseObject(raw.toString(Charsets.UTF_8))
            val apiId = obj.intOrNull("api_id")
                ?: throw VaultError("crypto", "Credenciais armazenadas sem api_id válido.")
            val apiHash = obj.stringOrNull("api_hash")
                ?: throw VaultError("crypto", "Credenciais armazenadas sem api_hash válido.")
            VaultCredentials(apiId = apiId, apiHash = apiHash)
        } catch (exc: VaultError) {
            throw exc
        } catch (_: Exception) {
            throw VaultError("crypto", "Formato inválido nas credenciais armazenadas.")
        } finally {
            raw.fill(0)
        }
    }

    override fun saveCredentials(profileKey: String, credentials: VaultCredentials) {
        val payload = TdJson.encode(
            tdJsonObject(
                "api_id" to TdJsonLong(credentials.apiId.toLong()),
                "api_hash" to TdJsonString(credentials.apiHash),
            ),
        ).toByteArray(Charsets.UTF_8)
        try {
            writeSecret(profileKey, PURPOSE_CREDENTIALS, payload)
        } finally {
            payload.fill(0)
        }
    }

    override fun deleteCredentials(profileKey: String) {
        deleteSecret(profileKey, PURPOSE_CREDENTIALS)
    }

    override fun loadOrCreateDbEncryptionKeyBase64(profileKey: String): String {
        val existing = readSecret(profileKey, PURPOSE_DB_KEY)
        if (existing != null) {
            try {
                if (existing.size != DB_KEY_BYTES) {
                    throw VaultError("crypto", "Chave do banco armazenada com tamanho inválido.")
                }
                return Base64.getEncoder().encodeToString(existing)
            } finally {
                existing.fill(0)
            }
        }
        val freshKey = ByteArray(DB_KEY_BYTES)
        secureRandom.nextBytes(freshKey)
        return try {
            writeSecret(profileKey, PURPOSE_DB_KEY, freshKey)
            Base64.getEncoder().encodeToString(freshKey)
        } finally {
            freshKey.fill(0)
        }
    }

    override fun deleteDbEncryptionKey(profileKey: String) {
        deleteSecret(profileKey, PURPOSE_DB_KEY)
    }

    private fun readSecret(profileKey: String, purpose: String): ByteArray? {
        validateProfileKey(profileKey)
        val target = secretFile(profileKey, purpose)
        if (!target.exists()) return null
        val blob = target.readBytes()
        val key = keyProvider.getOrCreateKey(keyAlias)
        val aad = AesGcmSecretEnvelope.buildAad(purpose, profileKey)
        return AesGcmSecretEnvelope.decrypt(blob, key, aad)
    }

    private fun writeSecret(profileKey: String, purpose: String, plaintext: ByteArray) {
        validateProfileKey(profileKey)
        if (!storageDir.exists() && !storageDir.mkdirs()) {
            throw VaultError("storage", "Não foi possível criar diretório privado de segredos.")
        }
        val key = keyProvider.getOrCreateKey(keyAlias)
        val aad = AesGcmSecretEnvelope.buildAad(purpose, profileKey)
        val encrypted = AesGcmSecretEnvelope.encrypt(plaintext, key, aad)
        val target = secretFile(profileKey, purpose)
        val temp = File(storageDir, "${target.name}.tmp")
        temp.writeBytes(encrypted)
        try {
            Files.move(
                temp.toPath(),
                target.toPath(),
                StandardCopyOption.REPLACE_EXISTING,
                StandardCopyOption.ATOMIC_MOVE,
            )
        } catch (_: Exception) {
            Files.move(
                temp.toPath(),
                target.toPath(),
                StandardCopyOption.REPLACE_EXISTING,
            )
        }
    }

    private fun deleteSecret(profileKey: String, purpose: String) {
        validateProfileKey(profileKey)
        val target = secretFile(profileKey, purpose)
        if (target.exists()) {
            target.delete()
        }
    }

    private fun secretFile(profileKey: String, purpose: String): File {
        val hash = sha256Hex(profileKey)
        return File(storageDir, "${purpose}_${hash}.bin")
    }

    private fun validateProfileKey(profileKey: String) {
        if (profileKey.isBlank()) {
            throw VaultError("config", "Chave de perfil inválida.")
        }
    }

    private fun sha256Hex(input: String): String {
        val digest = MessageDigest.getInstance("SHA-256")
            .digest(input.toByteArray(Charsets.UTF_8))
        val chars = CharArray(digest.size * 2)
        val hex = "0123456789abcdef"
        for (i in digest.indices) {
            val v = digest[i].toInt() and 0xFF
            chars[i * 2] = hex[v ushr 4]
            chars[i * 2 + 1] = hex[v and 0x0F]
        }
        return String(chars)
    }

    companion object {
        const val DEFAULT_KEY_ALIAS: String = "vaultgram_secrets_aes_gcm_v1"
        const val SECRETS_DIR_NAME: String = "vaultgram_secrets"
        const val PURPOSE_CREDENTIALS: String = "creds"
        const val PURPOSE_DB_KEY: String = "dbkey"
        const val DB_KEY_BYTES: Int = 32
    }
}
