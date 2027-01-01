package com.vaultgram.core

import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows

class SyncEngineEdgeCasesTest {
    private val ns = "edge-v2"
    private val chatId = -100123456L
    private val devA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    private val devB = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    private fun id(n: Int): String = "%032x".format(n)

    private fun sha(ch: Char): String = ch.toString().repeat(64)

    private fun makeEvent(
        msgId: Long,
        opId: String,
        device: String,
        dseq: Long,
        dprev: String,
        base: Long,
        at: Long,
        ops: List<JsonObject>,
    ): RawConfirmedEvent {
        val ev = SyncEvent(
            v = 2,
            t = "ev",
            ns = ns,
            opId = opId,
            device = device,
            dseq = dseq,
            dprev = dprev,
            base = base,
            at = at,
            ops = ops,
        )
        val (bytes, caption) = encodeEvent(ev, chatId = chatId)
        return RawConfirmedEvent(msgId, caption, bytes)
    }

    private fun bootstrapMulti(): List<RawConfirmedEvent> = listOf(
        makeEvent(11L, id(1), devA, 1L, "", 10L, 100L, listOf(JsonObject(mapOf("op" to JsonString("hello"), "label" to JsonString("A"))))),
        makeEvent(12L, id(2), devA, 2L, id(1), 11L, 101L, listOf(JsonObject(mapOf("op" to JsonString("writer"), "device" to JsonString(devA))))),
        makeEvent(13L, id(3), devA, 3L, id(2), 12L, 102L, listOf(JsonObject(mapOf("op" to JsonString("mode"), "value" to JsonString("multi"))))),
    )

    private fun simpleManifest(nodeId: String, size: Long, digest: String, msgId: Long): JsonObject = JsonObject(
        mapOf(
            "v" to JsonInt(1L),
            "type" to JsonString("file"),
            "id" to JsonString(nodeId),
            "size" to JsonInt(size),
            "sha256" to JsonString(digest),
            "volume_size" to JsonInt(MAX_VOLUME),
            "volumes" to JsonArray(
                listOf(
                    JsonObject(
                        mapOf(
                            "i" to JsonInt(0L),
                            "size" to JsonInt(size),
                            "sha256" to JsonString(digest),
                            "chat" to JsonInt(chatId),
                            "msg" to JsonInt(msgId),
                            "uid" to JsonString("uid-$msgId"),
                        ),
                    ),
                ),
            ),
        ),
    )

    @Test
    fun `canonical json rejects invalid utf8, isolated surrogates, controls, leading zeros and deep nesting`() {
        val badUtf8 = byteArrayOf('{'.code.toByte(), '"'.code.toByte(), 0xC3.toByte(), 0x28.toByte(), '"'.code.toByte(), ':'.code.toByte(), '1'.code.toByte(), '}'.code.toByte())
        assertEquals("integrity", assertThrows<VaultError> { CanonicalJson.decode(badUtf8) }.code)
        assertEquals("integrity", assertThrows<VaultError> { CanonicalJson.decode("{\"a\":\"\\uD800\"}") }.code)
        assertEquals("integrity", assertThrows<VaultError> { CanonicalJson.decode("{\"a\":\"\\uDC00\"}") }.code)
        assertEquals("integrity", assertThrows<VaultError> { CanonicalJson.decode("{\"a\":\"\u0007\"}") }.code)
        assertEquals("integrity", assertThrows<VaultError> { CanonicalJson.decode("{\"a\":01}") }.code)
        assertEquals("integrity", assertThrows<VaultError> { CanonicalJson.decode("{\"a\":NaN}") }.code)
        assertEquals("integrity", assertThrows<VaultError> { CanonicalJson.decode("{\"a\":Infinity}") }.code)

        val validPair = CanonicalJson.decode("{\"a\":\"\\uD83D\\uDE00\"}")
        assertEquals("😀", validPair.requireString("a"))

        val deep = "{".repeat(140) + "}".repeat(140)
        assertEquals("integrity", assertThrows<VaultError> { CanonicalJson.decode(deep) }.code)
    }

    @Test
    fun `device_fork, device_gap, unknown_device and namespace isolation`() {
        val events = bootstrapMulti().toMutableList()
        // unknown_device: dseq != 1
        events += makeEvent(14L, id(10), devB, 2L, id(9), 10L, 103L, listOf(JsonObject(mapOf("op" to JsonString("ack")))))
        // device_gap on devA: dseq=5 skipping 4
        events += makeEvent(15L, id(5), devA, 5L, id(4), 13L, 104L, listOf(JsonObject(mapOf("op" to JsonString("ack")))))
        // foreign namespace event must be completely ignored
        val foreignEv = SyncEvent(2, "ev", "other-ns", id(99), devB, 1L, "", 10L, 105L, listOf(JsonObject(mapOf("op" to JsonString("hello"), "label" to JsonString("Foreign")))))
        val (fBytes, fCap) = encodeEvent(foreignEv, chatId = chatId)
        events += RawConfirmedEvent(16L, fCap, fBytes)

        val stateGap = foldEvents(events, namespace = ns, chatId = chatId, fenceMessageId = 10L)
        assertEquals(listOf("unknown_device", "device_gap"), stateGap.quarantine.map { it.reason })
        assertEquals("quarantined", stateGap.devices.getValue(devA).status)
        assertEquals(15L, stateGap.lastFoldedMessageId)

        val forkEvents = bootstrapMulti().toMutableList()
        // device_fork: reuse dseq=3 with different op_id
        forkEvents += makeEvent(14L, id(30), devA, 3L, id(2), 12L, 104L, listOf(JsonObject(mapOf("op" to JsonString("ack")))))
        val stateFork = foldEvents(forkEvents, namespace = ns, chatId = chatId, fenceMessageId = 10L)
        assertEquals("forked", stateFork.devices.getValue(devA).status)
        assertTrue(stateFork.conflicts.any { it.code == "device_fork" })
        assertTrue(stateFork.quarantine.any { it.reason == "device_fork" })
    }

    @Test
    fun `unsupported_op sets readOnlyReason and quarantines event`() {
        val events = bootstrapMulti().toMutableList()
        val rawBody = """{"at":105,"base":13,"device":"$devA","dprev":"${id(3)}","dseq":4,"ns":"$ns","op_id":"${id(40)}","ops":[{"op":"future_op"}],"t":"ev","v":2}"""
        val rawBytes = rawBody.toByteArray(Charsets.UTF_8)
        val cap = eventCaption(ns, id(40), sha256Hex(rawBytes))
        events += RawConfirmedEvent(14L, cap, rawBytes)

        val state = foldEvents(events, namespace = ns, chatId = chatId, fenceMessageId = 10L)
        assertEquals("unsupported_op", state.readOnlyReason)
        assertEquals(listOf("unsupported_op"), state.quarantine.map { it.reason })
    }

    @Test
    fun `id_collision, record_hash conflict, set_content on tombstone and purge rules`() {
        val folderId = id(0x100)
        val childId = id(0x101)
        val fileId = id(0x102)
        val importedId = id(0x103)
        val importKey = computeImportKey(chatId, 200L, "uid-tg")
        val importedManifest = JsonObject(
            mapOf(
                "v" to JsonInt(1L),
                "type" to JsonString("file"),
                "storage" to JsonString("telegram"),
                "id" to JsonString(importedId),
                "size" to JsonInt(50L),
                "sha256" to JsonNull,
                "volume_size" to JsonInt(MAX_VOLUME),
                "import_key" to JsonString(importKey),
                "import_ns" to JsonString(ns),
                "telegram_date" to JsonInt(1767225600L),
                "volumes" to JsonArray(
                    listOf(
                        JsonObject(
                            mapOf(
                                "i" to JsonInt(0L),
                                "size" to JsonInt(50L),
                                "sha256" to JsonNull,
                                "chat" to JsonInt(chatId),
                                "msg" to JsonInt(201L),
                                "uid" to JsonString("uid-tg"),
                            ),
                        ),
                    ),
                ),
            ),
        )

        val events = bootstrapMulti().toMutableList()
        // Create folder, child, file, imported file, and trigger id_collision
        events += makeEvent(
            14L, id(4), devA, 4L, id(3), 13L, 200L,
            listOf(
                JsonObject(mapOf("op" to JsonString("mkdir"), "node" to JsonString(folderId), "parent" to JsonNull, "name" to JsonString("Dir"))),
                JsonObject(mapOf("op" to JsonString("mkdir"), "node" to JsonString(childId), "parent" to JsonString(folderId), "name" to JsonString("Sub"))),
                JsonObject(mapOf("op" to JsonString("mkdir"), "node" to JsonString(folderId), "parent" to JsonNull, "name" to JsonString("DirDup"))),
                JsonObject(
                    mapOf(
                        "op" to JsonString("put_file"),
                        "node" to JsonString(fileId),
                        "parent" to JsonNull,
                        "name" to JsonString("Doc.txt"),
                        "mime" to JsonString("text/plain"),
                        "manifest" to simpleManifest(fileId, 10L, sha('1'), 300L),
                        "integrity" to JsonString("known"),
                        "telegram_message_at" to JsonNull,
                    ),
                ),
                JsonObject(
                    mapOf(
                        "op" to JsonString("put_file"),
                        "node" to JsonString(importedId),
                        "parent" to JsonNull,
                        "name" to JsonString("Imp.bin"),
                        "mime" to JsonNull,
                        "manifest" to importedManifest,
                        "integrity" to JsonString("unknown"),
                        "telegram_message_at" to JsonNull,
                    ),
                ),
            ),
        )
        // record_hash first succeeds, second conflicts
        events += makeEvent(
            15L, id(5), devA, 5L, id(4), 14L, 201L,
            listOf(
                JsonObject(mapOf("op" to JsonString("record_hash"), "node" to JsonString(importedId), "expect" to JsonString(id(4)), "sha256" to JsonString(sha('a')))),
                JsonObject(mapOf("op" to JsonString("record_hash"), "node" to JsonString(importedId), "expect" to JsonString(id(4)), "sha256" to JsonString(sha('b')))),
            ),
        )
        // purge without trash fails (not_trashed)
        events += makeEvent(
            16L, id(6), devA, 6L, id(5), 15L, 202L,
            listOf(JsonObject(mapOf("op" to JsonString("purge"), "nodes" to JsonArray(listOf(JsonString(fileId))), "expect" to JsonObject(mapOf(fileId to JsonString(id(4))))))),
        )
        // trash folder (not child), purge only folder fails (open_descendant)
        events += makeEvent(
            17L, id(7), devA, 7L, id(6), 16L, 203L,
            listOf(
                JsonObject(mapOf("op" to JsonString("trash"), "node" to JsonString(folderId))),
                JsonObject(mapOf("op" to JsonString("trash"), "node" to JsonString(fileId))),
            ),
        )
        events += makeEvent(
            18L, id(8), devA, 8L, id(7), 17L, 204L,
            listOf(JsonObject(mapOf("op" to JsonString("purge"), "nodes" to JsonArray(listOf(JsonString(folderId))), "expect" to JsonObject(mapOf(folderId to JsonString(id(7))))))),
        )
        // purge trashed file succeeds, then set_content on tombstone creates conflict copy
        events += makeEvent(
            19L, id(9), devA, 9L, id(8), 18L, 205L,
            listOf(JsonObject(mapOf("op" to JsonString("purge"), "nodes" to JsonArray(listOf(JsonString(fileId))), "expect" to JsonObject(mapOf(fileId to JsonString(id(7))))))),
        )
        events += makeEvent(
            20L, id(10), devA, 10L, id(9), 19L, 206L,
            listOf(
                JsonObject(
                    mapOf(
                        "op" to JsonString("set_content"),
                        "node" to JsonString(fileId),
                        "expect" to JsonString(id(4)),
                        "manifest" to simpleManifest(fileId, 20L, sha('2'), 301L),
                    ),
                ),
            ),
        )

        val state = foldEvents(events, namespace = ns, chatId = chatId, fenceMessageId = 10L)
        assertNull(state.readOnlyReason)
        assertTrue(state.nodes.containsKey(deriveCollisionId(id(4), 2)))
        assertEquals("recorded", state.nodes.getValue(importedId).integrity)
        assertEquals(sha('a'), state.nodes.getValue(importedId).sha256)
        assertTrue(state.tombstones.containsKey(fileId))
        val conflictCopyId = deriveConflictId(id(10), 0)
        assertTrue(state.nodes.containsKey(conflictCopyId))
        assertEquals(listOf("id_collision", "hash_conflict", "purge_stale", "purge_stale", "content_conflict"), state.conflicts.map { it.code })
    }

    @Test
    fun `projectWithOutbox applies pending entries without mutating canonical state`() {
        val canonical = foldEvents(bootstrapMulti(), namespace = ns, chatId = chatId, fenceMessageId = 10L)
        val canonicalHashBefore = canonical.stateHash()

        val pendingNodeId = id(0x500)
        val pendingEv = SyncEvent(
            v = 2,
            t = "ev",
            ns = ns,
            opId = id(0x501),
            device = devA,
            dseq = 4L,
            dprev = id(3),
            base = 13L,
            at = 300L,
            ops = listOf(JsonObject(mapOf("op" to JsonString("mkdir"), "node" to JsonString(pendingNodeId), "parent" to JsonNull, "name" to JsonString("Pending")))),
        )
        val (bytes, caption) = encodeEvent(pendingEv, chatId = chatId)
        val outbox = listOf(
            OutboxEntry(
                dseq = 4L,
                opId = id(0x501),
                body = String(bytes, Charsets.UTF_8),
                caption = caption,
                state = "pending",
                messageId = null,
                createdAtNs = 300L,
            ),
        )

        val speculative = projectWithOutbox(canonical, outbox, namespace = ns, chatId = chatId, fenceMessageId = 10L)
        assertEquals(canonicalHashBefore, canonical.stateHash())
        assertTrue(canonical.nodes.isEmpty())
        assertEquals("Pending", speculative.nodes.getValue(pendingNodeId).name)
    }
}
