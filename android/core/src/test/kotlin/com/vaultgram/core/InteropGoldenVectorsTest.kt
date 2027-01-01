package com.vaultgram.core

import java.nio.file.Files
import java.nio.file.Path
import java.util.Base64
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows
import org.junit.jupiter.api.io.TempDir

class InteropGoldenVectorsTest {
    private fun loadVectors(): JsonObject {
        val path = Path.of("../../tests/fixtures/interop_core_golden_vectors.json")
        val raw = Files.readAllBytes(path)
        val root = CanonicalJson.decode(raw)
        assertEquals(1L, root.requireLong("version"))
        assertEquals("16.0.0", root.requireString("unicode_version"))
        return root
    }

    @Test
    fun `name_keys valid, invalid and isolated surrogates match golden vectors`() {
        val nk = loadVectors().requireObject("name_keys")

        val valid = nk.requireArray("valid").elements
        assertEquals(16, valid.size)
        for (elem in valid) {
            val item = elem as JsonObject
            val input = item.requireString("input")
            val expected = item.requireString("expected")
            val expectedCodepoints = item.requireLong("expected_codepoints").toInt()
            assertEquals(expected, nameKey(input), "nameKey mismatch for '$input'")
            assertEquals(expectedCodepoints, codePointLength(input), "codePointLength mismatch for '$input'")
        }

        val invalid = nk.requireArray("invalid").elements
        assertEquals(9, invalid.size)
        for (elem in invalid) {
            val bad = (elem as JsonString).value
            val exc = assertThrows<VaultError> { nameKey(bad) }
            assertEquals("invalid_name", exc.code, "expected invalid_name for '$bad'")
        }

        val surrogates = nk.requireArray("invalid_surrogate_codepoints").elements
        assertEquals(3, surrogates.size)
        for (elem in surrogates) {
            val cp = (elem as JsonInt).value.toInt()
            val bad = "a${cp.toChar()}b"
            val exc = assertThrows<VaultError> { nameKey(bad) }
            assertEquals("invalid_name", exc.code)
        }
    }

    @Test
    fun `split_name, collision_names and conflict_copy_names match golden vectors`() {
        val vectors = loadVectors()

        val splits = vectors.requireArray("split_name").elements
        assertEquals(7, splits.size)
        for (elem in splits) {
            val item = elem as JsonObject
            val (stem, ext) = splitName(item.requireString("input"))
            val expected = item.requireArray("expected").elements.map { (it as JsonString).value }
            assertEquals(expected, listOf(stem, ext))
        }

        val collisions = vectors.requireArray("collision_names").elements
        assertEquals(7, collisions.size)
        for (elem in collisions) {
            val item = elem as JsonObject
            val got = collisionCandidateName(item.requireString("name"), item.requireLong("k").toInt())
            assertEquals(item.requireString("expected"), got)
            assertTrue(codePointLength(got) <= MAX_NAME_CODEPOINTS)
        }

        val conflicts = vectors.requireArray("conflict_copy_names").elements
        assertEquals(3, conflicts.size)
        for (elem in conflicts) {
            val item = elem as JsonObject
            val got = conflictCopyName(item.requireString("name"), item.requireString("device"))
            assertEquals(item.requireString("expected"), got)
            assertTrue(codePointLength(got) <= MAX_NAME_CODEPOINTS)
        }
    }

    @Test
    fun `canonical_json valid, invalid_raw and derived_ids match golden vectors`() {
        val vectors = loadVectors()
        val cj = vectors.requireObject("canonical_json")

        val valid = cj.requireArray("valid").elements
        assertEquals(2, valid.size)
        for (elem in valid) {
            val item = elem as JsonObject
            val input = item.requireObject("input")
            val encoded = CanonicalJson.encode(input)
            val expectedEncoded = item.requireString("encoded")
            assertEquals(expectedEncoded, encoded)
            assertEquals(item.requireString("sha256"), sha256Hex(encoded.toByteArray(Charsets.UTF_8)))
            assertEquals(input, CanonicalJson.decode(encoded.toByteArray(Charsets.UTF_8)))
        }

        val invalidRaw = cj.requireArray("invalid_raw").elements
        assertEquals(10, invalidRaw.size)
        for (elem in invalidRaw) {
            val bad = (elem as JsonString).value
            val exc = assertThrows<VaultError> { CanonicalJson.decode(bad) }
            assertEquals("integrity", exc.code, "expected integrity error for: $bad")
        }

        val derived = vectors.requireArray("derived_ids").elements
        assertEquals(9, derived.size)
        for (elem in derived) {
            val item = elem as JsonObject
            val got = derive(
                tag = item.requireString("tag"),
                opId = item.requireString("op_id"),
                k = item.requireLong("k").toInt(),
            )
            assertEquals(item.requireString("expected"), got)
        }
    }

    @Test
    fun `all 9 VG1 caption types match byte for byte including volume insertion order`() {
        val caps = loadVectors().requireObject("captions")

        val vol = caps.requireObject("volume")
        val volCap = volumeCaption(
            uploadUuid = vol.requireString("upload_uuid"),
            index = vol.requireLong("index").toInt(),
            total = vol.requireLong("total").toInt(),
            sha256 = vol.requireString("sha256"),
        )
        assertEquals(vol.requireString("caption"), volCap)
        val parsedVol = parseCaption(volCap)
        assertNotNull(parsedVol)
        assertEquals(listOf("v", "u", "i", "n", "h"), parsedVol!!.fields.keys.toList())

        val cp = caps.requireObject("copy")
        val srcRef = cp.requireObject("source_ref")
        val derivedKey = computeImportKey(
            chatId = srcRef.requireLong("chat_id"),
            messageId = srcRef.requireLong("message_id"),
            uniqueId = srcRef.requireString("unique_id"),
        )
        assertEquals(cp.requireString("import_key"), derivedKey)
        assertEquals(
            cp.requireString("caption"),
            copyCaption(
                namespace = cp.requireString("namespace"),
                nodeId = cp.requireString("node_id"),
                index = cp.requireLong("index").toInt(),
                importKey = derivedKey,
            ),
        )

        val man = caps.requireObject("manifest")
        val manSha = sha256Hex(man.requireString("body").toByteArray(Charsets.UTF_8))
        assertEquals(man.requireString("sha256"), manSha)
        assertEquals(
            man.requireString("caption"),
            manifestCaption(man.requireString("namespace"), man.requireString("node_id"), manSha),
        )

        val metaKinds = listOf(
            "ops_v1" to "ops",
            "snapshot_v1" to "snapshot",
            "storage_marker" to "storage",
        )
        for ((field, kind) in metaKinds) {
            val entry = caps.requireObject(field)
            val digest = sha256Hex(entry.requireString("body").toByteArray(Charsets.UTF_8))
            assertEquals(entry.requireString("sha256"), digest)
            assertEquals(
                entry.requireString("caption"),
                metadataCaption(kind, entry.requireString("namespace"), entry.requireString("key"), digest),
            )
        }

        val ev = caps.requireObject("event_v2")
        val evBody = ev.requireString("body").toByteArray(Charsets.UTF_8)
        val decodedEv = decodeEvent(evBody, caption = ev.requireString("caption"), expectedNs = ev.requireString("namespace"))
        assertEquals(2, decodedEv.v)
        assertEquals(ev.requireString("caption"), encodeEvent(decodedEv).second)
        verifyCaption(ev.requireString("caption"), evBody, expectedKind = "ev", expectedNs = ev.requireString("namespace"))

        val ckpt = caps.requireObject("checkpoint_v2")
        val ckptBody = ckpt.requireString("body").toByteArray(Charsets.UTF_8)
        val decodedCkpt = decodeCheckpoint(
            ckptBody,
            caption = ckpt.requireString("caption"),
            expectedNs = ckpt.requireString("namespace"),
        )
        assertEquals(2, decodedCkpt.v)
        assertEquals(ckpt.requireString("caption"), encodeCheckpoint(decodedCkpt).second)

        val fence = caps.requireObject("fence_v2")
        val fenceBody = fence.requireString("body").toByteArray(Charsets.UTF_8)
        val decodedFence = decodeFence(
            fenceBody,
            caption = fence.requireString("caption"),
            expectedNs = fence.requireString("namespace"),
        )
        assertEquals(2, decodedFence.v)
        assertEquals(fence.requireString("caption"), encodeFence(decodedFence, fence.requireString("namespace")).second)
    }

    @Test
    fun `manifest_v1 valid and invalid vectors plus volume partitioning and streaming sha256`(@TempDir tmpDir: Path) {
        val vectors = loadVectors()
        val mv1 = vectors.requireObject("manifest_v1")

        val validManifests = mv1.requireArray("valid").elements
        assertEquals(3, validManifests.size)
        for (elem in validManifests) {
            val item = elem as JsonObject
            val chatId = item.requireLong("chat_id")
            val doc = item.requireObject("manifest")
            ManifestV1.validateJson(doc, chatId = chatId)
            val model = ManifestV1.fromJson(doc, chatId = chatId)
            val canon = ManifestV1.encode(model, chatId = chatId)
            assertEquals(item.requireString("canonical_json"), canon, item.requireString("label"))
            val digest = sha256Hex(canon.toByteArray(Charsets.UTF_8))
            assertEquals(item.requireString("sha256"), digest)
            val ns = doc.getStringOrNull("import_ns") ?: "desktop-v1"
            assertEquals(item.requireString("manifest_caption"), manifestCaption(ns, doc.requireString("id"), digest))
            val expectedVolCaps = item.requireArray("volume_captions").elements.map { (it as JsonString).value }
            val actualVolCaps = model.volumes.indices.map { ManifestV1.volumeCaptionFor(doc, it) }
            assertEquals(expectedVolCaps, actualVolCaps)
        }

        val invalidManifests = mv1.requireArray("invalid").elements
        assertEquals(8, invalidManifests.size)
        for (elem in invalidManifests) {
            val bad = elem as JsonObject
            val exc = assertThrows<VaultError> {
                ManifestV1.validateJson(bad.requireObject("manifest"), chatId = bad.requireLong("chat_id"))
            }
            assertEquals("integrity", exc.code, "expected integrity for ${bad.requireString("reason")}")
        }

        val vp = vectors.requireObject("volume_partitioning")
        val boundaries = vp.requireArray("boundaries").elements
        assertEquals(8, boundaries.size)
        for (elem in boundaries) {
            val b = elem as JsonObject
            val size = b.requireLong("size")
            val limit = b.requireLong("volume_size")
            val expectedCount = b.requireLong("count")
            val expectedSizes = b.requireArray("sizes").elements.map { (it as JsonInt).value }
            assertEquals(expectedCount, planVolumeCount(size, limit))
            assertEquals(expectedSizes, planVolumes(size, limit).map { it.size })
        }

        val splitCases = vp.requireArray("split_and_hash").elements
        assertEquals(2, splitCases.size)
        for (elem in splitCases) {
            val case = elem as JsonObject
            val label = case.requireString("label")
            val volumeSize = case.requireLong("volume_size")
            val payload = Base64.getDecoder().decode(case.requireString("data_base64"))
            assertEquals(case.requireLong("size"), payload.size.toLong())

            val streamResult = splitStream(payload.inputStream(), volumeSize = volumeSize)
            assertEquals(case.requireString("sha256"), streamResult.sha256)

            val src = tmpDir.resolve("$label.bin")
            val volDir = tmpDir.resolve("${label}_vols")
            val dest = tmpDir.resolve("${label}_out.bin")
            Files.write(src, payload)
            assertEquals(case.requireString("sha256"), sha256File(src))

            val fileResult = splitFile(src, volumeSize = volumeSize, outDir = volDir)
            assertEquals(case.requireString("sha256"), fileResult.sha256)
            assertEquals(case.requireLong("size"), fileResult.totalSize)

            val expectedVols = case.requireArray("volumes").elements.map { vElem ->
                val vObj = vElem as JsonObject
                VolumeDigest(
                    index = vObj.requireLong("i").toInt(),
                    size = vObj.requireLong("size"),
                    sha256 = vObj.requireString("sha256"),
                )
            }
            assertEquals(expectedVols, streamResult.volumes)
            assertEquals(expectedVols, fileResult.volumes)

            val parts = fileResult.volumes.map { v ->
                v to volDir.resolve("%03d.vol".format(v.index))
            }
            assertEquals(case.requireString("sha256"), reassembleFiles(parts, dest, fileResult.sha256))
            assertTrue(payload.contentEquals(Files.readAllBytes(dest)))
        }
    }

    @Test
    fun `all 4 sync_v2_fold_scenarios converge identically in forward and reverse order`() {
        val scenarios = loadVectors().requireArray("sync_v2_fold_scenarios").elements
        assertEquals(4, scenarios.size)

        for (elem in scenarios) {
            val sc = elem as JsonObject
            val name = sc.requireString("name")
            val events = sc.requireArray("events").elements.map { evElem ->
                val ev = evElem as JsonObject
                RawConfirmedEvent(
                    messageId = ev.requireLong("message_id"),
                    caption = ev.requireString("caption"),
                    body = ev.requireString("body").toByteArray(Charsets.UTF_8),
                )
            }

            for (ordered in listOf(events, events.reversed())) {
                val state = foldEvents(
                    events = ordered,
                    namespace = sc.requireString("namespace"),
                    chatId = sc.requireLong("chat_id"),
                    fenceMessageId = sc.requireLong("fence_message_id"),
                )
                assertEquals(sc.requireString("expected_state_hash"), state.stateHash(), name)
                assertEquals(sc.requireString("expected_mode"), state.mode, name)
                assertEquals(sc.getStringOrNull("expected_writer"), state.writer, name)

                val expectedNodes = sc.requireObject("expected_nodes")
                assertEquals(expectedNodes.fields.keys, state.nodes.keys, name)
                for ((nid, expectedVal) in expectedNodes.fields) {
                    val exp = expectedVal as JsonObject
                    val actual = state.nodes.getValue(nid)
                    assertEquals(exp.getStringOrNull("parent_id"), actual.parentId, "$name/$nid.parent_id")
                    assertEquals(exp.requireString("name"), actual.name, "$name/$nid.name")
                    assertEquals(exp.getLongOrNull("trashed_at"), actual.trashedAt, "$name/$nid.trashed_at")
                    assertEquals(exp.requireString("rev"), actual.rev, "$name/$nid.rev")
                    assertEquals(exp.requireString("content_rev"), actual.contentRev, "$name/$nid.content_rev")
                }

                val expectedTombs = sc.requireArray("expected_tombstones").elements.map { (it as JsonString).value }
                assertEquals(expectedTombs, state.tombstones.keys.sorted(), name)

                val expectedConflicts = sc.requireArray("expected_conflict_codes").elements.map { (it as JsonString).value }
                assertEquals(expectedConflicts, state.conflicts.map { it.code }, name)

                val expectedQuarantine = sc.requireArray("expected_quarantine_reasons").elements.map { (it as JsonString).value }
                assertEquals(expectedQuarantine, state.quarantine.map { it.reason }, name)
            }
        }
    }
}
