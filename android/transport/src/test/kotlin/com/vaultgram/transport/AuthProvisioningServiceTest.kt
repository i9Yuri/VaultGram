package com.vaultgram.transport

import com.vaultgram.core.SERVER_ID_UNIT
import com.vaultgram.core.TDLIB_CHANNEL_ID_BASE
import com.vaultgram.core.VaultError
import com.vaultgram.core.opsCaption
import com.vaultgram.core.sha256Hex
import com.vaultgram.core.storageCaption
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Path
import java.security.SecureRandom
import java.util.Base64
import java.util.concurrent.ConcurrentHashMap

private class InMemorySecretStore : SecretStore {
    val creds = ConcurrentHashMap<String, VaultCredentials>()
    val keys = ConcurrentHashMap<String, String>()
    private val rng = SecureRandom()

    override fun loadCredentials(profileKey: String): VaultCredentials? = creds[profileKey]
    override fun saveCredentials(profileKey: String, credentials: VaultCredentials) {
        creds[profileKey] = credentials
    }
    override fun deleteCredentials(profileKey: String) {
        creds.remove(profileKey)
    }
    override fun loadOrCreateDbEncryptionKeyBase64(profileKey: String): String =
        keys.computeIfAbsent(profileKey) {
            val raw = ByteArray(32)
            rng.nextBytes(raw)
            Base64.getEncoder().encodeToString(raw)
        }
    override fun deleteDbEncryptionKey(profileKey: String) {
        keys.remove(profileKey)
    }
}

class AuthProvisioningServiceTest {
    private fun profile(tempDir: Path, key: String, env: String, ns: String) = StorageProfileConfig(
        profileKey = key,
        environment = env,
        namespace = ns,
        databaseDir = tempDir.resolve("$key/db"),
        filesDir = tempDir.resolve("$key/files"),
    )

    @Test
    fun completesFullAuthFlowWithEmailAnd2FARetriesWithoutLeakingSecrets(@TempDir tempDir: Path) {
        val fake = FakeTdJsonClient(tempDir.resolve("prod/files"), accountId = 987654321L)
        fake.requireEmailFlow = true
        fake.rejectNextCodeOnce = true
        fake.rejectNextPasswordOnce = true
        val secrets = InMemorySecretStore()
        val prodProfile = profile(tempDir, "prod", "production", "main-v1")

        val secretHash = "api_hash_never_leak_999"
        val secretPhone = "+5511999990000"
        val secretCode = "12345"
        val secretEmail = "dono@example.com"
        val secretEmailCode = "67890"
        val secretPassword = "my_2fa_password_xyz"

        AuthProvisioningService(fake, secrets, prodProfile, timeoutMs = 1_000L).use { svc ->
            assertEquals(AuthUiState.WaitingCredentials, svc.start())
            assertTrue(svc.submitCredentials(123456, secretHash) is AuthUiState.WaitingPhone)

            val dbKey = fake.lastDbEncryptionKey!!
            assertEquals(32, Base64.getDecoder().decode(dbKey).size)
            assertEquals(dbKey, secrets.loadOrCreateDbEncryptionKeyBase64("prod"))
            assertTrue(fake.executedRequests.any { it.type == "setLogVerbosityLevel" && it.longOrNull("new_verbosity_level") == 0L })

            assertTrue(svc.submitPhone(secretPhone) is AuthUiState.WaitingCode)

            val codeRetry = svc.submitCode(secretCode) as AuthUiState.WaitingCode
            assertTrue(codeRetry.retryMessage != null)
            assertFalse(codeRetry.toString().contains(secretCode))

            assertTrue(svc.submitCode(secretCode) is AuthUiState.WaitingEmailAddress)
            assertTrue(svc.submitEmailAddress(secretEmail) is AuthUiState.WaitingEmailCode)
            assertTrue(svc.submitEmailCode(secretEmailCode) is AuthUiState.WaitingPassword)

            val pwdRetry = svc.submitPassword(secretPassword) as AuthUiState.WaitingPassword
            assertTrue(pwdRetry.retryMessage != null)
            assertFalse(pwdRetry.toString().contains(secretPassword))
            assertFalse(pwdRetry.toString().contains(secretHash))

            val ready = svc.submitPassword(secretPassword) as AuthUiState.Ready
            assertEquals(987654321L, ready.accountId)

            // Criação exige confirmação explícita
            assertEquals("confirmation_required", assertThrows(VaultError::class.java) {
                svc.createDedicatedPrivateChannel("VaultGram", "a".repeat(32), confirm = false)
            }.code)

            val identity = svc.createDedicatedPrivateChannel("VaultGram", "a".repeat(32), confirm = true)
            assertEquals("production", identity.environment)
            assertEquals("main-v1", identity.namespace)
            assertTrue(identity.chatId < TDLIB_CHANNEL_ID_BASE)

            // Recuperação/descoberta por ID explícito
            val storageCap = storageCaption("main-v1", "identity", sha256Hex("{}".toByteArray()))
            val opsCap = opsCaption("main-v1", "1-${"b".repeat(32)}", sha256Hex("{}".toByteArray()))
            fake.addMessage(identity.chatId, storageCap, "{}".toByteArray(), messageId = SERVER_ID_UNIT)
            fake.addMessage(identity.chatId, opsCap, "{}".toByteArray(), messageId = SERVER_ID_UNIT * 2)

            val discovered = svc.discoverChannelById(identity.chatId)
            assertEquals(setOf("main-v1"), discovered.namespaces)
            assertTrue(discovered.hasStorageMarker)
            assertTrue(discovered.hasHistory)
            assertEquals(identity, svc.verifyAndBindChannel(identity.chatId))

            // Nunca chamou getChats
            assertTrue(fake.sentRequests.none { it.type == "getChats" })
        }
    }

    @Test
    fun reusesExistingSessionWithZeroPromptsAndIsolatesProfiles(@TempDir tempDir: Path) {
        val secrets = InMemorySecretStore()
        val testProfile = profile(tempDir, "test", "test", "desktop-v1")
        val prodProfile = profile(tempDir, "prod", "production", "prod-v1")
        StorageProfileConfig.validateIsolation(testProfile, prodProfile, -100111L, -100222L)

        // Sobreposição de diretórios ou canal é rejeitada
        val overlapping = prodProfile.copy(databaseDir = testProfile.databaseDir.resolve("nested"))
        assertEquals("config", assertThrows(VaultError::class.java) {
            StorageProfileConfig.validateIsolation(testProfile, overlapping, -100111L, -100222L)
        }.code)
        assertEquals("config", assertThrows(VaultError::class.java) {
            StorageProfileConfig.validateIsolation(testProfile, prodProfile, -100111L, -100111L)
        }.code)

        secrets.saveCredentials("test", VaultCredentials(111, "test_hash"))
        val existingKey = secrets.loadOrCreateDbEncryptionKeyBase64("test")
        val fake = FakeTdJsonClient(testProfile.filesDir, accountId = 55L, sessionAlreadyAuthorized = true)

        AuthProvisioningService(fake, secrets, testProfile, timeoutMs = 1_000L).use { svc ->
            val st = svc.start() as AuthUiState.Ready
            assertEquals(55L, st.accountId)
            assertEquals(existingKey, fake.lastDbEncryptionKey)

            // Rejeita canal público
            val pubId = TDLIB_CHANNEL_ID_BASE - 777L
            fake.addChat(FakeTdJsonClient.StoredChat(pubId, "Público", publicUsernames = listOf("canal_pub")))
            assertEquals("forbidden", assertThrows(VaultError::class.java) {
                svc.verifyAndBindChannel(pubId)
            }.code)

            // Rejeita canal com expiração automática ativa
            val autoDelId = TDLIB_CHANNEL_ID_BASE - 888L
            fake.addChat(FakeTdJsonClient.StoredChat(autoDelId, "AutoDel", autoDeleteTime = 86400L))
            assertEquals("forbidden", assertThrows(VaultError::class.java) {
                svc.verifyAndBindChannel(autoDelId)
            }.code)
        }
    }
}
