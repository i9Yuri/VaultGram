package com.vaultgram.core

import com.vaultgram.core.db.JdbcVaultSqlDatabase
import com.vaultgram.core.transport.InMemoryVaultTransport
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Path

class OrphanGuardTest {
    private val namespace = "orphan-ns"
    private val chatId = -1005556667778L

    private fun hexId(n: Int): String = "%032x".format(n)
    private fun hexSha(ch: Char): String = ch.toString().repeat(64)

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
                            "uid" to JsonString("uid_$msgId"),
                        ),
                    ),
                ),
            ),
        ),
    )

    private fun opPutFile(nodeId: String, name: String, manifest: JsonObject): JsonObject =
        JsonObject(
            mapOf(
                "op" to JsonString("put_file"),
                "node" to JsonString(nodeId),
                "parent" to JsonNull,
                "name" to JsonString(name),
                "mime" to JsonString("application/octet-stream"),
                "manifest" to manifest,
                "integrity" to JsonString("known"),
                "telegram_message_at" to JsonNull,
            ),
        )

    @Test
    fun recognizesEvAndCkptPublicationMarkersWithoutInvalidReference(@TempDir tempDir: Path) {
        val cfg = VaultSyncConfig(chatId = chatId, namespace = namespace, environment = "simulation")
        CatalogStore(JdbcVaultSqlDatabase.open(tempDir.resolve("a11.db")), identity = cfg.identity).use { store ->
            val evOpId = hexId(10)
            val ckptOpId = hexId(11)
            val evCap = eventCaption(namespace, evOpId, hexSha('a'))
            val ckptCap = checkpointCaption(namespace, 5L, ckptOpId, hexSha('b'))

            // Marcadores send: confirmados para ev e ckpt (A11)
            store.db.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?)",
                listOf(
                    "send:$evCap",
                    CanonicalJson.encode(
                        JsonObject(
                            mapOf(
                                "chat_id" to JsonInt(chatId),
                                "message_id" to JsonInt(10L),
                                "unique_id" to JsonString("u10"),
                            ),
                        ),
                    ),
                ),
            )
            store.db.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?)",
                listOf(
                    "send:$ckptCap",
                    CanonicalJson.encode(
                        JsonObject(
                            mapOf(
                                "chat_id" to JsonInt(chatId),
                                "message_id" to JsonInt(11L),
                                "unique_id" to JsonString("u11"),
                            ),
                        ),
                    ),
                ),
            )

            val plan = OrphanGuard.planOrphans(store, cfg)
            assertTrue(plan.issues.none { it.code == "invalid_publication_reference" })
            assertTrue(plan.issues.none { it.code == "publication_uncertain" })

            // flight: de ev deve gerar sync_v2_uncertain (não invalid_publication_reference)
            val evPending = eventCaption(namespace, hexId(12), hexSha('c'))
            store.db.execute("INSERT INTO meta(key, value) VALUES(?, ?)", listOf("flight:$evPending", hexId(12)))
            val planWithFlight = OrphanGuard.planOrphans(store, cfg)
            assertTrue(planWithFlight.issues.any { it.code == "sync_v2_uncertain" })
            assertTrue(planWithFlight.issues.none { it.code == "invalid_publication_reference" })
        }
    }

    @Test
    fun protectsAllSyncV2ReferencesAndEnforcesD1ToD7Guards(@TempDir tempDir: Path) {
        val cfg = VaultSyncConfig(chatId = chatId, namespace = namespace, environment = "simulation")
        val transport = InMemoryVaultTransport(chatId)
        CatalogStore(JdbcVaultSqlDatabase.open(tempDir.resolve("guards.db")), identity = cfg.identity).use { store ->
            val sync = RemoteSyncService(store, transport, cfg, settleNs = 1_000_000_000L)
            sync.migrateToSyncV2(label = "GuardDev")

            val liveNode = hexId(0x101)
            val outboxNode = hexId(0x102)
            val quarNode = hexId(0x103)
            val ckptNode = hexId(0x104)
            val eventNode = hexId(0x105)
            val tombNode = hexId(0x106)

            // Nó vivo (msg 501)
            val liveManifest = makeManifest(liveNode, "vivo.bin", 100L, hexSha('1'), 501L)
            store.db.execute(
                "INSERT INTO node(id, parent_id, kind, name, name_key, size, sha256, state, manifest, favorite, created_at, modified_at, integrity) " +
                    "VALUES(?, NULL, 'file', 'vivo.bin', ?, 100, ?, 'ready', ?, 0, 1, 1, 'known')",
                listOf(liveNode, nameKey("vivo.bin"), hexSha('1'), CanonicalJson.encode(liveManifest)),
            )

            // Outbox não confirmada (msg 502)
            val outboxManifest = makeManifest(outboxNode, "outbox.bin", 200L, hexSha('2'), 502L)
            val outboxEv = SyncEvent(
                v = 2, t = "ev", ns = namespace, opId = hexId(0x202), device = store.deviceId(),
                dseq = 3L, dprev = hexId(0x201), base = 1L, at = 10L,
                ops = listOf(opPutFile(outboxNode, "outbox.bin", outboxManifest)),
            )
            val (rawOut, capOut) = encodeEvent(outboxEv, chatId = chatId)
            store.enqueueOutbox(outboxEv.opId, rawOut.toString(Charsets.UTF_8), capOut, expectedDseq = 3L, createdAtNs = 10L)

            // Quarentena (msg 503)
            val quarManifest = makeManifest(quarNode, "quar.bin", 300L, hexSha('3'), 503L)
            val quarBody = CanonicalJson.encode(
                JsonObject(mapOf("ops" to JsonArray(listOf(opPutFile(quarNode, "quar.bin", quarManifest))))),
            )
            store.db.execute(
                "INSERT INTO sync_quarantine(message_id, reason, body, caption, recorded_at_ns) VALUES(99, 'unknown_device', ?, 'VG1 {}', 1)",
                listOf(quarBody),
            )

            // Checkpoint (msg 504)
            val ckptManifest = makeManifest(ckptNode, "ckpt.bin", 400L, hexSha('4'), 504L)
            val ckptState = JsonObject(
                mapOf(
                    "nodes" to JsonArray(
                        listOf(JsonObject(mapOf("id" to JsonString(ckptNode), "kind" to JsonString("file"), "manifest" to ckptManifest))),
                    ),
                ),
            )
            store.saveCheckpoint(
                SyncCheckpointRow(
                    upto = 10L,
                    opId = hexId(0x204),
                    device = store.deviceId(),
                    fence = 1L,
                    stateHash = hexSha('a'),
                    stateJson = CanonicalJson.encode(ckptState),
                ),
            )

            // Evento confirmado (msg 505)
            val evManifest = makeManifest(eventNode, "ev.bin", 500L, hexSha('5'), 505L)
            val evBody = CanonicalJson.encode(
                JsonObject(mapOf("ops" to JsonArray(listOf(opPutFile(eventNode, "ev.bin", evManifest))))),
            )
            store.db.execute(
                "INSERT INTO sync_event(message_id, op_id, device, dseq, dprev, base, at, body, caption, status) " +
                    "VALUES(50, ?, ?, 4, ?, 1, 10, ?, 'VG1 {}', 'applied')",
                listOf(hexId(0x205), store.deviceId(), hexId(0x204), evBody),
            )

            // Tombstone (msg 506)
            store.db.execute(
                "INSERT INTO sync_tombstone(node_id, message_id, parent_id, volumes) VALUES(?, 60, NULL, '[506]')",
                listOf(tombNode),
            )

            // Documento v1 pós-barreira no transporte remoto referenciando msg 507
            val postFenceManifest = makeManifest(hexId(0x107), "v1post.bin", 10L, hexSha('6'), 507L)
            val postFenceBody = CanonicalJson.encodeBytes(
                JsonObject(
                    mapOf(
                        "v" to JsonInt(1L),
                        "nodes" to JsonArray(
                            listOf(
                                JsonObject(
                                    mapOf(
                                        "id" to JsonString(hexId(0x107)),
                                        "kind" to JsonString("file"),
                                        "manifest" to JsonString(CanonicalJson.encode(postFenceManifest)),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )
            transport.injectRawDocument(
                caption = opsCaption(namespace, "99-${hexId(0x999)}", sha256Hex(postFenceBody)),
                data = postFenceBody,
            )

            val plan = OrphanGuard.planOrphans(store, cfg)
            assertEquals(listOf(501L), plan.used.volumes.mapNotNull { it.messageId })
            val recoverableIds = plan.recoverable.volumes.mapNotNull { it.messageId }.toSet()
            assertTrue(setOf(502L, 503L, 504L, 505L).all { it in recoverableIds })
            assertTrue(plan.issues.any { it.code == "sync_v2_gc_disabled" })
            assertTrue(plan.issues.any { it.code == "sync_v2_uncertain" })

            // D1–D7: retenção automática e exclusão física bloqueadas
            assertFalse(OrphanGuard.isAutoRetentionAllowed(store))
            assertTrue(OrphanGuard.isReadOnlyInventoryProfile("test"))
            assertTrue(OrphanGuard.isReadOnlyInventoryProfile("production"))
            assertFalse(OrphanGuard.isReadOnlyInventoryProfile("simulation"))

            val blockers501 = OrphanGuard.evaluateV2GcBlockers(store, cfg, 501L, remote = sync)
            assertTrue("d1_physical_purge_disabled" in blockers501)
            assertTrue("d3_no_confirmed_tombstone" in blockers501)
            assertTrue("d3_unstable_horizon" in blockers501)
            assertTrue("d3_unclean_state" in blockers501)
            assertTrue("d3_volume_referenced" in blockers501)

            val blockers506 = OrphanGuard.evaluateV2GcBlockers(store, cfg, 506L, remote = sync)
            assertTrue("d1_physical_purge_disabled" in blockers506)
            assertTrue("d3_unstable_horizon" in blockers506)
            assertTrue("d3_missing_device_ack" in blockers506)

            val blockers507 = OrphanGuard.evaluateV2GcBlockers(store, cfg, 507L, remote = sync)
            assertTrue("d3_volume_referenced" in blockers507)

            val purgeErr = assertThrows(VaultError::class.java) {
                OrphanGuard.requirePhysicalPurgeAllowed(store, cfg, 501L, remote = sync)
            }
            assertEquals("purge_blocked", purgeErr.code)

            val tdlibCfg = VaultSyncConfig(chatId = chatId, namespace = namespace, environment = "production")
            val tdlibErr = assertThrows(VaultError::class.java) {
                OrphanGuard.requirePhysicalPurgeAllowed(store, tdlibCfg)
            }
            assertEquals("purge_unsupported", tdlibErr.code)
        }
    }
}
