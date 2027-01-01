package com.vaultgram.core

import com.vaultgram.core.db.JdbcVaultSqlDatabase
import com.vaultgram.core.db.SqlConstraintException
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Path

class CatalogStoreTest {
    private val namespace = "test-ns"
    private val chatId = -1001234567890L
    private val deviceA = "11111111111111111111111111111111"
    private val deviceB = "22222222222222222222222222222222"

    private fun hexId(n: Int): String = "%032x".format(n)
    private fun hexSha(ch: Char): String = ch.toString().repeat(64)

    private fun buildEvent(
        opId: String,
        device: String,
        dseq: Long,
        dprev: String,
        base: Long,
        at: Long,
        ops: List<JsonObject>,
    ): Pair<String, String> {
        val obj = JsonObject(
            mapOf(
                "v" to JsonInt(2L),
                "t" to JsonString("ev"),
                "ns" to JsonString(namespace),
                "op_id" to JsonString(opId),
                "device" to JsonString(device),
                "dseq" to JsonInt(dseq),
                "dprev" to JsonString(dprev),
                "base" to JsonInt(base),
                "at" to JsonInt(at),
                "ops" to JsonArray(ops),
            ),
        )
        val body = CanonicalJson.encode(obj)
        val digest = sha256Hex(body.toByteArray(Charsets.UTF_8))
        val caption = eventCaption(namespace, opId, digest)
        return caption to body
    }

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
                            "uid" to JsonString("uid_$nodeId"),
                        ),
                    ),
                ),
            ),
        ),
    )

    private fun opHello(label: String): JsonObject = JsonObject(
        mapOf("op" to JsonString("hello"), "label" to JsonString(label)),
    )

    private fun opMkdir(nodeId: String, parentId: String?, name: String): JsonObject = JsonObject(
        mapOf(
            "op" to JsonString("mkdir"),
            "node" to JsonString(nodeId),
            "parent" to (parentId?.let(::JsonString) ?: JsonNull),
            "name" to JsonString(name),
        ),
    )

    private fun opPutFile(
        nodeId: String,
        parentId: String?,
        name: String,
        mime: String?,
        manifest: JsonObject,
        integrity: String = "known",
    ): JsonObject = JsonObject(
        mapOf(
            "op" to JsonString("put_file"),
            "node" to JsonString(nodeId),
            "parent" to (parentId?.let(::JsonString) ?: JsonNull),
            "name" to JsonString(name),
            "mime" to (mime?.let(::JsonString) ?: JsonNull),
            "manifest" to manifest,
            "integrity" to JsonString(integrity),
            "telegram_message_at" to JsonNull,
        ),
    )

    private fun opRename(nodeId: String, name: String): JsonObject = JsonObject(
        mapOf("op" to JsonString("rename"), "node" to JsonString(nodeId), "name" to JsonString(name)),
    )

    private fun opFavorite(nodeId: String, value: Boolean): JsonObject = JsonObject(
        mapOf("op" to JsonString("favorite"), "node" to JsonString(nodeId), "value" to JsonBool(value)),
    )

    private fun opOpen(nodeId: String): JsonObject = JsonObject(
        mapOf("op" to JsonString("open"), "node" to JsonString(nodeId)),
    )

    private fun opTrash(nodeId: String): JsonObject = JsonObject(
        mapOf("op" to JsonString("trash"), "node" to JsonString(nodeId)),
    )

    private fun opPurge(nodes: List<String>, expect: Map<String, String>): JsonObject = JsonObject(
        mapOf(
            "op" to JsonString("purge"),
            "nodes" to JsonArray(nodes.map(::JsonString)),
            "expect" to JsonObject(expect.mapValues { JsonString(it.value) }),
        ),
    )

    @Test
    fun initializesSchemaV13WithWalForeignKeysAndIdentity(@TempDir tempDir: Path) {
        val dbPath = tempDir.resolve("vault.db")
        val identity = StorageIdentity(environment = "test", chatId = chatId, namespace = namespace)
        val firstDeviceId: String

        CatalogStore(JdbcVaultSqlDatabase.open(dbPath), identity = identity).use { store ->
            val userVersion = store.db.queryOne("PRAGMA user_version") { it.getInt(0) }
            val journalMode = store.db.queryOne("PRAGMA journal_mode") { it.getString(0)?.lowercase() }
            val foreignKeys = store.db.queryOne("PRAGMA foreign_keys") { it.getInt(0) }
            val synchronous = store.db.queryOne("PRAGMA synchronous") { it.getInt(0) }

            assertEquals(CATALOG_SCHEMA_VERSION, userVersion)
            assertEquals("wal", journalMode)
            assertEquals(1, foreignKeys)
            assertEquals(2, synchronous) // FULL = 2

            firstDeviceId = store.deviceId()
            assertTrue(isId(firstDeviceId))
            val summary = store.syncState()
            assertEquals(firstDeviceId, summary.deviceId)
            assertEquals("single", summary.mode)
            assertEquals(0L, summary.dseq)
            assertEquals("", summary.lastLocalOpId)
        }

        // Reabrir com mesma identidade preserva device_id
        CatalogStore(JdbcVaultSqlDatabase.open(dbPath), identity = identity).use { reopened ->
            assertEquals(firstDeviceId, reopened.deviceId())
        }

        // Reabrir com identidade divergente falha
        val wrongIdentity = StorageIdentity(environment = "test", chatId = -1009999999999L, namespace = namespace)
        val err = assertThrows(VaultError::class.java) {
            CatalogStore(JdbcVaultSqlDatabase.open(dbPath), identity = wrongIdentity).close()
        }
        assertEquals("config", err.code)
    }

    @Test
    fun queriesFts5AccentsPartialRenameAndViews(@TempDir tempDir: Path) {
        CatalogStore(JdbcVaultSqlDatabase.open(tempDir.resolve("catalog.db"))).use { store ->
            val folderId = hexId(0xA1)
            val file1Id = hexId(0xB1)
            val file2Id = hexId(0xB2)
            val trashedId = hexId(0xB3)
            val uploadingId = hexId(0xB4)
            val childUnderTrashId = hexId(0xB5)
            val trashedFolderId = hexId(0xA2)

            val t0 = 1_700_000_000_000_000_000L
            val op1 = hexId(1)
            val op2 = hexId(2)
            val op3 = hexId(3)
            val op4 = hexId(4)
            val op5 = hexId(5)

            val (c1, b1) = buildEvent(op1, deviceA, 1L, "", 1L, t0, listOf(opHello("notebook")))
            val (c2, b2) = buildEvent(
                op2,
                deviceA,
                2L,
                op1,
                1L,
                t0 + 10,
                listOf(
                    opMkdir(folderId, null, "Relatórios"),
                    opMkdir(trashedFolderId, null, "Antigos"),
                    opPutFile(file1Id, folderId, "Orçamento_Ação_2027.pdf", "application/pdf", makeManifest(file1Id, "Orçamento_Ação_2027.pdf", 1024L, hexSha('a'), 500L)),
                    opPutFile(file2Id, folderId, "Resumo Executivo.txt", "text/plain", makeManifest(file2Id, "Resumo Executivo.txt", 200L, hexSha('b'), 501L)),
                    opPutFile(trashedId, null, "Orçamento Descartado.pdf", "application/pdf", makeManifest(trashedId, "Orçamento Descartado.pdf", 50L, hexSha('c'), 502L)),
                    opPutFile(childUnderTrashId, trashedFolderId, "Orçamento Oculto.pdf", "application/pdf", makeManifest(childUnderTrashId, "Orçamento Oculto.pdf", 75L, hexSha('d'), 503L)),
                ),
            )
            val (c3, b3) = buildEvent(
                op3,
                deviceA,
                3L,
                op2,
                2L,
                t0 + 20,
                listOf(
                    opFavorite(file1Id, true),
                    opOpen(file2Id),
                    opTrash(trashedId),
                    opTrash(trashedFolderId),
                ),
            )

            val genesis = emptyGenesis(mode = "single", writer = deviceA)
            val (canonical1, _) = store.foldAndMaterialize(
                events = listOf(
                    RawConfirmedEvent(10L, c1, b1),
                    RawConfirmedEvent(11L, c2, b2),
                    RawConfirmedEvent(12L, c3, b3),
                ),
                namespace = namespace,
                chatId = chatId,
                fenceMessageId = 1L,
                genesis = genesis,
            )

            // Inserir nó uploading diretamente (não deve aparecer em list/search/favorites/recents)
            store.db.execute(
                "INSERT INTO node(id, parent_id, kind, name, name_key, size, state, favorite, created_at, modified_at) " +
                    "VALUES(?, ?, 'file', 'Orçamento Upload.bin', ?, 10, 'uploading', 0, ?, ?)",
                listOf(uploadingId, folderId, nameKey("Orçamento Upload.bin"), t0, t0),
            )

            // Listagem por pasta: pastas antes de arquivos, exclui uploading e lixeira
            val rootItems = store.list(null)
            assertEquals(listOf(folderId), rootItems.map { it.id })
            val folderItems = store.list(folderId)
            assertEquals(listOf(file1Id, file2Id), folderItems.map { it.id })

            // Busca FTS5: acentos e prefixo parcial, exclui lixeira/filhos de lixeira/uploading
            assertEquals(listOf(file1Id), store.search("Orçam").map { it.id })
            assertEquals(listOf(file1Id), store.search("Ação").map { it.id })
            assertEquals(listOf(file2Id), store.search("Resum Exec").map { it.id })
            assertTrue(store.search("   ").isEmpty())

            // Favoritos, recentes e lixeira
            assertEquals(listOf(file1Id), store.favorites().map { it.id })
            assertEquals(listOf(file2Id), store.recents().map { it.id })
            assertEquals(setOf(trashedId, trashedFolderId), store.trash().map { it.id }.toSet())

            // Rename atualiza FTS5
            val (c4, b4) = buildEvent(op4, deviceA, 4L, op3, 12L, t0 + 30, listOf(opRename(file1Id, "Planejamento Anual.pdf")))
            val (canonical2, _) = store.foldAndMaterialize(
                events = listOf(RawConfirmedEvent(13L, c4, b4)),
                namespace = namespace,
                chatId = chatId,
                fenceMessageId = 1L,
                genesis = canonical1,
            )
            assertTrue(store.search("Orçam").isEmpty())
            assertEquals(listOf(file1Id), store.search("Planejam").map { it.id })

            // Retenção de lixeira (30 dias UTC): pasta em t0+20, filho descartado depois em t0+40 conserva prazo próprio
            val (c5, b5) = buildEvent(op5, deviceA, 5L, op4, 13L, t0 + 40, listOf(opTrash(childUnderTrashId)))
            store.foldAndMaterialize(
                events = listOf(RawConfirmedEvent(14L, c5, b5)),
                namespace = namespace,
                chatId = chatId,
                fenceMessageId = 1L,
                genesis = canonical2,
            )
            val atExactFolderExpiry = t0 + 20 + TRASH_RETENTION_NS
            val retention = store.trashRetention(atExactFolderExpiry).associateBy { it.nodeId }
            assertTrue(retention.getValue(trashedFolderId).eligible)
            assertTrue(retention.getValue(trashedId).eligible)
            assertFalse(retention.getValue(childUnderTrashId).eligible)
            assertEquals(20L, retention.getValue(childUnderTrashId).remainingNs)
        }
    }

    @Test
    fun enforcesA4TriggersWithoutCascadeOnPurge(@TempDir tempDir: Path) {
        CatalogStore(JdbcVaultSqlDatabase.open(tempDir.resolve("a4.db"))).use { store ->
            val missingId = hexId(0xFF)
            val fileId = hexId(0xC1)
            val t0 = 1_700_000_000_000_000_000L

            // BEFORE INSERT bloqueia transfer e volume para node_id inexistente
            assertThrows(SqlConstraintException::class.java) {
                store.db.execute(
                    "INSERT INTO transfer(node_id, direction, state, path, volume_size) VALUES(?, 'up', 'queued', '/tmp/x', 1000)",
                    listOf(missingId),
                )
            }
            assertThrows(SqlConstraintException::class.java) {
                store.db.execute(
                    "INSERT INTO volume(node_id, idx, size, sha256) VALUES(?, 0, 100, ?)",
                    listOf(missingId, hexSha('1')),
                )
            }

            // Criar, enviar à lixeira e purgar fileId via SyncEngine
            val op1 = hexId(101)
            val op2 = hexId(102)
            val op3 = hexId(103)
            val op4 = hexId(104)
            val (c1, b1) = buildEvent(op1, deviceA, 1L, "", 1L, t0, listOf(opHello("devA")))
            val (c2, b2) = buildEvent(
                op2, deviceA, 2L, op1, 1L, t0 + 1,
                listOf(opPutFile(fileId, null, "arquivo.bin", null, makeManifest(fileId, "arquivo.bin", 123L, hexSha('e'), 900L))),
            )
            val (c3, b3) = buildEvent(op3, deviceA, 3L, op2, 1L, t0 + 2, listOf(opTrash(fileId)))
            val (canonical1, _) = store.foldAndMaterialize(
                events = listOf(
                    RawConfirmedEvent(10L, c1, b1),
                    RawConfirmedEvent(11L, c2, b2),
                    RawConfirmedEvent(12L, c3, b3),
                ),
                namespace = namespace,
                chatId = chatId,
                fenceMessageId = 1L,
                genesis = emptyGenesis(mode = "single", writer = deviceA),
            )

            // Inserir linhas em transfer e volume para fileId
            store.db.execute(
                "INSERT INTO transfer(node_id, direction, state, path, volume_size) VALUES(?, 'up', 'done', '/tmp/a', 1000)",
                listOf(fileId),
            )
            store.db.execute(
                "INSERT INTO volume(node_id, idx, size, sha256, ref) VALUES(?, 0, 123, ?, 'msg:900')",
                listOf(fileId, hexSha('e')),
            )

            // BEFORE UPDATE bloqueia trocar node_id para inexistente
            assertThrows(SqlConstraintException::class.java) {
                store.db.execute("UPDATE transfer SET node_id = ? WHERE node_id = ?", listOf(missingId, fileId))
            }
            assertThrows(SqlConstraintException::class.java) {
                store.db.execute("UPDATE volume SET node_id = ? WHERE node_id = ?", listOf(missingId, fileId))
            }

            // Purge remove o nó do catálogo e cria tombstone, mas NÃO apaga transfer nem volume (A4)
            val (c4, b4) = buildEvent(
                op4, deviceA, 4L, op3, 12L, t0 + 3,
                listOf(opPurge(listOf(fileId), mapOf(fileId to op3))),
            )
            store.foldAndMaterialize(
                events = listOf(RawConfirmedEvent(13L, c4, b4)),
                namespace = namespace,
                chatId = chatId,
                fenceMessageId = 1L,
                genesis = canonical1,
            )

            assertThrows(VaultError::class.java) { store.get(fileId) }
            assertEquals(1, store.db.queryOne("SELECT COUNT(*) FROM transfer WHERE node_id = ?", listOf(fileId)) { it.getInt(0) })
            assertEquals(1, store.db.queryOne("SELECT COUNT(*) FROM volume WHERE node_id = ?", listOf(fileId)) { it.getInt(0) })
            val tomb = store.syncTombstones()[fileId]
            assertNotNull(tomb)
            assertEquals(13L, tomb!!.msg)
            assertEquals(listOf(JsonInt(900L)), tomb.volumes)
        }
    }

    @Test
    fun persistsOutboxProjectionGenesisStateHashQuarantineAndCheckpoints(@TempDir tempDir: Path) {
        CatalogStore(JdbcVaultSqlDatabase.open(tempDir.resolve("sync.db"))).use { store ->
            val t0 = 1_700_000_000_000_000_000L
            val op1 = hexId(201)
            val op2 = hexId(202)
            val opBad = hexId(203)
            val opOutbox = hexId(204)
            val folderId = hexId(0xD1)
            val specFileId = hexId(0xD2)

            val (c1, b1) = buildEvent(op1, deviceA, 1L, "", 1L, t0, listOf(opHello("devA")))
            val (c2, b2) = buildEvent(op2, deviceA, 2L, op1, 1L, t0 + 1, listOf(opMkdir(folderId, null, "Projetos")))
            // Evento de deviceB não autorizado em mode='single' -> vai para quarentena
            val (cBad, bBad) = buildEvent(opBad, deviceB, 1L, "", 1L, t0 + 2, listOf(opMkdir(hexId(0xD9), null, "Intruso")))

            val (canonical, _) = store.foldAndMaterialize(
                events = listOf(
                    RawConfirmedEvent(10L, c1, b1),
                    RawConfirmedEvent(11L, c2, b2),
                    RawConfirmedEvent(12L, cBad, bBad),
                ),
                namespace = namespace,
                chatId = chatId,
                fenceMessageId = 1L,
                genesis = emptyGenesis(mode = "single", writer = deviceA),
            )

            // genesisFromDb() deve produzir o mesmo stateHash do estado canônico
            val rebuilt = store.genesisFromDb()
            assertEquals(canonical.stateHash(), rebuilt.stateHash())
            assertEquals(1, store.syncDevices().size)
            assertEquals(1, store.syncQuarantine().size)
            assertEquals("unknown_device", store.syncQuarantine()[0].reason)
            assertEquals(3, store.syncEvents().size)

            // Enfileirar operação local na outbox (dseq monotônico)
            val (nextDseq, lastOp) = store.nextLocalDseq()
            assertEquals(1L, nextDseq)
            assertEquals("", lastOp)
            val (cOut, bOut) = buildEvent(
                opOutbox, deviceA, 3L, op2, 12L, t0 + 3,
                listOf(opPutFile(specFileId, folderId, "Rascunho Especulativo.md", "text/markdown", makeManifest(specFileId, "Rascunho Especulativo.md", 42L, hexSha('f'), 700L))),
            )
            val entry = store.enqueueOutbox(opId = opOutbox, body = bOut, caption = cOut, expectedDseq = 1L, createdAtNs = t0 + 3)
            assertEquals(1L, entry.dseq)
            assertEquals("pending", entry.state)
            assertEquals(1L, store.syncState().dseq)
            assertEquals(opOutbox, store.syncState().lastLocalOpId)

            // Aplicar projeção especulativa: nó aparece na pasta e no FTS5 imediatamente
            val speculative = store.applySyncProjection(
                canonical = rebuilt,
                namespace = namespace,
                chatId = chatId,
                fenceMessageId = 1L,
            )
            assertEquals(listOf(specFileId), store.list(folderId).map { it.id })
            assertEquals(listOf(specFileId), store.search("Especulativo").map { it.id })
            // Nós refletem a projeção especulativa; sync_device permanece no estado canônico até confirmação.
            val afterSpec = store.genesisFromDb()
            assertEquals(speculative.nodes.keys, afterSpec.nodes.keys)
            assertEquals(canonical.devices, afterSpec.devices)
            assertEquals(2L, afterSpec.devices.getValue(deviceA).dseq)
            assertEquals(3L, speculative.devices.getValue(deviceA).dseq)

            // Persistência de outbox state update e checkpoint
            store.updateOutboxState(1L, "in_flight", null)
            assertEquals("in_flight", store.outboxEntries("in_flight").single().state)
            store.updateSyncFence(fenceMessageId = 1L, fenceSeq = 1L, genesisHash = canonical.stateHash())
            store.updateStableHorizon(messageId = 11L, atNs = t0 + 1)

            val ckpt = SyncCheckpointRow(
                upto = 11L,
                opId = op2,
                device = deviceA,
                fence = 1L,
                stateHash = canonical.stateHash(),
                stateJson = CanonicalJson.encode(canonical.toCanonicalJson()),
                remoteMessageId = 20L,
            )
            store.saveCheckpoint(ckpt)
            assertEquals(ckpt, store.latestCheckpoint())
            assertEquals(1, store.syncCheckpoints().size)
            assertEquals(1L, store.syncState().fenceMessageId)
            assertEquals(11L, store.syncState().stableHorizonMessageId)
        }
    }

    @Test
    fun rejectsOutboxDuplicateOrWrongDseq(@TempDir tempDir: Path) {
        CatalogStore(JdbcVaultSqlDatabase.open(tempDir.resolve("outbox.db"))).use { store ->
            val op1 = hexId(301)
            val (c1, b1) = buildEvent(op1, deviceA, 1L, "", 1L, 100L, listOf(opHello("devA")))
            store.enqueueOutbox(op1, b1, c1, expectedDseq = 1L, createdAtNs = 100L)

            val dupErr = assertThrows(VaultError::class.java) {
                store.enqueueOutbox(op1, b1, c1, expectedDseq = 2L, createdAtNs = 101L)
            }
            assertEquals("integrity", dupErr.code)

            val seqErr = assertThrows(VaultError::class.java) {
                store.enqueueOutbox(hexId(302), b1, c1, expectedDseq = 99L, createdAtNs = 102L)
            }
            assertEquals("integrity", seqErr.code)
            assertNull(store.latestCheckpoint())
        }
    }
}
