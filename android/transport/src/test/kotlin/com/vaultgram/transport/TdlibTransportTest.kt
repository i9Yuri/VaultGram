package com.vaultgram.transport

import com.vaultgram.core.SERVER_ID_UNIT
import com.vaultgram.core.StorageIdentity
import com.vaultgram.core.VaultError
import com.vaultgram.core.copyCaption
import com.vaultgram.core.manifestCaption
import com.vaultgram.core.sha256Hex
import com.vaultgram.core.transport.TransferControl
import com.vaultgram.core.volumeCaption
import org.junit.jupiter.api.Assertions.assertArrayEquals
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.io.ByteArrayOutputStream
import java.nio.file.Files
import java.nio.file.Path
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

class TdlibTransportTest {
    private val chatId = -1001112223334L
    private val sourceChatId = -1005556667778L
    private val namespace = "android-test"

    private fun openTransport(
        tempDir: Path,
        fake: FakeTdJsonClient,
    ): Pair<TdClientSession, TdlibTransport> {
        val policy = VaultChannelPolicy.forChannel(chatId)
        val session = TdClientSession(fake, policy, defaultTimeoutMs = 500L)
        val identity = StorageIdentity("test", chatId, namespace)
        val transport = TdlibTransport(
            session = session,
            chatId = chatId,
            cacheDir = tempDir.resolve("tdlib_files"),
            storageIdentity = identity,
            tempDir = tempDir.resolve("tmp"),
            transferTimeoutMs = 1_000L,
            publicationTimeoutMs = 500L,
        )
        return session to transport
    }

    @Test
    fun sendBytesExecutesPreuploadBeforePublishAndSendMessageAndCleansTemp(@TempDir tempDir: Path) {
        val fake = FakeTdJsonClient(tempDir.resolve("tdlib_files"))
        val (session, transport) = openTransport(tempDir, fake)
        session.use {
            val payload = "hello vaultgram android".toByteArray()
            val caption = volumeCaption("a".repeat(32), 0, 1, sha256Hex(payload))
            val events = ArrayList<String>()
            fake.onSendMessage = { events.add("sendMessage") }

            val control = TransferControl(
                beforePublish = { events.add("beforePublish") },
                onPublicationFailed = { events.add("onPublicationFailed") },
            )
            val doc = transport.sendBytes("000000.vol", payload, caption, control)
            assertEquals(chatId, doc.ref.chatId)
            assertEquals(caption, doc.caption)
            assertEquals(payload.size.toLong(), doc.size)
            assertEquals(listOf("beforePublish", "sendMessage"), events)
            assertTrue(Files.list(tempDir.resolve("tmp")).use { it.count() } == 0L)
        }
    }

    @Test
    fun cancelDuringPreuploadCancelsPreliminaryAndSkipsBeforePublish(@TempDir tempDir: Path) {
        val fake = FakeTdJsonClient(tempDir.resolve("tdlib_files"))
        fake.preuploadEmitsProgressOnly = true
        val cancelled = AtomicBoolean(false)
        val beforePublishCalled = AtomicBoolean(false)

        val (session, transport) = openTransport(tempDir, fake)
        session.use {
            val payload = ByteArray(1024) { 7 }
            val caption = volumeCaption("b".repeat(32), 0, 1, sha256Hex(payload))
            val control = TransferControl(
                onProgress = { done, _ -> if (done > 0L) cancelled.set(true) },
                checkCancelled = { if (cancelled.get()) throw VaultError("cancelled", "cancelado") },
                beforePublish = { beforePublishCalled.set(true) },
            )
            val err = assertThrows(VaultError::class.java) {
                transport.sendBytes("000000.vol", payload, caption, control)
            }
            assertEquals("cancelled", err.code)
            assertFalse(beforePublishCalled.get())
            assertTrue(fake.sentRequests.any { it.type == "cancelPreliminaryUploadFile" })
            assertTrue(fake.sentRequests.none { it.type == "sendMessage" })
        }
    }

    @Test
    fun sendRejectionCallsOnPublicationFailedWhileTimeoutThrowsSendUnconfirmed(@TempDir tempDir: Path) {
        val fake = FakeTdJsonClient(tempDir.resolve("tdlib_files"))
        val (session, transport) = openTransport(tempDir, fake)
        session.use {
            val payload = "reject".toByteArray()
            val caption = volumeCaption("c".repeat(32), 0, 1, sha256Hex(payload))
            val failedCalls = AtomicInteger(0)
            val control = TransferControl(
                onPublicationFailed = { failedCalls.incrementAndGet() },
            )
            fake.rejectNextSendMessageCode = 403
            val err1 = assertThrows(VaultError::class.java) {
                transport.sendBytes("0.vol", payload, caption, control)
            }
            assertEquals("forbidden", err1.code)
            assertEquals(1, failedCalls.get())

            // Resposta perdida (timeout): send_unconfirmed e NÃO chama onPublicationFailed
            fake.dropSendMessageResponse = true
            val err2 = assertThrows(VaultError::class.java) {
                transport.sendBytes("1.vol", payload, caption, control)
            }
            assertEquals("send_unconfirmed", err2.code)
            assertEquals(1, failedCalls.get())

            // Envio pendente -> updateMessageSendSucceeded
            fake.sendReturnsPendingThenSucceeds = true
            val doc = transport.sendBytes("2.vol", payload, caption, control)
            assertTrue(doc.ref.messageId % SERVER_ID_UNIT == 0L)
            assertEquals(1, failedCalls.get())
        }
    }

    @Test
    fun listsFindsDownloadsAndEnforcesCacheDirAndMaxBytes(@TempDir tempDir: Path) {
        val fake = FakeTdJsonClient(tempDir.resolve("tdlib_files"))
        val data = ByteArray(2048) { i -> (i and 0xFF).toByte() }
        val caption = volumeCaption("d".repeat(32), 0, 1, sha256Hex(data))
        val stored = fake.addMessage(chatId, caption, data)

        val (session, transport) = openTransport(tempDir, fake)
        session.use {
            assertEquals(1, transport.listDocuments().size)
            val found = transport.findDocument(caption)
            assertNotNull(found)
            assertEquals(stored.messageId, found!!.ref.messageId)

            val out = ByteArrayOutputStream()
            transport.downloadDocument(found.ref, caption, out)
            assertArrayEquals(data, out.toByteArray())
            assertTrue(fake.sentRequests.any { it.type == "deleteFile" })

            // Teto de bytes
            assertEquals("integrity", assertThrows(VaultError::class.java) {
                transport.downloadBytes(found.ref, caption, maxBytes = 100)
            }.code)

            // Caminho fora do cache TDLib é rejeitado
            val outsideFile = tempDir.resolve("outside.bin").also { Files.write(it, data) }
            fake.downloadReturnsPathOutsideCache = outsideFile
            assertEquals("forbidden", assertThrows(VaultError::class.java) {
                transport.downloadBytes(found.ref, caption, maxBytes = 4096)
            }.code)
            fake.downloadReturnsPathOutsideCache = null

            // Legenda pendente retorna network em findDocument
            val pendingCap = volumeCaption("e".repeat(32), 0, 1, sha256Hex(data))
            fake.addMessage(chatId, pendingCap, data, sendingPending = true)
            assertEquals("network", assertThrows(VaultError::class.java) {
                transport.findDocument(pendingCap)
            }.code)
        }
    }

    @Test
    fun importCopiesFromExplicitOriginEnforcesProtectionAndPreservesSource(@TempDir tempDir: Path) {
        val fake = FakeTdJsonClient(tempDir.resolve("tdlib_files"))
        fake.addChat(FakeTdJsonClient.StoredChat(chatId, "Destino"))
        fake.addChat(FakeTdJsonClient.StoredChat(sourceChatId, "Origem"), username = "origem_pub")
        val protectedChatId = -1007778889990L
        fake.addChat(FakeTdJsonClient.StoredChat(protectedChatId, "Protegida", hasProtectedContent = true), username = "protegida")

        val data = "payload-sem-reupload".toByteArray()
        val srcMsg = fake.addMessage(sourceChatId, "", data, fileName = "relatorio.pdf")
        val lockedMsg = fake.addMessage(sourceChatId, "", data, fileName = "locked.pdf", canBeCopied = false)
        val manifestData = "{\"v\":1}".toByteArray()
        val manifestCap = manifestCaption(namespace, "1".repeat(32), sha256Hex(manifestData))
        val manifestMsg = fake.addMessage(sourceChatId, manifestCap, manifestData, fileName = "manifest.json")

        val (session, transport) = openTransport(tempDir, fake)
        session.use {
            assertEquals(sourceChatId, transport.resolveImportSource("@origem_pub").chatId)
            assertEquals("import_protected", assertThrows(VaultError::class.java) {
                transport.resolveImportSource("@protegida")
            }.code)

            val page = transport.importDocuments(sourceChatId, "relatorio", 0L)
            assertEquals(1, page.documents.size)
            val doc = page.documents.single()

            // Manifesto lido dentro do escopo pontual
            val mDoc = transport.importDocuments(sourceChatId, "manifest", 0L).documents.single()
            assertArrayEquals(manifestData, transport.readImportManifest(mDoc, 1024))
            assertEquals(manifestMsg.messageId, mDoc.ref.messageId)

            // Cópia autorizada preserva mensagem de origem e valida uniqueId
            val targetCap = copyCaption(namespace, "2".repeat(32), 0, "3".repeat(64))
            val beforePublished = AtomicBoolean(false)
            val copied = transport.copyDocument(
                sourceRef = doc.ref,
                sourceCaption = "",
                size = data.size.toLong(),
                targetCaption = targetCap,
                control = TransferControl(beforePublish = { beforePublished.set(true) }),
            )
            assertTrue(beforePublished.get())
            assertEquals(chatId, copied.ref.chatId)
            assertEquals(srcMsg.uniqueId, copied.ref.uniqueId)
            assertTrue(fake.messages.containsKey(sourceChatId to srcMsg.messageId))

            // Documento com cópia restrita é rejeitado
            val lockedDoc = transport.importDocuments(sourceChatId, "locked", 0L).documents.single()
            assertEquals("import_protected", assertThrows(VaultError::class.java) {
                transport.copyDocument(lockedDoc.ref, "", data.size.toLong(), targetCap)
            }.code)
            assertTrue(fake.messages.containsKey(sourceChatId to lockedMsg.messageId))
        }
    }

    @Test
    fun redactsSecretsFromCredentialsAndTdRequestExceptions() {
        val creds = VaultCredentials(apiId = 12345, apiHash = "super_secret_hash_value")
        assertFalse(creds.toString().contains("super_secret_hash_value"))
        val exc = TdRequestException("setAuthenticationPassword", 400, "PASSWORD_HASH_INVALID")
        assertFalse(exc.message!!.contains("PASSWORD_HASH_INVALID"))
        assertFalse(exc.message!!.contains("super_secret"))
    }
}
