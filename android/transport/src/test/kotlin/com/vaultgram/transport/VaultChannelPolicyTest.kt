package com.vaultgram.transport

import com.vaultgram.core.SERVER_ID_UNIT
import com.vaultgram.core.copyCaption
import org.junit.jupiter.api.Assertions.assertDoesNotThrow
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test

class VaultChannelPolicyTest {
    private val authorizedChat = -1001234567890L
    private val otherChat = -1009998887776L
    private val namespace = "test-ns"

    @Test
    fun deniesUnauthorizedOperationsAndDeleteMessagesByDefault() {
        val policy = VaultChannelPolicy.forChannel(authorizedChat)
        val forbiddenOps = listOf(
            tdJsonObject("@type" to TdJsonString("getChats")),
            tdJsonObject("@type" to TdJsonString("editMessageText"), "chat_id" to TdJsonLong(authorizedChat)),
            tdJsonObject("@type" to TdJsonString("leaveChat"), "chat_id" to TdJsonLong(authorizedChat)),
            tdJsonObject("@type" to TdJsonString("forwardMessages"), "chat_id" to TdJsonLong(authorizedChat)),
            tdJsonObject("@type" to TdJsonString("getRemoteFile"), "remote_file_id" to TdJsonString("abc")),
            tdJsonObject("@type" to TdJsonString("getMessageProperties"), "chat_id" to TdJsonLong(authorizedChat), "message_id" to TdJsonLong(SERVER_ID_UNIT)),
            tdJsonObject("@type" to TdJsonString("getMessages"), "chat_id" to TdJsonLong(authorizedChat), "message_ids" to TdJsonArray(listOf(TdJsonLong(SERVER_ID_UNIT)))),
            tdJsonObject("@type" to TdJsonString("deleteMessages"), "chat_id" to TdJsonLong(authorizedChat), "message_ids" to TdJsonArray(listOf(TdJsonLong(SERVER_ID_UNIT))), "revoke" to TdJsonBool(true)),
            tdJsonObject("@type" to TdJsonString("createNewSupergroupChat"), "title" to TdJsonString("x"), "is_channel" to TdJsonBool(true)),
            tdJsonObject("@type" to TdJsonString("logOut")),
            tdJsonObject("@type" to TdJsonString("getMe")),
        )
        for (req in forbiddenOps) {
            assertThrows(PolicyForbiddenException::class.java, { policy.check(req) }, "Should deny ${req.type}")
        }
    }

    @Test
    fun blocksReadsAndWritesTargetingUnauthorizedChatsIncludingNestedIds() {
        val policy = VaultChannelPolicy.forChannel(authorizedChat)

        assertThrows(PolicyForbiddenException::class.java) {
            policy.check(tdJsonObject("@type" to TdJsonString("getChat"), "chat_id" to TdJsonLong(otherChat)))
        }
        assertThrows(PolicyForbiddenException::class.java) {
            policy.check(
                tdJsonObject(
                    "@type" to TdJsonString("sendMessage"),
                    "chat_id" to TdJsonLong(otherChat),
                    "input_message_content" to tdJsonObject(
                        "@type" to TdJsonString("inputMessageDocument"),
                        "document" to tdJsonObject(
                            "@type" to TdJsonString("inputDocument"),
                            "document" to tdJsonObject("@type" to TdJsonString("inputFileLocal"), "path" to TdJsonString("/tmp/a")),
                        ),
                    ),
                ),
            )
        }
        // chat_id correto no topo, mas from_chat_id aninhado não autorizado
        assertThrows(PolicyForbiddenException::class.java) {
            policy.check(
                tdJsonObject(
                    "@type" to TdJsonString("sendMessage"),
                    "chat_id" to TdJsonLong(authorizedChat),
                    "input_message_content" to tdJsonObject(
                        "@type" to TdJsonString("inputMessageDocument"),
                        "document" to tdJsonObject(
                            "@type" to TdJsonString("inputDocument"),
                            "document" to tdJsonObject("@type" to TdJsonString("inputFileLocal"), "path" to TdJsonString("/tmp/a")),
                        ),
                        "nested" to tdJsonObject("from_chat_id" to TdJsonLong(otherChat)),
                    ),
                ),
            )
        }
        // chat_ids em array também é bloqueado
        assertThrows(PolicyForbiddenException::class.java) {
            policy.check(
                tdJsonObject(
                    "@type" to TdJsonString("getChat"),
                    "chat_id" to TdJsonLong(authorizedChat),
                    "chat_ids" to TdJsonArray(listOf(TdJsonLong(otherChat))),
                ),
            )
        }
    }

    @Test
    fun enforcesFileHarvestAndIgnoresMessagesPagesAndImportResponses() {
        val policy = VaultChannelPolicy.forChannel(authorizedChat)
        val dlReq = tdJsonObject("@type" to TdJsonString("downloadFile"), "file_id" to TdJsonLong(55L))
        assertThrows(PolicyForbiddenException::class.java) { policy.check(dlReq) }

        // Páginas `messages` nunca autorizam download
        policy.harvest(
            tdJsonObject(
                "@type" to TdJsonString("messages"),
                "messages" to TdJsonArray(
                    listOf(tdJsonObject("@type" to TdJsonString("file"), "id" to TdJsonLong(55L))),
                ),
            ),
        )
        assertFalse(policy.isFileAllowed(55L))

        // Resposta durante escopo de importação nunca autoriza download fora do escopo
        val importGet = tdJsonObject("@type" to TdJsonString("getChat"), "chat_id" to TdJsonLong(otherChat))
        policy.permitImportRequest(importGet) {
            policy.harvest(tdJsonObject("@type" to TdJsonString("file"), "id" to TdJsonLong(77L)))
        }
        assertFalse(policy.isFileAllowed(77L))

        // Resposta direta do canal autorizado colhe file.id
        policy.harvest(
            tdJsonObject(
                "@type" to TdJsonString("message"),
                "file" to tdJsonObject("@type" to TdJsonString("file"), "id" to TdJsonLong(55L)),
            ),
        )
        assertTrue(policy.isFileAllowed(55L))
        assertDoesNotThrow { policy.check(dlReq) }
    }

    @Test
    fun allowsScopedImportCopyOnlyOnceAndRejectsMalformedOrUnauthorizedCopy() {
        val policy = VaultChannelPolicy.forChannel(authorizedChat)
        val copyCap = copyCaption(namespace, "a".repeat(32), 0, "b".repeat(64))
        val validCopy = buildCopyRequest(authorizedChat, otherChat, SERVER_ID_UNIT * 2, copyCap)

        policy.permitImportRequest(validCopy) {
            assertDoesNotThrow { policy.check(validCopy) }
            // Escopo de uso único: segunda chamada falha
            assertThrows(PolicyForbiddenException::class.java) { policy.check(validCopy) }
        }

        // Legenda malformada é rejeitada
        val badCopy = buildCopyRequest(authorizedChat, otherChat, SERVER_ID_UNIT * 2, "sem legenda VG1")
        policy.permitImportRequest(badCopy) {
            assertThrows(PolicyForbiddenException::class.java) { policy.check(badCopy) }
        }

        // Cópia direcionada a outro chat (não ao canal autorizado) é rejeitada
        val wrongTarget = buildCopyRequest(otherChat, authorizedChat, SERVER_ID_UNIT * 2, copyCap)
        policy.permitImportRequest(wrongTarget) {
            assertThrows(PolicyForbiddenException::class.java) { policy.check(wrongTarget) }
        }

        // Fora do escopo de importação, getChat da origem é bloqueado
        val originGet = tdJsonObject("@type" to TdJsonString("getChat"), "chat_id" to TdJsonLong(otherChat))
        assertThrows(PolicyForbiddenException::class.java) { policy.check(originGet) }
    }
}
