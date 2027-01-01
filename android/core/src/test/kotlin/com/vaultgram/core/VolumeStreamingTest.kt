package com.vaultgram.core

import org.junit.jupiter.api.Assertions.assertArrayEquals
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.FilterOutputStream
import java.nio.file.Files
import java.nio.file.Path
import java.util.concurrent.atomic.AtomicInteger

class VolumeStreamingTest {
    private fun deterministicBytes(size: Int): ByteArray {
        val data = ByteArray(size)
        for (i in 0 until size) {
            data[i] = ((i * 31 + 17) and 0xFF).toByte()
        }
        return data
    }

    @Test
    fun splitsAndReassemblesMultiVolumeStreamingWithOneMiBBuffer() {
        // 3.5 MiB com volumeSize = 1.5 MiB -> 3 volumes (1.5, 1.5, 0.5 MiB), múltiplos chunks de 1 MiB
        val volumeSize = 1_500_000L
        val payload = deterministicBytes(3_500_000)
        val expectedTotalSha = sha256Hex(payload)

        val buffers = HashMap<Int, ByteArrayOutputStream>()
        val openCount = AtomicInteger(0)
        val maxConcurrentOpen = AtomicInteger(0)

        val split = VolumeStreaming.splitToStreams(
            input = ByteArrayInputStream(payload),
            volumeSize = volumeSize,
            bufferSize = VolumeStreaming.DEFAULT_BUFFER_SIZE,
        ) { idx ->
            val current = openCount.incrementAndGet()
            maxConcurrentOpen.updateAndGet { prev -> maxOf(prev, current) }
            val baos = ByteArrayOutputStream()
            buffers[idx] = baos
            object : FilterOutputStream(baos) {
                private var closed = false
                override fun close() {
                    if (!closed) {
                        closed = true
                        openCount.decrementAndGet()
                        super.close()
                    }
                }
            }
        }

        assertEquals(0, openCount.get())
        assertEquals(1, maxConcurrentOpen.get())
        assertEquals(payload.size.toLong(), split.totalSize)
        assertEquals(expectedTotalSha, split.sha256)
        assertEquals(3, split.volumes.size)
        assertEquals(listOf(1_500_000L, 1_500_000L, 500_000L), split.volumes.map { it.size })

        for (vol in split.volumes) {
            val partBytes = buffers.getValue(vol.index).toByteArray()
            assertEquals(vol.sha256, sha256Hex(partBytes))
        }

        // Remontagem em ordem embaralhada deve ordenar por índice e reconstruir byte a byte
        val out = ByteArrayOutputStream()
        val reassembled = VolumeStreaming.reassembleToStream(
            volumes = split.volumes.reversed().map { vol ->
                VolumeStreamSource(
                    expected = vol,
                    openStream = { ByteArrayInputStream(buffers.getValue(vol.index).toByteArray()) },
                )
            },
            output = out,
            expectedSha256 = split.sha256,
            expectedTotalSize = split.totalSize,
        )

        assertEquals(payload.size.toLong(), reassembled.totalSize)
        assertEquals(expectedTotalSha, reassembled.sha256)
        assertEquals(3, reassembled.volumeCount)
        assertArrayEquals(payload, out.toByteArray())
    }

    @Test
    fun splitsAndReassemblesFilesAndCleansUpTempPartOnCorruption(@TempDir tempDir: Path) {
        val src = tempDir.resolve("source.bin")
        val partsDir = tempDir.resolve("parts")
        val dest = tempDir.resolve("restored.bin")
        val payload = deterministicBytes(2_300_000)
        Files.write(src, payload)

        val split = VolumeStreaming.splitFileStreaming(src, partsDir, volumeSize = 1_000_000L)
        assertEquals(3, split.volumes.size)

        val parts = split.volumes.map { vol ->
            vol to partsDir.resolve("%03d.vol".format(vol.index))
        }

        val ok = VolumeStreaming.reassembleToFileStreaming(
            parts = parts,
            dest = dest,
            expectedSha256 = split.sha256,
            expectedTotalSize = split.totalSize,
        )
        assertEquals(split.sha256, ok.sha256)
        assertArrayEquals(payload, Files.readAllBytes(dest))
        assertFalse(Files.exists(dest.resolveSibling("restored.bin.part")))

        // Corromper 1 byte do segundo volume
        val part1 = partsDir.resolve("001.vol")
        val corrupted = Files.readAllBytes(part1)
        corrupted[123] = (corrupted[123].toInt() xor 0xFF).toByte()
        Files.write(part1, corrupted)

        val badDest = tempDir.resolve("bad.bin")
        val err = assertThrows(VaultError::class.java) {
            VolumeStreaming.reassembleToFileStreaming(
                parts = parts,
                dest = badDest,
                expectedSha256 = split.sha256,
                expectedTotalSize = split.totalSize,
            )
        }
        assertEquals("integrity", err.code)
        assertFalse(Files.exists(badDest))
        assertFalse(Files.exists(badDest.resolveSibling("bad.bin.part")))
    }

    @Test
    fun rejectsEmptyStreamSizeMismatchTotalShaMismatchAndGapIndexes() {
        val emptyErr = assertThrows(VaultError::class.java) {
            VolumeStreaming.splitToStreams(ByteArrayInputStream(ByteArray(0)), volumeSize = 1024L) {
                ByteArrayOutputStream()
            }
        }
        assertEquals("invalid_state", emptyErr.code)

        val data = deterministicBytes(512)
        val goodSha = sha256Hex(data)
        val vol0 = VolumeDigest(0, 512L, goodSha)

        // Tamanho divergente
        val sizeErr = assertThrows(VaultError::class.java) {
            VolumeStreaming.reassembleToStream(
                volumes = listOf(VolumeStreamSource(vol0) { ByteArrayInputStream(data.copyOf(500)) }),
                output = ByteArrayOutputStream(),
                expectedSha256 = goodSha,
            )
        }
        assertEquals("integrity", sizeErr.code)

        // SHA-256 total divergente
        val totalShaErr = assertThrows(VaultError::class.java) {
            VolumeStreaming.reassembleToStream(
                volumes = listOf(VolumeStreamSource(vol0) { ByteArrayInputStream(data) }),
                output = ByteArrayOutputStream(),
                expectedSha256 = "0".repeat(64),
            )
        }
        assertEquals("integrity", totalShaErr.code)

        // Tamanho total divergente
        val totalSizeErr = assertThrows(VaultError::class.java) {
            VolumeStreaming.reassembleToStream(
                volumes = listOf(VolumeStreamSource(vol0) { ByteArrayInputStream(data) }),
                output = ByteArrayOutputStream(),
                expectedSha256 = goodSha,
                expectedTotalSize = 999L,
            )
        }
        assertEquals("integrity", totalSizeErr.code)

        // Lacuna de índice
        val vol2 = VolumeDigest(2, 512L, goodSha)
        val gapErr = assertThrows(VaultError::class.java) {
            VolumeStreaming.reassembleToStream(
                volumes = listOf(
                    VolumeStreamSource(vol0) { ByteArrayInputStream(data) },
                    VolumeStreamSource(vol2) { ByteArrayInputStream(data) },
                ),
                output = ByteArrayOutputStream(),
                expectedSha256 = goodSha,
            )
        }
        assertEquals("integrity", gapErr.code)
        assertTrue(gapErr.message!!.contains("Sequência de volumes inválida"))
    }
}
