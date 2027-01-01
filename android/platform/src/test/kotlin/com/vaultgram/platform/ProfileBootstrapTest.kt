package com.vaultgram.platform

import com.vaultgram.core.VaultError
import com.vaultgram.core.db.SqlConstraintException
import com.vaultgram.core.db.SqlCursor
import com.vaultgram.core.db.SqlStatement
import com.vaultgram.core.db.VaultSqlDatabase
import com.vaultgram.core.db.splitSqlStatements
import com.vaultgram.transport.SecretStore
import com.vaultgram.transport.StorageProfileConfig
import com.vaultgram.transport.TdJsonClient
import com.vaultgram.transport.VaultCredentials
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Path
import java.sql.Connection
import java.sql.DriverManager
import java.sql.PreparedStatement
import java.sql.ResultSet
import java.sql.SQLException
import java.sql.Types
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

class ProfileBootstrapTest {

    private class NoopTdJsonClient : TdJsonClient {
        override fun createClientId(): Int = 1
        override fun send(clientId: Int, requestJson: String) = Unit
        override fun receive(timeoutSeconds: Double): String? = null
        override fun execute(requestJson: String): String? = null
    }

    private class DummySecretStore : SecretStore {
        override fun loadCredentials(profileKey: String): VaultCredentials? = null
        override fun saveCredentials(profileKey: String, credentials: VaultCredentials) = Unit
        override fun deleteCredentials(profileKey: String) = Unit
        override fun loadOrCreateDbEncryptionKeyBase64(profileKey: String): String = "A".repeat(44)
        override fun deleteDbEncryptionKey(profileKey: String) = Unit
    }

    private class TestSqliteDb(private val conn: Connection) : VaultSqlDatabase {
        private val lock = ReentrantLock()
        private var depth = 0

        override fun exec(sql: String) {
            lock.withLock {
                try {
                    conn.createStatement().use { it.execute(sql) }
                } catch (exc: SQLException) {
                    if (exc.errorCode == 19 || (exc.message ?: "").contains("CONSTRAINT", ignoreCase = true)) {
                        throw SqlConstraintException(exc.message ?: "", exc)
                    }
                    throw exc
                }
            }
        }

        override fun execScript(sqlScript: String) {
            lock.withLock {
                for (stmt in splitSqlStatements(sqlScript)) {
                    exec(stmt)
                }
            }
        }

        override fun prepare(sql: String): SqlStatement = object : SqlStatement {
            private val ps: PreparedStatement = conn.prepareStatement(sql)
            override fun bindNull(index: Int) = ps.setNull(index, Types.NULL)
            override fun bindLong(index: Int, value: Long) = ps.setLong(index, value)
            override fun bindDouble(index: Int, value: Double) = ps.setDouble(index, value)
            override fun bindString(index: Int, value: String) = ps.setString(index, value)
            override fun executeUpdate(): Int = ps.executeUpdate()
            override fun executeQuery(): SqlCursor = wrapCursor(ps.executeQuery())
            override fun close() = ps.close()
        }

        private fun wrapCursor(rs: ResultSet): SqlCursor = object : SqlCursor {
            override fun next(): Boolean = rs.next()
            override fun isNull(index: Int): Boolean = rs.getObject(index + 1) == null
            override fun getString(index: Int): String? = rs.getString(index + 1)
            override fun getLong(index: Int): Long = rs.getLong(index + 1)
            override fun getLongOrNull(index: Int): Long? = rs.getLong(index + 1).takeUnless { rs.wasNull() }
            override fun getDouble(index: Int): Double = rs.getDouble(index + 1)
            override fun getInt(index: Int): Int = rs.getInt(index + 1)
            override fun getString(column: String): String? = rs.getString(column)
            override fun getLong(column: String): Long = rs.getLong(column)
            override fun getLongOrNull(column: String): Long? = rs.getLong(column).takeUnless { rs.wasNull() }
            override fun getDouble(column: String): Double = rs.getDouble(column)
            override fun getInt(column: String): Int = rs.getInt(column)
            override fun close() = rs.close()
        }

        override fun <T> inTransaction(block: (VaultSqlDatabase) -> T): T = lock.withLock {
            val outer = depth == 0
            if (outer) exec("BEGIN IMMEDIATE")
            depth++
            try {
                val res = block(this)
                depth--
                if (outer) exec("COMMIT")
                res
            } catch (t: Throwable) {
                depth--
                if (outer) runCatching { exec("ROLLBACK") }
                throw t
            }
        }

        override fun close() {
            lock.withLock {
                if (!conn.isClosed) conn.close()
            }
        }

        companion object {
            fun open(path: Path): TestSqliteDb {
                val conn = DriverManager.getConnection("jdbc:sqlite:${path.toAbsolutePath()}")
                conn.autoCommit = true
                return TestSqliteDb(conn)
            }
        }
    }

    @Test
    fun `default profiles are isolated and open session enforces single mode with purge disabled`(
        @TempDir tempDir: Path,
    ) {
        val profiles = ProfileBootstrap.createDefaultProfiles(tempDir)
        assertEquals("test", profiles.test.config.environment)
        assertEquals("production", profiles.production.config.environment)
        assertEquals("desktop-v1", profiles.test.config.namespace)
        assertEquals("production-v1", profiles.production.config.namespace)

        val auth = ProfileBootstrap.createAuthProvisioningService(
            profile = profiles.test.config,
            otherProfile = profiles.production.config,
            client = NoopTdJsonClient(),
            secretStore = DummySecretStore(),
        )
        auth.use {
            assertEquals("WaitingCredentials", it.start()::class.simpleName)
        }

        val testChatId = -1_001_000_000_001L
        val prodChatId = -1_001_000_000_002L
        ProfileBootstrap.openProfileSession(
            layout = profiles.test,
            otherLayout = profiles.production,
            chatId = testChatId,
            otherChatId = prodChatId,
            client = NoopTdJsonClient(),
            databaseOpener = TestSqliteDb::open,
            defaultTimeoutMs = 50L,
        ).use { bootstrapped ->
            assertEquals("single", bootstrapped.core.syncState().mode)
            assertTrue(bootstrapped.core.isReadOnlyInventoryProfile)
            assertFalse(bootstrapped.core.isAutoRetentionAllowed)
            assertEquals(testChatId, bootstrapped.transport.chatId)
            assertEquals("test", bootstrapped.transport.environment)
            assertThrows(VaultError::class.java) {
                bootstrapped.core.requestPhysicalPurge()
            }
        }
    }

    @Test
    fun `bootstrap rejects overlapping directories and shared channel IDs`(@TempDir tempDir: Path) {
        val profiles = ProfileBootstrap.createDefaultProfiles(tempDir)

        val overlapping = profiles.production.copy(
            config = StorageProfileConfig(
                profileKey = "production",
                environment = "production",
                namespace = "production-v1",
                databaseDir = profiles.test.config.databaseDir.resolve("nested"),
                filesDir = tempDir.resolve("production/files_ok"),
            ),
        )
        val overlapErr = assertThrows(VaultError::class.java) {
            ProfileBootstrap.createAuthProvisioningService(
                profile = profiles.test.config,
                otherProfile = overlapping.config,
                client = NoopTdJsonClient(),
                secretStore = DummySecretStore(),
            )
        }
        assertEquals("config", overlapErr.code)

        val sharedChatId = -1_001_000_000_009L
        val chatErr = assertThrows(VaultError::class.java) {
            ProfileBootstrap.openProfileSession(
                layout = profiles.test,
                otherLayout = profiles.production,
                chatId = sharedChatId,
                otherChatId = sharedChatId,
                client = NoopTdJsonClient(),
                databaseOpener = TestSqliteDb::open,
            )
        }
        assertEquals("config", chatErr.code)
    }
}
