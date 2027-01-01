package com.vaultgram.platform

import com.vaultgram.core.CatalogStore
import com.vaultgram.core.StorageIdentity
import com.vaultgram.core.TransferConfig
import com.vaultgram.core.VaultCoreService
import com.vaultgram.core.VaultSyncConfig
import com.vaultgram.core.db.VaultSqlDatabase
import com.vaultgram.transport.AuthProvisioningService
import com.vaultgram.transport.SecretStore
import com.vaultgram.transport.StorageProfileConfig
import com.vaultgram.transport.TdClientSession
import com.vaultgram.transport.TdJsonClient
import com.vaultgram.transport.TdlibTransport
import com.vaultgram.transport.VaultChannelPolicy
import java.io.Closeable
import java.nio.file.Files
import java.nio.file.Path

data class ProfileEnvironmentLayout(
    val config: StorageProfileConfig,
    val catalogDbPath: Path,
    val workDir: Path,
)

data class DefaultProfilePair(
    val test: ProfileEnvironmentLayout,
    val production: ProfileEnvironmentLayout,
)

class BootstrappedProfile(
    val layout: ProfileEnvironmentLayout,
    val identity: StorageIdentity,
    val session: TdClientSession,
    val transport: TdlibTransport,
    val core: VaultCoreService,
) : Closeable {
    override fun close() {
        runCatching { core.close() }
        runCatching { session.close() }
    }
}

/**
 * Fábrica de inicialização que garante isolamento obrigatório entre perfis `test` e `production`
 * via [StorageProfileConfig.validateIsolation], mantendo `mode='single'` por padrão e
 * exclusão física desabilitada até a verificação de P1/P2 em conta real (Etapa 35).
 */
object ProfileBootstrap {
    const val DEFAULT_TEST_PROFILE_KEY: String = "test"
    const val DEFAULT_PRODUCTION_PROFILE_KEY: String = "production"
    const val DEFAULT_TEST_NAMESPACE: String = "desktop-v1"
    const val DEFAULT_PRODUCTION_NAMESPACE: String = "production-v1"

    fun createDefaultProfiles(
        baseDir: Path,
        testNamespace: String = DEFAULT_TEST_NAMESPACE,
        productionNamespace: String = DEFAULT_PRODUCTION_NAMESPACE,
    ): DefaultProfilePair {
        val root = baseDir.toAbsolutePath().normalize()
        val testLayout = ProfileEnvironmentLayout(
            config = StorageProfileConfig(
                profileKey = DEFAULT_TEST_PROFILE_KEY,
                environment = "test",
                namespace = testNamespace,
                databaseDir = root.resolve("test/tdlib_db"),
                filesDir = root.resolve("test/tdlib_files"),
            ),
            catalogDbPath = root.resolve("test/catalog/vault.db"),
            workDir = root.resolve("test/work"),
        )
        val productionLayout = ProfileEnvironmentLayout(
            config = StorageProfileConfig(
                profileKey = DEFAULT_PRODUCTION_PROFILE_KEY,
                environment = "production",
                namespace = productionNamespace,
                databaseDir = root.resolve("production/tdlib_db"),
                filesDir = root.resolve("production/tdlib_files"),
            ),
            catalogDbPath = root.resolve("production/catalog/vault.db"),
            workDir = root.resolve("production/work"),
        )
        StorageProfileConfig.validateIsolation(testLayout.config, productionLayout.config)
        return DefaultProfilePair(test = testLayout, production = productionLayout)
    }

    fun createAuthProvisioningService(
        profile: StorageProfileConfig,
        otherProfile: StorageProfileConfig,
        client: TdJsonClient,
        secretStore: SecretStore,
        timeoutMs: Long = 20_000L,
        allowCreateChannel: Boolean = true,
    ): AuthProvisioningService {
        StorageProfileConfig.validateIsolation(profile, otherProfile)
        return AuthProvisioningService(
            client = client,
            secretStore = secretStore,
            profile = profile,
            timeoutMs = timeoutMs,
            allowCreateChannel = allowCreateChannel,
        )
    }

    fun openProfileSession(
        layout: ProfileEnvironmentLayout,
        otherLayout: ProfileEnvironmentLayout,
        chatId: Long,
        otherChatId: Long? = null,
        client: TdJsonClient,
        databaseOpener: (Path) -> VaultSqlDatabase = AndroidVaultSqlDatabase::open,
        transferConfig: TransferConfig = TransferConfig(),
        defaultTimeoutMs: Long = 20_000L,
        clockNs: () -> Long = { System.currentTimeMillis() * 1_000_000L },
    ): BootstrappedProfile {
        StorageProfileConfig.validateIsolation(
            first = layout.config,
            second = otherLayout.config,
            firstChatId = chatId,
            secondChatId = otherChatId,
        )

        Files.createDirectories(layout.config.databaseDir)
        Files.createDirectories(layout.config.filesDir)
        Files.createDirectories(layout.workDir)
        Files.createDirectories(layout.workDir.resolve("staging"))
        layout.catalogDbPath.toAbsolutePath().parent?.let { Files.createDirectories(it) }

        val identity = StorageIdentity(
            environment = layout.config.environment,
            chatId = chatId,
            namespace = layout.config.namespace,
        )
        val syncConfig = VaultSyncConfig(
            chatId = chatId,
            namespace = layout.config.namespace,
            environment = layout.config.environment,
        )

        var db: VaultSqlDatabase? = null
        var catalog: CatalogStore? = null
        var session: TdClientSession? = null
        return try {
            db = databaseOpener(layout.catalogDbPath)
            catalog = CatalogStore(db, identity = identity)
            val policy = VaultChannelPolicy.forChannel(chatId)
            session = TdClientSession(client = client, policy = policy, defaultTimeoutMs = defaultTimeoutMs)
            val transport = TdlibTransport(
                session = session,
                chatId = chatId,
                cacheDir = layout.config.filesDir,
                storageIdentity = identity,
                tempDir = layout.workDir.resolve("staging"),
            )
            val core = VaultCoreService(
                catalog = catalog,
                transport = transport,
                syncConfig = syncConfig,
                transferConfig = transferConfig,
                clockNs = clockNs,
                workDir = layout.workDir,
            )
            BootstrappedProfile(
                layout = layout,
                identity = identity,
                session = session,
                transport = transport,
                core = core,
            )
        } catch (t: Throwable) {
            if (catalog != null) {
                runCatching { catalog.close() }
            } else {
                runCatching { db?.close() }
            }
            runCatching { session?.close() }
            throw t
        }
    }
}
