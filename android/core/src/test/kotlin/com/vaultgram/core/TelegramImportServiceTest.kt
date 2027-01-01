package com.vaultgram.core

import com.vaultgram.core.db.JdbcVaultSqlDatabase
import com.vaultgram.core.transport.InMemoryVaultTransport
import com.vaultgram.core.transport.MessageRef
import com.vaultgram.core.transport.TelegramDocument
import com.vaultgram.core.transport.TelegramSource
import org.junit.jupiter.api.Assertions.assertArrayEquals
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Files
import java.nio.file.Path
import java.util.concurrent.atomic.AtomicLong

class TelegramImportServiceTest {
    private val namespace = "import-ns"
    private val destChatId = -1007778889990L
    private val sourceChatId = -100445566L

    private fun openStack(
        dbPath: Path,
        transport: InMemoryVaultTransport,
        workDir: Path,
        chatId: Long = destChatId,
        ns: String = namespace,
    ): Triple<CatalogStore, TelegramImportService, TransferService> {
        val cfg = VaultSyncConfig(chatId = chatId, namespace = ns, environment = "simulation")
        val store = CatalogStore(JdbcVaultSqlDatabase.open(dbPath), identity = cfg.identity)
        val clock = AtomicLong(1_700_000_000_000_000_000L)
        val remote = RemoteSyncService(store, transport, cfg, clockNs = { clock.get() })
        val importer = TelegramImportService(store, remote)
        val transfers = TransferService(
            catalog = store,
            remote = remote,
            importService = importer,
            config = TransferConfig(volumeSize = 200_000L, concurrency = 1, attempts = 5, queueMode = "smart"),
            workDir = workDir,
        )
        return Triple(store, importer, transfers)
    }

    @Test
    fun paginatedSearchAndRejectsRestrictedMissingSizeAndLegacyPoc(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(destChatId)
        transport.pageLimit = 2
        transport.registerImportSource(TelegramSource(sourceChatId, "Origem"), "@origem")
        transport.registerImportSource(TelegramSource(-100999L, "Restrita", protectedContent = true), "@restrita")

        val d1 = transport.addImportDocument(sourceChatId, "doc1.txt", "um".toByteArray())
        val d2 = transport.addImportDocument(sourceChatId, "doc2.txt", "dois".toByteArray())
        val d3 = transport.addImportDocument(sourceChatId, "doc3.txt", "tres".toByteArray())
        val noSize = transport.addImportDocument(sourceChatId, "sem_tamanho.bin", ByteArray(10), sizeOverride = null)
        val protectedDoc = transport.addImportDocument(sourceChatId, "protegido.bin", ByteArray(10), protectedContent = true)
        val pocLegacy = transport.addImportDocument(
            sourceChatId,
            "legacy.json",
            "{\"v\":0}".toByteArray(),
            caption = "VG0 {\"v\":0,\"t\":\"manifest\"}",
        )
        val vgVolume = transport.addImportDocument(
            sourceChatId,
            "part0.vol",
            ByteArray(10),
            caption = volumeCaption("a".repeat(32), 0, 1, "b".repeat(64)),
        )

        val (store, importer, _) = openStack(tempDir.resolve("reject.sqlite"), transport, tempDir.resolve("work"))
        store.use {
            assertEquals(sourceChatId, importer.resolveImportSource("@origem").chatId)
            val restrictedErr = assertThrows(VaultError::class.java) { importer.resolveImportSource("@restrita") }
            assertEquals("import_protected", restrictedErr.code)

            val page1 = importer.listImportDocuments(sourceChatId, query = "doc", cursor = 0L)
            assertEquals(2, page1.documents.size)
            assertNotNull(page1.nextCursor)
            val page2 = importer.listImportDocuments(sourceChatId, query = "doc", cursor = page1.nextCursor!!)
            assertEquals(1, page2.documents.size)
            assertNull(page2.nextCursor)
            assertEquals(setOf(d1.ref, d2.ref, d3.ref), (page1.documents + page2.documents).map { it.ref }.toSet())

            assertEquals("import_size", assertThrows(VaultError::class.java) {
                importer.enqueue(sourceChatId, listOf(noSize))
            }.code)
            assertEquals("import_protected", assertThrows(VaultError::class.java) {
                importer.enqueue(sourceChatId, listOf(protectedDoc))
            }.code)
            assertEquals("import_protocol", assertThrows(VaultError::class.java) {
                importer.enqueue(sourceChatId, listOf(pocLegacy))
            }.code)
            assertEquals("import_protocol", assertThrows(VaultError::class.java) {
                importer.enqueue(sourceChatId, listOf(vgVolume))
            }.code)
            assertEquals("import_source", assertThrows(VaultError::class.java) {
                importer.enqueue(sourceChatId + 1L, listOf(d1))
            }.code)
        }
    }

    @Test
    fun singleDocumentImportCopiesRemotelyRecordsHashOnFirstReadAndVerifiesNext(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(destChatId)
        transport.registerImportSource(TelegramSource(sourceChatId, "Origem"))
        val payload = "conteúdo avulso importado sem reupload".toByteArray()
        val first = transport.addImportDocument(sourceChatId, "a.001", payload)
        val second = transport.addImportDocument(sourceChatId, "a.002", "outro".toByteArray())

        val (store, _, transfers) = openStack(tempDir.resolve("single.sqlite"), transport, tempDir.resolve("work"))
        store.use {
            val folder = store.mkdirLocal("Destino")
            val jobs = transfers.enqueueTelegramImport(sourceChatId, listOf(first, second, first), folder)
            assertEquals(2, jobs.size)
            transfers.runReady()
            assertTrue(jobs.all { transfers.status(it).state == "done" })
            assertEquals(2, transport.copyCallCount)
            assertEquals(0, transport.sourcePayloadReadCount)
            assertTrue(transport.uploadedFileNames.all { it.endsWith(".json") })

            val node = store.list(folder).first { it.name == "a.001" }
            assertEquals("unknown", node.integrity)
            assertNull(node.sha256)
            assertEquals(123L, node.telegramMessageAt)

            // Limpa origem para provar independência após cópia
            transport.clearImportOrigin(sourceChatId)
            val dl1 = tempDir.resolve("dl1.bin")
            val downId1 = transfers.enqueueDownload(node.id, dl1)
            transfers.runReady()
            assertEquals("done", transfers.status(downId1).state)
            assertArrayEquals(payload, Files.readAllBytes(dl1))
            assertEquals("recorded", store.get(node.id).integrity)
            assertEquals(sha256Hex(payload), store.get(node.id).sha256)
            assertEquals(FileFacts(1, false), store.fileFacts(node.id))

            val dl2 = tempDir.resolve("dl2.bin")
            val downId2 = transfers.enqueueDownload(node.id, dl2)
            transfers.runReady()
            assertEquals("done", transfers.status(downId2).state)
            assertEquals(FileFacts(1, true), store.fileFacts(node.id))

            // Cópia corrompida falha com integrity
            val copiedMsgId = store.getManifest(node.id)!!.requireArray("volumes").elements[0]
                .let { (it as JsonObject).requireLong("msg") }
            transport.corruptDocumentBytes(copiedMsgId, ByteArray(payload.size) { 0x42 })
            val dlBad = tempDir.resolve("dl_bad.bin")
            val badId = transfers.enqueueDownload(node.id, dlBad)
            transfers.runReady()
            assertEquals("integrity", transfers.status(badId).error)
            assertTrue(!Files.exists(dlBad))
        }
    }

    @Test
    fun copyRejectsMismatchedUniqueIdOrSameRefAndReconcilesLostResponse(@TempDir tempDir: Path) {
        val transport = InMemoryVaultTransport(destChatId)
        transport.registerImportSource(TelegramSource(sourceChatId, "Origem"))
        val doc = transport.addImportDocument(sourceChatId, "check.bin", "abc123".toByteArray())

        val (store, importer, transfers) = openStack(tempDir.resolve("uid.sqlite"), transport, tempDir.resolve("work"))
        store.use {
            val volTampered = JsonObject(
                mapOf(
                    "caption" to JsonString(doc.caption),
                    "chat" to JsonInt(doc.ref.chatId),
                    "msg" to JsonInt(doc.ref.messageId),
                    "size" to JsonInt(doc.size!!),
                    "uid" to JsonString(doc.ref.uniqueId),
                ),
            )
            transport.corruptNextCopyUniqueId = true
            val uidErr = assertThrows(VaultError::class.java) {
                importer.copyVolume(volTampered, copyCaption(namespace, "1".repeat(32), 0, "2".repeat(64)))
            }
            assertEquals("remote_identity", uidErr.code)

            val docSame = transport.addImportDocument(sourceChatId, "same.bin", "xyz789".toByteArray())
            val volSame = JsonObject(
                mapOf(
                    "caption" to JsonString(docSame.caption),
                    "chat" to JsonInt(docSame.ref.chatId),
                    "msg" to JsonInt(docSame.ref.messageId),
                    "size" to JsonInt(docSame.size!!),
                    "uid" to JsonString(docSame.ref.uniqueId),
                ),
            )
            transport.returnSameRefOnCopy = true
            val sameRefErr = assertThrows(VaultError::class.java) {
                importer.copyVolume(volSame, copyCaption(namespace, "3".repeat(32), 0, "4".repeat(64)))
            }
            assertEquals("remote_identity", sameRefErr.code)

            // Pela fila persistente, falha após beforePublish preserva send_unconfirmed sem reenvio cego
            val docQueued = transport.addImportDocument(sourceChatId, "queued_bad.bin", "qdata".toByteArray())
            val (job1) = transfers.enqueueTelegramImport(sourceChatId, listOf(docQueued))
            transport.corruptNextCopyUniqueId = true
            transfers.runReady()
            assertEquals("send_unconfirmed", transfers.status(job1).error)
        }

        val transport2 = InMemoryVaultTransport(destChatId)
        transport2.registerImportSource(TelegramSource(sourceChatId, "Origem"))
        val doc2 = transport2.addImportDocument(sourceChatId, "lost.bin", "lost_data".toByteArray())
        transport2.failNextCopyAfterPublish = VaultError("network", "resposta perdida")
        transport2.hideCopiesOnFind = true
        val db2 = tempDir.resolve("lost.sqlite")

        val (store2a, _, transfers2a) = openStack(db2, transport2, tempDir.resolve("w2a"))
        val lostJob: Long
        store2a.use {
            lostJob = transfers2a.enqueueTelegramImport(sourceChatId, listOf(doc2)).single()
            transfers2a.runReady()
            assertEquals("send_unconfirmed", transfers2a.status(lostJob).error)
            assertEquals(1, transport2.copyCallCount)
        }

        val (store2b, _, transfers2b) = openStack(db2, transport2, tempDir.resolve("w2b"))
        store2b.use {
            assertEquals(listOf(lostJob), transfers2b.enqueueTelegramImport(sourceChatId, listOf(doc2)))
            transport2.hideCopiesOnFind = false
            transport2.clearImportOrigin(sourceChatId)
            transfers2b.command(lostJob, "queued")
            transfers2b.runReady()
            assertEquals("done", transfers2b.status(lostJob).state)
            assertEquals(1, transport2.copyCallCount)
        }
    }

    @Test
    fun importsMultivolumeManifestV1PreservingHashesAndRejectsCorruptManifest(@TempDir tempDir: Path) {
        val originTransport = InMemoryVaultTransport(sourceChatId)
        val sourceFile = tempDir.resolve("orig_multi.bin")
        val originalBytes = ByteArray(430_000) { i -> ((i * 17 + 3) and 0xFF).toByte() }
        Files.write(sourceFile, originalBytes)

        // Produz conjunto VaultGram v1 no canal de origem
        val (origStore, _, origTransfers) = openStack(
            dbPath = tempDir.resolve("orig.sqlite"),
            transport = originTransport,
            workDir = tempDir.resolve("orig_work"),
            chatId = sourceChatId,
            ns = "origem-ns",
        )
        val manifestNodeId: String
        val expectedSha: String
        origStore.use {
            val upId = origTransfers.enqueueUpload(sourceFile)
            origTransfers.runReady()
            val node = origStore.get(origTransfers.status(upId).nodeId)
            manifestNodeId = node.id
            expectedSha = node.sha256!!
        }

        val importTransport = InMemoryVaultTransport(destChatId)
        importTransport.registerImportSource(TelegramSource(sourceChatId, "OrigemVG"))
        var manifestEntry: TelegramDocument? = null
        for (doc in originTransport.listDocuments()) {
            val bytes = originTransport.downloadBytes(doc.ref, doc.caption)
            val added = importTransport.addImportDocument(
                chatId = sourceChatId,
                name = if (doc.caption.contains("\"t\":\"manifest\"")) "manifest.json" else "vol.bin",
                data = bytes,
                caption = doc.caption,
                mime = "application/json",
                messageId = doc.ref.messageId,
                uniqueIdOverride = doc.ref.uniqueId,
            )
            if (doc.caption.contains("\"t\":\"manifest\"")) {
                manifestEntry = added
            }
        }
        assertNotNull(manifestEntry)

        // Manifesto corrompido não copia nenhum volume
        val badManifestCap = manifestCaption(namespace, "b".repeat(32), "a".repeat(64))
        val badEntry = importTransport.addImportDocument(
            chatId = sourceChatId,
            name = "bad_manifest.json",
            data = "{\"v\":1}".toByteArray(),
            caption = badManifestCap,
            mime = "application/json",
        )

        val (store, _, transfers) = openStack(tempDir.resolve("dest.sqlite"), importTransport, tempDir.resolve("dest_work"))
        store.use {
            val badJob = transfers.enqueueTelegramImport(sourceChatId, listOf(badEntry)).single()
            transfers.runReady()
            assertEquals("integrity", transfers.status(badJob).error)
            assertEquals(0, importTransport.copyCallCount)

            val folder = store.mkdirLocal("Importados")
            val goodJob = transfers.enqueueTelegramImport(sourceChatId, listOf(manifestEntry!!), folder).single()
            transfers.runReady()
            assertEquals("done", transfers.status(goodJob).state)

            val imported = store.list(folder).single()
            assertEquals("orig_multi.bin", imported.name)
            assertEquals(expectedSha, imported.sha256)
            assertEquals("known", imported.integrity)
            assertEquals(3, importTransport.copyCallCount)
            assertEquals(0, importTransport.sourcePayloadReadCount)
            assertTrue(imported.id != manifestNodeId)

            importTransport.clearImportOrigin(sourceChatId)
            val restoredPath = tempDir.resolve("restored_multi.bin")
            val dlId = transfers.enqueueDownload(imported.id, restoredPath)
            transfers.runReady()
            assertEquals("done", transfers.status(dlId).state)
            assertArrayEquals(originalBytes, Files.readAllBytes(restoredPath))
        }
    }
}

private operator fun <T> List<T>.component1(): T = this[0]
