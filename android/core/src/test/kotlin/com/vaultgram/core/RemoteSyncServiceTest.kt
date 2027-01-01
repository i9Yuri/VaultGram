package com.vaultgram.core

import com.vaultgram.core.db.JdbcVaultSqlDatabase
import com.vaultgram.core.transport.InMemoryVaultTransport
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Path
import java.util.concurrent.atomic.AtomicLong

class RemoteSyncServiceTest {
    private val namespace = "sync-test"
    private val chatId = -1001112223334L
    private val settleNs = 10_000_000_000L // 10s para testes

    private fun hexId(n: Int): String = "%032x".format(n)
    private fun hexSha(ch: Char): String = ch.toString().repeat(64)

    private fun makeConfig(): VaultSyncConfig = VaultSyncConfig(
        chatId = chatId,
        namespace = namespace,
        environment = "simulation",
    )

    private fun makeManifest(
        nodeId: String,
        name: String,
        size: Long,
        sha256: String,
        msgId: Long,
    ): JsonObject = JsonObject(
        mapOf(
            "v" to JsonInt(1L),
            "type" to JsonString("file"),
            "id" to JsonString(nodeId),
            "name" to JsonString(name),
            "size" to JsonInt(size),
            "sha256" to JsonString(sha256),
            "volume_size" to JsonInt(MAX_VOLUME),
            "volumes" to JsonArray(
                listOf(
                    JsonObject(
                        mapOf(
                            "i" to JsonInt(0L),
                            "size" to JsonInt(size),
                            "sha256" to JsonString(sha256),
                            "msg" to JsonInt(msgId),
                            "chat" to JsonInt(chatId),
                            "uid" to JsonString("vol_$msgId"),
                        ),
                    ),
                ),
            ),
        ),
    )

    private fun opHello(label: String): JsonObject =
        JsonObject(mapOf("op" to JsonString("hello"), "label" to JsonString(label)))

    private fun opMode(value: String): JsonObject =
        JsonObject(mapOf("op" to JsonString("mode"), "value" to JsonString(value)))

    private fun opMkdir(nodeId: String, parentId: String?, name: String): JsonObject =
        JsonObject(
            mapOf(
                "op" to JsonString("mkdir"),
                "node" to JsonString(nodeId),
                "parent" to (parentId?.let(::JsonString) ?: JsonNull),
                "name" to JsonString(name),
            ),
        )

    private fun opPutFile(nodeId: String, parentId: String?, name: String, manifest: JsonObject): JsonObject =
        JsonObject(
            mapOf(
                "op" to JsonString("put_file"),
                "node" to JsonString(nodeId),
                "parent" to (parentId?.let(::JsonString) ?: JsonNull),
                "name" to JsonString(name),
                "mime" to JsonString("application/octet-stream"),
                "manifest" to manifest,
                "integrity" to JsonString("known"),
                "telegram_message_at" to JsonNull,
            ),
        )

    private fun opSetContent(nodeId: String, expect: String, manifest: JsonObject): JsonObject =
        JsonObject(
            mapOf(
                "op" to JsonString("set_content"),
                "node" to JsonString(nodeId),
                "expect" to JsonString(expect),
                "manifest" to manifest,
            ),
        )

    private fun openService(
        dbPath: Path,
        transport: InMemoryVaultTransport,
        clock: AtomicLong,
        idCounter: AtomicLong? = null,
    ): Pair<CatalogStore, RemoteSyncService> {
        val cfg = makeConfig()
        val store = CatalogStore(JdbcVaultSqlDatabase.open(dbPath), identity = cfg.identity)
        val service = RemoteSyncService(
            catalog = store,
            transport = transport,
            config = cfg,
            clockNs = { clock.get() },
            settleNs = settleNs,
            idGenerator = if (idCounter != null) {
                { "%032x".format(idCounter.incrementAndGet()) }
            } else {
                {
                    val bytes = ByteArray(16)
                    java.security.SecureRandom().nextBytes(bytes)
                    bytesToHex(bytes)
                }
            },
        )
        return store to service
    }

    @Test
    fun migratesV1ToV2AndSyncsBidirectionallyWithIdenticalStateHash(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val clock = AtomicLong(1_700_000_000_000_000_000L)
        val (storeA, syncA) = openService(tempDir.resolve("a.db"), transport, clock)
        val (storeB, syncB) = openService(tempDir.resolve("b.db"), transport, clock)

        storeA.use {
            storeB.use {
                val summaryA = syncA.migrateToSyncV2(label = "DeviceA")
                assertEquals("single", summaryA.mode)
                assertEquals(storeA.deviceId(), summaryA.writerDevice)
                assertNotNull(summaryA.fenceMessageId)
                assertEquals(1L, summaryA.fenceSeq)

                // hello e writer em eventos separados (dseq 1 e 2)
                val evsA = storeA.syncEvents()
                assertEquals(2, evsA.size)
                assertEquals(1L, evsA[0].dseq)
                assertEquals(2L, evsA[1].dseq)

                // Ativar modo multi em A para escrita bidirecional
                syncA.enqueueSyncEvent(listOf(opMode("multi")))
                syncA.publishOutbox()
                syncA.pullV2()

                // B adota a barreira primária e se apresenta
                syncB.reconcile()
                assertEquals("multi", storeB.syncState().mode)
                syncB.enqueueSyncEvent(listOf(opHello("DeviceB")))
                syncB.publishOutbox()
                syncB.pullV2()

                // Escritas concorrentes em A e B
                val folderA = hexId(0xA01)
                val folderB = hexId(0xB01)
                syncA.enqueueSyncEvent(listOf(opMkdir(folderA, null, "Pasta A")))
                syncB.enqueueSyncEvent(listOf(opMkdir(folderB, null, "Pasta B")))
                syncA.publishOutbox()
                syncB.publishOutbox()

                syncA.pullV2()
                syncB.pullV2()

                val hashA = storeA.genesisFromDb().stateHash()
                val hashB = storeB.genesisFromDb().stateHash()
                assertEquals(hashA, hashB)
                assertEquals(setOf(folderA, folderB), storeA.list(null).map { it.id }.toSet())
                assertEquals(setOf(folderA, folderB), storeB.list(null).map { it.id }.toSet())

                // pullV2 repetível/idempotente (A2)
                assertEquals(0, syncA.pullV2())
                assertEquals(hashA, storeA.genesisFromDb().stateHash())
            }
        }
    }

    @Test
    fun lostResponseMarksSendUnconfirmedBlocksNextDseqAndRecoversWithoutDuplicate(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val clock = AtomicLong(1_700_000_000_000_000_000L)
        val (store, sync) = openService(tempDir.resolve("lost.db"), transport, clock)

        store.use {
            sync.migrateToSyncV2(label = "DeviceA")
            val sendsBefore = transport.sendCallCount

            val folder1 = hexId(0x111)
            val folder2 = hexId(0x222)
            sync.enqueueSyncEvent(listOf(opMkdir(folder1, null, "Primeiro")))
            sync.enqueueSyncEvent(listOf(opMkdir(folder2, null, "Segundo")))

            // Simula resposta perdida após o servidor já ter publicado o primeiro evento
            transport.failNextSendAfterPublish = VaultError("network", "timeout após publicação")
            val sendErr = assertThrows(VaultError::class.java) { sync.publishOutbox() }
            assertEquals("send_unconfirmed", sendErr.code)
            assertEquals(sendsBefore + 1, transport.sendCallCount)
            assertEquals("uncertain", store.outboxEntries().first { it.dseq == 3L }.state)
            assertEquals("pending", store.outboxEntries().first { it.dseq == 4L }.state)

            // Rede ainda indisponível no find -> continua bloqueando dseq=4 sem reenviar dseq=3
            transport.failNextFindWithNetwork = VaultError("network", "sem conexão")
            val retryErr = assertThrows(VaultError::class.java) { sync.publishOutbox() }
            assertEquals("send_unconfirmed", retryErr.code)
            assertEquals(sendsBefore + 1, transport.sendCallCount)

            // Rede volta: find(VG1) encontra dseq=3 já publicado (ZERO reenvio) e publica dseq=4
            val published = sync.publishOutbox()
            assertEquals(2, published)
            assertEquals(sendsBefore + 2, transport.sendCallCount) // apenas 1 envio novo (para dseq=4)
            assertTrue(store.outboxEntries().all { it.state == "confirmed" })

            sync.pullV2()
            assertEquals(setOf(folder1, folder2), store.list(null).map { it.id }.toSet())
        }
    }

    @Test
    fun concurrentSetContentCreatesDeterministicConflictCopy(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val clock = AtomicLong(1_700_000_000_000_000_000L)
        val (storeA, syncA) = openService(tempDir.resolve("ca.db"), transport, clock)
        val (storeB, syncB) = openService(tempDir.resolve("cb.db"), transport, clock)

        storeA.use {
            storeB.use {
                syncA.migrateToSyncV2(label = "A")
                syncA.enqueueSyncEvent(listOf(opMode("multi")))
                val fileId = hexId(0xF001)
                val baseManifest = makeManifest(fileId, "nota.txt", 10L, hexSha('1'), 500L)
                val putEntry = syncA.enqueueSyncEvent(listOf(opPutFile(fileId, null, "nota.txt", baseManifest)))
                syncA.publishOutbox()
                syncA.pullV2()

                syncB.pullV2()
                syncB.enqueueSyncEvent(listOf(opHello("B")))
                syncB.publishOutbox()
                syncB.pullV2()

                // Ambos partem do mesmo content_rev = putEntry.opId e editam offline
                val manifestA = makeManifest(fileId, "nota.txt", 20L, hexSha('2'), 501L)
                val manifestB = makeManifest(fileId, "nota.txt", 30L, hexSha('3'), 502L)
                syncA.enqueueSyncEvent(listOf(opSetContent(fileId, putEntry.opId, manifestA)))
                syncB.enqueueSyncEvent(listOf(opSetContent(fileId, putEntry.opId, manifestB)))
                syncA.publishOutbox()
                syncB.publishOutbox()

                syncA.pullV2()
                syncB.pullV2()

                assertEquals(storeA.genesisFromDb().stateHash(), storeB.genesisFromDb().stateHash())
                val files = storeA.list(null)
                assertEquals(2, files.size)
                assertTrue(files.any { it.name == "nota.txt" })
                assertTrue(files.any { it.name.contains("(conflito ${storeB.deviceId().substring(0, 6)})") })
                assertTrue(storeA.syncConflicts().any { it.code == "content_conflict" })
            }
        }
    }

    @Test
    fun checkpointV2IsAdoptedAndEventsAfterHorizonAreReapplied(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val clock = AtomicLong(1_700_000_000_000_000_000L)
        val (storeA, syncA) = openService(tempDir.resolve("ckpt_a.db"), transport, clock)

        val f1 = hexId(0xE01)
        val f2 = hexId(0xE02)
        val ckptUpto: Long
        val expectedHash: String

        storeA.use {
            syncA.migrateToSyncV2(label = "A")
            syncA.enqueueSyncEvent(listOf(opMkdir(f1, null, "Antes Checkpoint")))
            syncA.publishOutbox()
            syncA.pullV2()

            // Antes de T_settle deve falhar com unstable_horizon
            val earlyErr = assertThrows(VaultError::class.java) { syncA.publishCheckpointV2() }
            assertEquals("unstable_horizon", earlyErr.code)

            // Avança relógio além de T_settle e confirma estabilidade em novo pullV2
            clock.addAndGet(settleNs + 1L)
            syncA.pullV2()
            ckptUpto = storeA.syncState().stableHorizonMessageId
            assertTrue(ckptUpto > storeA.syncState().fenceMessageId!!)

            val ckptRef = syncA.publishCheckpointV2()
            assertTrue(ckptRef.messageId > 0L)
            assertEquals(ckptUpto, storeA.latestCheckpoint()!!.upto)

            // Evento posterior ao checkpoint (message_id > H)
            syncA.enqueueSyncEvent(listOf(opMkdir(f2, null, "Depois Checkpoint")))
            syncA.publishOutbox()
            syncA.pullV2()
            expectedHash = storeA.genesisFromDb().stateHash()
        }

        // Cliente B novo adota o checkpoint e reaplica o evento posterior > H
        val (storeB, syncB) = openService(tempDir.resolve("ckpt_b.db"), transport, clock)
        storeB.use {
            syncB.pullV2()
            assertEquals(ckptUpto, storeB.latestCheckpoint()!!.upto)
            assertEquals(setOf(f1, f2), storeB.list(null).map { it.id }.toSet())
            assertEquals(expectedHash, storeB.genesisFromDb().stateHash())
        }
    }

    @Test
    fun detectsForkOnPreviousDseqAfterCatalogReopen(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val clock = AtomicLong(1_700_000_000_000_000_000L)
        val dbPath = tempDir.resolve("reopen.db")

        val deviceA: String
        val op1: String
        val fenceMsg: Long
        run {
            val (store, sync) = openService(dbPath, transport, clock)
            store.use {
                val summary = sync.migrateToSyncV2(label = "A")
                deviceA = summary.deviceId
                fenceMsg = summary.fenceMessageId!!
                op1 = store.syncEvents().first { it.dseq == 1L }.opId
                sync.enqueueSyncEvent(listOf(opMkdir(hexId(0xAA01), null, "Normal")))
                sync.publishOutbox()
                sync.pullV2()
            }
        }

        // Injeta evento forjado reutilizando dseq=2 com op_id diferente (fork)
        val forkOpId = hexId(0x9999)
        val forkEvent = SyncEvent(
            v = 2,
            t = "ev",
            ns = namespace,
            opId = forkOpId,
            device = deviceA,
            dseq = 2L,
            dprev = op1,
            base = fenceMsg,
            at = clock.incrementAndGet(),
            ops = listOf(opMkdir(hexId(0xAA02), null, "Forked")),
        )
        val (rawFork, capFork) = encodeEvent(forkEvent, chatId = chatId)
        transport.injectRawDocument(capFork, rawFork)

        // Reabre o SQLite do zero e executa pullV2 incremental: deve preservar histórico e detectar device_fork
        val (reopened, syncReopened) = openService(dbPath, transport, clock)
        reopened.use {
            syncReopened.pullV2()
            val dev = reopened.syncDevices().first { it.device == deviceA }
            assertEquals("forked", dev.status)
            assertTrue(reopened.syncConflicts().any { it.code == "device_fork" })
            assertTrue(reopened.syncQuarantine().any { it.reason == "device_fork" })
            assertTrue(reopened.list(null).none { it.name == "Forked" })
        }
    }
}
