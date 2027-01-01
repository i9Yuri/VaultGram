package com.vaultgram.core

import com.vaultgram.core.db.JdbcVaultSqlDatabase
import com.vaultgram.core.transport.InMemoryVaultTransport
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
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

class TransferServiceTest {
    private val namespace = "transfer-ns"
    private val chatId = -1003334445556L
    private val volumeSize = 200_000L

    private fun makeConfig(): VaultSyncConfig = VaultSyncConfig(
        chatId = chatId,
        namespace = namespace,
        environment = "simulation",
    )

    private fun makeTransferConfig(
        volSize: Long = volumeSize,
        queueMode: String = "smart",
    ): TransferConfig = TransferConfig(
        volumeSize = volSize,
        concurrency = 1,
        attempts = 5,
        queueMode = queueMode,
    )

    private fun writeDeterministicFile(path: Path, size: Int, seed: Byte = 1): Path {
        val data = ByteArray(size) { i -> ((i * 31 + seed) and 0xFF).toByte() }
        Files.write(path, data)
        return path
    }

    private fun openStack(
        dbPath: Path,
        transport: InMemoryVaultTransport,
        workDir: Path,
        transferConfig: TransferConfig = makeTransferConfig(),
        clock: AtomicLong = AtomicLong(1_700_000_000_000_000_000L),
    ): Triple<CatalogStore, RemoteSyncService, TransferService> {
        val cfg = makeConfig()
        val store = CatalogStore(JdbcVaultSqlDatabase.open(dbPath), identity = cfg.identity)
        val remote = RemoteSyncService(
            catalog = store,
            transport = transport,
            config = cfg,
            clockNs = { clock.get() },
        )
        val importer = TelegramImportService(store, remote)
        val transfers = TransferService(
            catalog = store,
            remote = remote,
            importService = importer,
            config = transferConfig,
            workDir = workDir,
        )
        return Triple(store, remote, transfers)
    }

    @Test
    fun multivolumeUploadAndDownloadStreamVerifySha256(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val source = writeDeterministicFile(tempDir.resolve("video.bin"), 450_123, seed = 7)
        val expectedBytes = Files.readAllBytes(source)
        val expectedSha = sha256Hex(expectedBytes)

        val (store, _, transfers) = openStack(
            dbPath = tempDir.resolve("db.sqlite"),
            transport = transport,
            workDir = tempDir.resolve("work"),
        )
        store.use {
            val upId = transfers.enqueueUpload(source)
            transfers.runReady()
            val upStatus = transfers.status(upId)
            assertEquals("done", upStatus.state)
            assertEquals(3L, upStatus.volumesDone)
            assertEquals(3, upStatus.totalVolumes)
            assertEquals(expectedBytes.size.toLong(), upStatus.bytesDone)

            val node = store.get(upStatus.nodeId)
            assertEquals("ready", node.state)
            assertEquals(expectedSha, node.sha256)

            val dest = tempDir.resolve("video_restored.bin")
            val downId = transfers.enqueueDownload(node.id, dest)
            transfers.runReady()
            val downStatus = transfers.status(downId)
            assertEquals("done", downStatus.state)
            assertEquals(3L, downStatus.volumesDone)
            assertArrayEquals(expectedBytes, Files.readAllBytes(dest))
            assertTrue(store.fileFacts(node.id).verifiedDownload)
            assertEquals(3, store.fileFacts(node.id).volumeCount)
        }
    }

    @Test
    fun uploadResumeSkipsConfirmedVolumeAndReconcilesLostResponseWithoutDuplicate(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val source = writeDeterministicFile(tempDir.resolve("resume.bin"), 420_000, seed = 13)
        val expectedBytes = Files.readAllBytes(source)
        val dbPath = tempDir.resolve("resume.sqlite")
        val workDir = tempDir.resolve("work")

        // Envia vol 0 com sucesso; perde resposta do vol 1 após publicação
        var volSent = 0
        transport.onBeforeSend = { fileName, _ ->
            if (fileName.endsWith(".vol")) {
                volSent++
                if (volSent == 2) {
                    transport.failNextSendAfterPublish = VaultError("network", "timeout após publicação")
                }
            }
        }

        val (store1, _, transfers1) = openStack(dbPath, transport, workDir)
        val upId: Long
        val nodeId: String
        store1.use {
            upId = transfers1.enqueueUpload(source)
            transfers1.runReady()
            val st = transfers1.status(upId)
            nodeId = st.nodeId
            assertEquals("retry", st.state)
            assertEquals("send_unconfirmed", st.error)
            assertEquals(1L, st.volumesDone) // volume 0 confirmado
        }

        val sendsBeforeResume = transport.sendCallCount
        // Reabre o banco: find(VG1) confirma vol 1 já publicado (ZERO reenvio de vol 0 e vol 1)
        transport.onBeforeSend = null
        val (store2, _, transfers2) = openStack(dbPath, transport, workDir)
        store2.use {
            transfers2.command(upId, "queued")
            transfers2.runReady()
            val st = transfers2.status(upId)
            assertEquals("done", st.state)
            assertEquals(3L, st.volumesDone)

            // Apenas vol 2 + manifesto devem ter sido enviados na retomada
            val newVolUploads = transport.uploadedFileNames.drop(sendsBeforeResume).filter { it.endsWith(".vol") }
            assertEquals(listOf("000002.vol"), newVolUploads)

            val dest = tempDir.resolve("resumed.bin")
            val downId = transfers2.enqueueDownload(nodeId, dest)
            transfers2.runReady()
            assertEquals("done", transfers2.status(downId).state)
            assertArrayEquals(expectedBytes, Files.readAllBytes(dest))
        }
    }

    @Test
    fun downloadResumeRecoversFromCorruptedPartialCheckpoint(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val source = writeDeterministicFile(tempDir.resolve("big.bin"), 410_000, seed = 21)
        val expectedBytes = Files.readAllBytes(source)

        val (store, _, transfers) = openStack(
            dbPath = tempDir.resolve("dl.sqlite"),
            transport = transport,
            workDir = tempDir.resolve("work"),
        )
        store.use {
            val upId = transfers.enqueueUpload(source)
            transfers.runReady()
            val nodeId = transfers.status(upId).nodeId

            val dest = tempDir.resolve("out.bin")
            val downId = transfers.enqueueDownload(nodeId, dest)
            // Pausa cooperativa após volume 0 ou corrompe estágio com checkpoint=1
            val stageName = ".vaultgram-$namespace-$nodeId-$downId.part"
            val stageFile = tempDir.resolve(stageName)
            Files.write(stageFile, ByteArray(200_000) { 0x55 })
            store.db.execute(
                "UPDATE transfer SET checkpoint = 1, bytes_done = 200000, download_stage = ? WHERE id = ?",
                listOf(stageName, downId),
            )

            transfers.runReady()
            assertEquals("done", transfers.status(downId).state)
            assertArrayEquals(expectedBytes, Files.readAllBytes(dest))
            assertFalse(Files.exists(stageFile))
        }
    }

    @Test
    fun smartQueueRunsSmallFileBeforeLargeAndSupportsFifoAndAntiStarvation(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val largeFile = writeDeterministicFile(tempDir.resolve("large.bin"), 600_000, seed = 1)
        val smallFile = writeDeterministicFile(tempDir.resolve("small.bin"), 10_000, seed = 2)

        val (storeSmart, _, transfersSmart) = openStack(
            dbPath = tempDir.resolve("smart.sqlite"),
            transport = transport,
            workDir = tempDir.resolve("work_smart"),
        )
        storeSmart.use {
            val largeId = transfersSmart.enqueueUpload(largeFile)
            val smallId = transfersSmart.enqueueUpload(smallFile)
            val order = ArrayList<String>()
            transport.onBeforeSend = { fileName, caption ->
                if (caption.contains("\"t\":\"manifest\"")) {
                    order.add(fileName)
                }
            }
            transfersSmart.runReady()
            val largeNode = transfersSmart.status(largeId).nodeId
            val smallNode = transfersSmart.status(smallId).nodeId
            assertEquals(listOf("manifest.$smallNode.json", "manifest.$largeNode.json"), order)
        }

        val transportFifo = InMemoryVaultTransport(chatId)
        val (storeFifo, _, transfersFifo) = openStack(
            dbPath = tempDir.resolve("fifo.sqlite"),
            transport = transportFifo,
            workDir = tempDir.resolve("work_fifo"),
            transferConfig = makeTransferConfig(queueMode = "fifo"),
        )
        storeFifo.use {
            val largeId = transfersFifo.enqueueUpload(largeFile)
            val smallId = transfersFifo.enqueueUpload(smallFile)
            val order = ArrayList<String>()
            transportFifo.onBeforeSend = { fileName, caption ->
                if (caption.contains("\"t\":\"manifest\"")) {
                    order.add(fileName)
                }
            }
            transfersFifo.runReady()
            val largeNode = transfersFifo.status(largeId).nodeId
            val smallNode = transfersFifo.status(smallId).nodeId
            assertEquals(listOf("manifest.$largeNode.json", "manifest.$smallNode.json"), order)
        }
    }

    @Test
    fun cooperativePreemptionAutoPausesLargeUploadAndAntiStarvationPromotes(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val largeFile = writeDeterministicFile(tempDir.resolve("huge.bin"), 650_000, seed = 3)
        val smallFile = writeDeterministicFile(tempDir.resolve("tiny.bin"), 5_000, seed = 4)

        val (store, _, transfers) = openStack(
            dbPath = tempDir.resolve("preempt.sqlite"),
            transport = transport,
            workDir = tempDir.resolve("work"),
        )
        store.use {
            val largeId = transfers.enqueueUpload(largeFile)
            val injected = AtomicBoolean(false)
            val eventsOrder = ArrayList<String>()
            transport.onSendComplete = { doc ->
                if (injected.compareAndSet(false, true)) {
                    // Após enviar vol 0 de large, injeta arquivo pequeno -> deve preemptar large
                    transfers.enqueueUpload(smallFile)
                }
                if (doc.caption.contains("\"t\":\"manifest\"")) {
                    eventsOrder.add(doc.caption)
                }
            }
            transfers.runReady()
            assertEquals("done", transfers.status(largeId).state)
            assertEquals(2, eventsOrder.size)
            val largeNode = transfers.status(largeId).nodeId
            assertFalse(eventsOrder[0].contains(largeNode))
            assertTrue(eventsOrder[1].contains(largeNode))

            // Anti-inanição: defer_count >= MAX_DEFERRALS promove item maior à frente de menor (> fastLimit para determinismo)
            val mediumFile = writeDeterministicFile(tempDir.resolve("medium.bin"), 250_000, seed = 8)
            val promotedLarge = transfers.enqueueUpload(largeFile, name = "large2.bin")
            val newerMedium = transfers.enqueueUpload(mediumFile, name = "medium2.bin")
            store.db.execute("UPDATE transfer SET defer_count = ? WHERE id = ?", listOf(MAX_DEFERRALS, promotedLarge))
            val startedNodes = java.util.Collections.synchronizedList(ArrayList<String>())
            val promotedNodeId = transfers.status(promotedLarge).nodeId
            val mediumNodeId = transfers.status(newerMedium).nodeId
            transport.onSendComplete = null
            transport.onBeforeSend = { _, caption ->
                val node = parseCaption(caption)?.getStringOrNull("u")
                if (node != null && node !in startedNodes) {
                    startedNodes.add(node)
                }
            }
            transfers.runReady()
            assertEquals(promotedNodeId, startedNodes[0])
            assertTrue(mediumNodeId in startedNodes)
        }
    }

    @Test
    fun pausePrioritizeAndCancelBehaveSafely(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val fileA = writeDeterministicFile(tempDir.resolve("a.bin"), 20_000, seed = 5)
        val fileB = writeDeterministicFile(tempDir.resolve("b.bin"), 20_000, seed = 6)

        val (store, _, transfers) = openStack(
            dbPath = tempDir.resolve("ctrl.sqlite"),
            transport = transport,
            workDir = tempDir.resolve("work"),
        )
        store.use {
            val idA = transfers.enqueueUpload(fileA)
            val idB = transfers.enqueueUpload(fileB)
            transfers.command(idA, "paused")
            assertEquals("paused", transfers.status(idA).state)
            assertEquals("user", transfers.status(idA).pauseReason)

            transfers.prioritize(idB)
            assertTrue(transfers.status(idB).priority > 0)

            transfers.command(idA, "cancelled")
            assertEquals("cancelled", transfers.status(idA).state)
            assertNotNull(store.get(transfers.status(idA).nodeId).trashedAt)

            transfers.runReady()
            assertEquals("done", transfers.status(idB).state)
        }
    }

    @Test
    fun reconcileRemoteRemovedPausesTransferPreservesVolumeIntegrityAndAllowsSafeCancel(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val source = writeDeterministicFile(tempDir.resolve("rm.bin"), 410_000, seed = 9)
        val (store, _, transfers) = openStack(
            dbPath = tempDir.resolve("rm.sqlite"),
            transport = transport,
            workDir = tempDir.resolve("work"),
        )
        store.use {
            val tid = transfers.enqueueUpload(source)
            val nodeId = transfers.status(tid).nodeId
            // Insere volume confirmado e simula tombstone remoto apagando apenas node (A4 sem CASCADE)
            store.db.execute(
                "INSERT INTO volume(node_id, idx, size, sha256, ref) VALUES(?, 0, 200000, ?, ?)",
                listOf(
                    nodeId,
                    "a".repeat(64),
                    CanonicalJson.encode(
                        JsonObject(
                            mapOf(
                                "chat_id" to JsonInt(chatId),
                                "message_id" to JsonInt(50L),
                                "unique_id" to JsonString("u50"),
                            ),
                        ),
                    ),
                ),
            )
            store.db.execute("DELETE FROM node WHERE id = ?", listOf(nodeId))

            val affected = transfers.reconcileRemoteRemoved()
            assertEquals(listOf(tid), affected)

            val st = transfers.status(tid)
            assertEquals("paused", st.state)
            assertEquals("remote_removed", st.pauseReason)
            assertEquals("remote_removed", st.error)
            assertEquals("remote_removed", st.stage)

            // Retomar deve ser rejeitado
            val resumeErr = assertThrows(VaultError::class.java) { transfers.command(tid, "queued") }
            assertEquals("remote_removed", resumeErr.code)

            // Integridade A4: registro de volume preservado
            val volCount = store.db.queryOne("SELECT COUNT(*) FROM volume WHERE node_id = ?", listOf(nodeId)) {
                it.getInt(0)
            }
            assertEquals(1, volCount)

            // Cancelamento seguro permitido
            transfers.command(tid, "cancelled")
            assertEquals("cancelled", transfers.status(tid).state)
            assertEquals(1, store.db.queryOne("SELECT COUNT(*) FROM volume WHERE node_id = ?", listOf(nodeId)) { it.getInt(0) })
        }
    }

    @Test
    fun uploadUnderSyncV2EnqueuesPutFileAndConvergesOnDeviceB(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(chatId)
        val clock = AtomicLong(1_700_000_000_000_000_000L)
        val source = writeDeterministicFile(tempDir.resolve("sync_file.bin"), 250_000, seed = 42)
        val expectedBytes = Files.readAllBytes(source)

        val (storeA, remoteA, transfersA) = openStack(
            dbPath = tempDir.resolve("a.sqlite"),
            transport = transport,
            workDir = tempDir.resolve("work_a"),
            clock = clock,
        )
        val (storeB, remoteB, _) = openStack(
            dbPath = tempDir.resolve("b.sqlite"),
            transport = transport,
            workDir = tempDir.resolve("work_b"),
            clock = clock,
        )

        storeA.use {
            storeB.use {
                remoteA.migrateToSyncV2(label = "PhoneA")
                val tid = transfersA.enqueueUpload(source)
                transfersA.runReady()
                assertEquals("done", transfersA.status(tid).state)

                // Bug S20 evitado: put_file foi enfileirado atomicamente na outbox
                val outboxOps = storeA.outboxEntries().map { CanonicalJson.decode(it.body) }
                assertTrue(outboxOps.any { ev ->
                    ev.requireArray("ops").elements.any { op ->
                        (op as JsonObject).getStringOrNull("op") == "put_file"
                    }
                })

                remoteA.publishOutbox()
                remoteA.pullV2()
                remoteB.reconcile()

                assertEquals(storeA.genesisFromDb().stateHash(), storeB.genesisFromDb().stateHash())
                val nodeB = storeB.list(null).single()
                assertEquals("sync_file.bin", nodeB.name)
                assertEquals(sha256Hex(expectedBytes), nodeB.sha256)
                assertEquals("known", nodeB.integrity)
                assertNull(storeB.syncState().readOnlyReason)
            }
        }
    }
}
