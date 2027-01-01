package com.vaultgram.core

import java.nio.file.Files
import java.nio.file.Path
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test

class SyncV2GoldenVectorsTest {
    private fun loadVectors(): JsonObject {
        val path = Path.of("../../tests/fixtures/sync_v2_golden_vectors.json")
        val root = CanonicalJson.decode(Files.readAllBytes(path))
        assertEquals(1L, root.requireLong("version"))
        return root
    }

    @Test
    fun `canonical_json, names, derived_ids, state_hash and captions match sync_v2 golden vectors`() {
        val vectors = loadVectors()

        val cj = vectors.requireObject("canonical_json")
        val encoded = CanonicalJson.encode(cj.requireObject("input"))
        assertEquals(cj.requireString("encoded"), encoded)
        assertEquals(cj.requireString("sha256"), sha256Hex(encoded.toByteArray(Charsets.UTF_8)))
        assertEquals(cj.requireObject("input"), CanonicalJson.decode(encoded.toByteArray(Charsets.UTF_8)))

        val nameKeys = vectors.requireArray("name_keys").elements
        assertEquals(5, nameKeys.size)
        for (elem in nameKeys) {
            val item = elem as JsonObject
            assertEquals(item.requireString("expected"), nameKey(item.requireString("input")))
        }

        val splits = vectors.requireArray("split_name").elements
        assertEquals(4, splits.size)
        for (elem in splits) {
            val item = elem as JsonObject
            val (stem, ext) = splitName(item.requireString("input"))
            val expected = item.requireArray("expected").elements.map { (it as JsonString).value }
            assertEquals(expected, listOf(stem, ext))
        }

        val collisions = vectors.requireArray("collision_names").elements
        assertEquals(3, collisions.size)
        for (elem in collisions) {
            val item = elem as JsonObject
            val got = collisionCandidateName(item.requireString("name"), item.requireLong("k").toInt())
            assertEquals(item.requireString("expected"), got)
            assertTrue(codePointLength(got) <= MAX_NAME_CODEPOINTS)
        }

        val conflictNames = vectors.requireArray("conflict_copy_names").elements
        assertEquals(2, conflictNames.size)
        for (elem in conflictNames) {
            val item = elem as JsonObject
            val got = conflictCopyName(item.requireString("name"), item.requireString("device"))
            assertEquals(item.requireString("expected"), got)
            assertTrue(codePointLength(got) <= MAX_NAME_CODEPOINTS)
        }

        val derivedIds = vectors.requireArray("derived_ids").elements
        assertEquals(4, derivedIds.size)
        for (elem in derivedIds) {
            val item = elem as JsonObject
            assertEquals(
                item.requireString("expected"),
                derive(
                    tag = item.requireString("tag"),
                    opId = item.requireString("op_id"),
                    k = item.requireLong("k").toInt(),
                ),
            )
        }

        val sh = vectors.requireObject("state_hash")
        val stateJson = sh.requireObject("state")
        val expectedStateHash = sh.requireString("expected_sha256")
        assertEquals(expectedStateHash, computeStateHash(stateJson))
        assertEquals(expectedStateHash, foldStateFromCanonicalJson(stateJson).stateHash())

        val caps = vectors.requireObject("captions")

        val ev = caps.requireObject("event")
        val evDecoded = decodeEvent(ev.requireString("body"), caption = ev.requireString("caption"), expectedNs = "desktop-v1")
        assertEquals(2, evDecoded.v)
        val (evBytes, evCap) = encodeEvent(evDecoded)
        assertEquals(ev.requireString("body"), String(evBytes, Charsets.UTF_8))
        assertEquals(ev.requireString("caption"), evCap)

        val ckpt = caps.requireObject("checkpoint")
        val ckptDecoded = decodeCheckpoint(
            ckpt.requireString("body"),
            caption = ckpt.requireString("caption"),
            expectedNs = "desktop-v1",
        )
        assertEquals(expectedStateHash, ckptDecoded.stateHash)
        assertEquals(expectedStateHash, foldStateFromCheckpoint(ckptDecoded).stateHash())
        val (ckptBytes, ckptCap) = encodeCheckpoint(ckptDecoded)
        assertEquals(ckpt.requireString("body"), String(ckptBytes, Charsets.UTF_8))
        assertEquals(ckpt.requireString("caption"), ckptCap)

        val fence = caps.requireObject("fence")
        val fenceDecoded = decodeFence(
            fence.requireString("body"),
            caption = fence.requireString("caption"),
            expectedNs = fence.requireString("ns"),
        )
        assertEquals(2, fenceDecoded.v)
        val (fenceBytes, fenceCap) = encodeFence(fenceDecoded, fence.requireString("ns"))
        assertEquals(fence.requireString("body"), String(fenceBytes, Charsets.UTF_8))
        assertEquals(fence.requireString("caption"), fenceCap)
    }
}
