package com.vaultgram.platform

import com.vaultgram.core.VaultError
import com.vaultgram.transport.VaultCredentials
import org.junit.jupiter.api.Assertions.assertArrayEquals
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNotEquals
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.io.File
import java.nio.file.Path
import java.util.Base64
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey

class AesGcmSecretEnvelopeTest {

    private class InMemoryKeyProvider : SecretKeyProvider {
        private val keys = HashMap<String, SecretKey>()

        override fun getOrCreateKey(alias: String): SecretKey = keys.getOrPut(alias) {
            KeyGenerator.getInstance("AES").apply { init(256) }.generateKey()
        }
    }

    @Test
    fun `envelope uses VGS1 header, version 1, 12-byte randomized IV and round-trips`() {
        val key = InMemoryKeyProvider().getOrCreateKey("test-alias")
        val aad = AesGcmSecretEnvelope.buildAad("creds", "test")
        val plaintext = """{"api_id":12345,"api_hash":"0123456789abcdef0123456789abcdef"}""".toByteArray(Charsets.UTF_8)

        val blob1 = AesGcmSecretEnvelope.encrypt(plaintext, key, aad)
        val blob2 = AesGcmSecretEnvelope.encrypt(plaintext, key, aad)

        assertArrayEquals(AesGcmSecretEnvelope.MAGIC, blob1.copyOfRange(0, 4))
        assertEquals(AesGcmSecretEnvelope.VERSION, blob1[4])
        assertEquals(AesGcmSecretEnvelope.IV_LENGTH, blob1[5].toInt() and 0xFF)
        assertFalse(blob1.copyOfRange(6, 18).contentEquals(blob2.copyOfRange(6, 18)))

        val decrypted1 = AesGcmSecretEnvelope.decrypt(blob1, key, aad)
        val decrypted2 = AesGcmSecretEnvelope.decrypt(blob2, key, aad)
        assertArrayEquals(plaintext, decrypted1)
        assertArrayEquals(plaintext, decrypted2)
    }

    @Test
    fun `envelope rejects tampered payload, wrong AAD, wrong magic and truncated blob`() {
        val key = InMemoryKeyProvider().getOrCreateKey("test-alias")
        val aad = AesGcmSecretEnvelope.buildAad("dbkey", "production")
        val plaintext = ByteArray(32) { it.toByte() }
        val valid = AesGcmSecretEnvelope.encrypt(plaintext, key, aad)

        val tampered = valid.copyOf().also { it[it.lastIndex] = (it[it.lastIndex].toInt() xor 0xFF).toByte() }
        val wrongMagic = valid.copyOf().also { it[0] = 'X'.code.toByte() }
        val wrongVersion = valid.copyOf().also { it[4] = 9 }
        val truncated = valid.copyOfRange(0, AesGcmSecretEnvelope.HEADER_LENGTH + 8)
        val otherProfileAad = AesGcmSecretEnvelope.buildAad("dbkey", "test")

        listOf(
            { AesGcmSecretEnvelope.decrypt(tampered, key, aad) },
            { AesGcmSecretEnvelope.decrypt(valid, key, otherProfileAad) },
            { AesGcmSecretEnvelope.decrypt(wrongMagic, key, aad) },
            { AesGcmSecretEnvelope.decrypt(wrongVersion, key, aad) },
            { AesGcmSecretEnvelope.decrypt(truncated, key, aad) },
        ).forEach { op ->
            val err = assertThrows(VaultError::class.java) { op() }
            assertEquals("crypto", err.code)
        }
    }

    @Test
    fun `secret store persists encrypted credentials and 32-byte DB key per isolated profile`(@TempDir tempDir: Path) {
        val secretsDir = File(tempDir.toFile(), "no_backup_secrets")
        val store = AndroidKeystoreSecretStore(secretsDir, InMemoryKeyProvider())

        assertNull(store.loadCredentials("test"))
        val creds = VaultCredentials(apiId = 999999, apiHash = "super_secret_hash_value_123456")
        store.saveCredentials("test", creds)

        val files = secretsDir.listFiles().orEmpty()
        assertEquals(1, files.size)
        val onDisk = files[0].readText(Charsets.ISO_8859_1)
        assertFalse(onDisk.contains("super_secret_hash_value_123456"))
        assertFalse(onDisk.contains("999999"))
        assertEquals(creds, store.loadCredentials("test"))
        assertNull(store.loadCredentials("production"))

        val keyTest1 = store.loadOrCreateDbEncryptionKeyBase64("test")
        val keyTest2 = store.loadOrCreateDbEncryptionKeyBase64("test")
        val keyProd = store.loadOrCreateDbEncryptionKeyBase64("production")
        assertEquals(keyTest1, keyTest2)
        assertNotEquals(keyTest1, keyProd)
        assertEquals(32, Base64.getDecoder().decode(keyTest1).size)
        assertEquals(32, Base64.getDecoder().decode(keyProd).size)

        store.deleteCredentials("test")
        store.deleteDbEncryptionKey("test")
        assertNull(store.loadCredentials("test"))
        assertTrue(store.loadOrCreateDbEncryptionKeyBase64("test") != keyTest1)
    }
}
