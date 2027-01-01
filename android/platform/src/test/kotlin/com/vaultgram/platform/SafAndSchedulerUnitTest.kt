package com.vaultgram.platform

import com.vaultgram.transport.TransferNotificationState
import kotlinx.coroutines.runBlocking
import org.junit.jupiter.api.Assertions.assertArrayEquals
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertNotEquals
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertSame
import org.junit.jupiter.api.Test
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.security.MessageDigest

class SafAndSchedulerUnitTest {

    @Test
    fun `SAF streaming buffer is 1 MiB and copies multi-MiB stream with identical SHA-256`() {
        assertEquals(1 shl 20, AndroidSafStreamProvider.BUFFER_SIZE)

        val payload = ByteArray(2 * 1024 * 1024 + 137) { idx -> ((idx * 31) and 0xFF).toByte() }
        val expectedSha = MessageDigest.getInstance("SHA-256").digest(payload)
        val out = ByteArrayOutputStream()
        var lastProgress = 0L

        val copied = AndroidSafStreamProvider.copyStreaming(
            input = ByteArrayInputStream(payload),
            output = out,
            onProgress = { total -> lastProgress = total },
        )

        assertEquals(payload.size.toLong(), copied)
        assertEquals(payload.size.toLong(), lastProgress)
        val actualSha = MessageDigest.getInstance("SHA-256").digest(out.toByteArray())
        assertArrayEquals(expectedSha, actualSha)
    }

    @Test
    fun `scheduler identifiers and worker registry are deterministic and isolated per profile`() {
        assertEquals("transfers_ongoing", AndroidBackgroundTransferScheduler.CHANNEL_ONGOING_ID)
        assertEquals("transfers_alerts", AndroidBackgroundTransferScheduler.CHANNEL_ALERTS_ID)
        assertEquals(
            AndroidBackgroundTransferScheduler.notificationId("test"),
            AndroidBackgroundTransferScheduler.notificationId("test"),
        )
        assertNotEquals(
            AndroidBackgroundTransferScheduler.notificationId("test"),
            AndroidBackgroundTransferScheduler.notificationId("production"),
        )
        assertEquals("vaultgram_transfer_test", AndroidBackgroundTransferScheduler.uniqueWorkName("test"))

        TransferWorkerRegistry.clear()
        val runner = ProfileTransferRunner { _, _, onState ->
            onState(
                TransferNotificationState(
                    activeCount = 1,
                    queuedCount = 0,
                    currentTitle = "doc.bin",
                    stageDetail = "Enviando",
                    bytesDone = 10L,
                    totalBytes = 100L,
                    determinate = true,
                    paused = false,
                ),
            )
        }
        TransferWorkerRegistry.register("test", runner)
        assertSame(runner, TransferWorkerRegistry.get("test"))
        assertNull(TransferWorkerRegistry.get("production"))

        var observed: TransferNotificationState? = null
        runBlocking {
            TransferWorkerRegistry.get("test")!!.run("test", { false }) { state ->
                observed = state
            }
        }
        assertEquals("doc.bin", observed?.currentTitle)
        TransferWorkerRegistry.unregister("test")
        assertNull(TransferWorkerRegistry.get("test"))
    }
}
