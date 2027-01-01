package com.vaultgram.core

import com.vaultgram.core.db.JdbcVaultSqlDatabase
import com.vaultgram.core.transport.InMemoryVaultTransport
import com.vaultgram.core.transport.TelegramSource
import org.junit.jupiter.api.Assertions.assertArrayEquals
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Files
import java.nio.file.Path
import java.util.concurrent.atomic.AtomicLong

class VaultCoreServiceTest {
    private val namespace = "facade-ns"
    private val chatId = -1006667778889L
    private val sourceChatId = -100222333L

    private fun openService(
        dbPath: Path,
        transport: InMemoryVaultTransport,
        workDir: Path,
        environment: String = "simulation",
        clock: AtomicLong = AtomicLong(1_700_000_000_000_000_000L),
        settleNs: Long = 10_000_000_000L,
    ): VaultCoreService {
        val cfg = VaultSyncConfig(chatId = chatId, namespace = namespace, environment = environment)
        val store = CatalogStore(JdbcVaultSqlDatabase.open(dbPath), identity = cfg.identity)
        return VaultCoreService(
            catalog = store,
            transport = transport,
            syncConfig = cfg,
            transferConfig = TransferConfig(volumeSize = 200_000L, concurrency = 1, attempts = 5, queueMode = "smart"),
            clockNs = { clock.get() },
            settleNs = settleNs,
            workDir = workDir,
        )
    }

    @Test
    fun facadeCoversCatalogCrudSearchFavoritesRecentsTrashAndRetention(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val clock = AtomicLong(1_700_000_000_000_000_000L)
        openService(tempDir.resolve("crud.sqlite"), transport, tempDir.resolve("w"), clock = clock).use { svc ->
            val rootFolder = svc.mkdir("Relatórios")
            val subFolder = svc.mkdir("Financeiro", rootFolder)
            svc.rename(subFolder, "Straße.2026")
            assertEquals("Straße.2026", svc.get(subFolder).name)

            // Busca FTS5 Unicode prefixo
            assertEquals(listOf(subFolder), svc.search("stra").map { it.id })
            assertEquals(listOf(rootFolder), svc.search("relat").map { it.id })

            // Bloqueio de ciclo ao mover
            val cycleErr = assertThrows(VaultError::class.java) { svc.move(rootFolder, subFolder) }
            assertEquals("cycle", cycleErr.code)

            // Favoritos e recentes preservam modified_at
            val modBefore = svc.get(subFolder).modifiedAt
            clock.addAndGet(5_000_000_000L)
            svc.setFavorite(subFolder, true)
            svc.markOpened(subFolder)
            assertEquals(modBefore, svc.get(subFolder).modifiedAt)
            assertEquals(listOf(subFolder), svc.favorites().map { it.id })
            assertEquals(listOf(subFolder), svc.recents().map { it.id })

            // Lixeira, retenção e restauração
            svc.trash(subFolder)
            assertEquals(listOf(subFolder), svc.trash().map { it.id })
            assertTrue(svc.trashRetention().any { it.nodeId == subFolder && !it.eligible })
            svc.restore(subFolder)
            assertTrue(svc.trash().isEmpty())
            assertEquals(listOf(subFolder), svc.list(rootFolder).map { it.id })
        }
    }

    @Test
    fun facadeSyncV2KeepsSingleModeDefaultAndPropagatesTransfersAndImports(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        transport.registerImportSource(TelegramSource(sourceChatId, "Origem"))
        val importedBytes = "arquivo importado via fachada".toByteArray()
        val tgDoc = transport.addImportDocument(sourceChatId, "fac.txt", importedBytes)

        val clock = AtomicLong(1_700_000_000_000_000_000L)
        val settleNs = 5_000_000_000L
        val file = tempDir.resolve("local.bin")
        val localBytes = ByteArray(220_000) { i -> (i and 0xFF).toByte() }
        Files.write(file, localBytes)

        openService(tempDir.resolve("a.sqlite"), transport, tempDir.resolve("wa"), clock = clock, settleNs = settleNs).use { a ->
            openService(tempDir.resolve("b.sqlite"), transport, tempDir.resolve("wb"), clock = clock, settleNs = settleNs).use { b ->
                val summary = a.migrateToSyncV2(label = "AndroidA")
                assertEquals("single", summary.mode)
                assertTrue(a.isSyncV2Active())

                // Importação exige confirm = true
                assertEquals("confirmation_required", assertThrows(VaultError::class.java) {
                    a.enqueueTelegramImport(sourceChatId, listOf(tgDoc), confirm = false)
                }.code)

                val folder = a.mkdir("SyncDir")
                a.enqueueUpload(file, folder)
                a.enqueueTelegramImport(sourceChatId, listOf(tgDoc), folder, confirm = true)
                a.runReady()

                // Publica checkpoint após T_settle
                a.pullSyncV2()
                clock.addAndGet(settleNs + 1_000_000_000L)
                a.pullSyncV2()
                val ckptRef = a.publishCheckpointV2()
                assertTrue(ckptRef.messageId > 0L)

                b.reconcile()
                assertEquals(a.catalog.genesisFromDb().stateHash(), b.catalog.genesisFromDb().stateHash())
                val filesB = b.list(folder)
                assertEquals(setOf("local.bin", "fac.txt"), filesB.map { it.name }.toSet())

                val importedB = filesB.first { it.name == "fac.txt" }
                val dl = tempDir.resolve("fac_dl.txt")
                b.enqueueDownload(importedB.id, dl)
                b.runReady()
                assertArrayEquals(importedBytes, Files.readAllBytes(dl))
            }
        }
    }

    @Test
    fun facadeBlocksPhysicalPurgeAndAutoRetentionForRealProfilesAndSyncV2(@TempDir tempDir: Path) {
        val prodTransport = InMemoryVaultTransport(chatId, environment = "production")
        openService(
            dbPath = tempDir.resolve("prod.sqlite"),
            transport = prodTransport,
            workDir = tempDir.resolve("wp"),
            environment = "production",
        ).use { prod ->
            assertTrue(prod.isReadOnlyInventoryProfile)
            assertFalse(prod.isAutoRetentionAllowed)
            assertNull(prod.prepareAutoRetention())
            assertEquals("purge_unsupported", assertThrows(VaultError::class.java) {
                prod.requirePhysicalPurgeAllowed()
            }.code)
            assertEquals("purge_unsupported", assertThrows(VaultError::class.java) {
                prod.requestPhysicalPurge()
            }.code)
            val inventory = prod.planOrphans()
            assertNotNull(inventory)
            assertTrue(inventory.issues.isEmpty())
        }

        val testTransport = InMemoryVaultTransport(chatId, environment = "test")
        openService(
            dbPath = tempDir.resolve("test.sqlite"),
            transport = testTransport,
            workDir = tempDir.resolve("wt"),
            environment = "test",
        ).use { testSvc ->
            assertTrue(testSvc.isReadOnlyInventoryProfile)
            assertFalse(testSvc.isAutoRetentionAllowed)
            assertEquals("purge_unsupported", assertThrows(VaultError::class.java) {
                testSvc.requestPhysicalPurge()
            }.code)
        }

        val simTransport = InMemoryVaultTransport(chatId, environment = "simulation")
        openService(
            dbPath = tempDir.resolve("sim.sqlite"),
            transport = simTransport,
            workDir = tempDir.resolve("ws"),
            environment = "simulation",
        ).use { sim ->
            sim.migrateToSyncV2(label = "Sim")
            assertFalse(sim.isReadOnlyInventoryProfile)
            assertFalse(sim.isAutoRetentionAllowed)
            assertNull(sim.prepareAutoRetention())
            val blockers = sim.evaluateV2GcBlockers(volumeMsgId = 999L)
            assertTrue("d1_physical_purge_disabled" in blockers)
            assertEquals("purge_blocked", assertThrows(VaultError::class.java) {
                sim.requirePhysicalPurgeAllowed(volumeMsgId = 999L)
            }.code)
            assertEquals("purge_unsupported", assertThrows(VaultError::class.java) {
                sim.requestPhysicalPurge()
            }.code)
        }
    }
}
