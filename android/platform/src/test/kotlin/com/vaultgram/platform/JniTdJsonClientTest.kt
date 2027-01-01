package com.vaultgram.platform

import com.vaultgram.core.VaultError
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import java.io.File

class JniTdJsonClientTest {

    @Test
    fun `missing native library fails cleanly with tdlib_unavailable on all 4 methods`() {
        var attempts = 0
        val client = JniTdJsonClient { libName ->
            attempts++
            throw UnsatisfiedLinkError("no $libName in java.library.path")
        }

        assertFalse(client.isLoaded())
        listOf(
            { client.createClientId() },
            { client.send(1, """{"@type":"getOption","name":"version"}""") },
            { client.receive(0.1) },
            { client.execute("""{"@type":"setLogVerbosityLevel","new_verbosity_level":0}""") },
        ).forEach { op ->
            val err = assertThrows(VaultError::class.java) { op() }
            assertEquals("tdlib_unavailable", err.code)
        }
        assertEquals(1, attempts)
        assertFalse(client.isLoaded())
        assertNotNull(client.lastLoadError())
        assertTrue(client.lastLoadError()!!.contains(JniTdJsonClient.EXPECTED_TDLIB_VERSION))
        assertTrue(client.lastLoadError()!!.contains(JniTdJsonClient.SUPPORTED_ABI))
    }

    @Test
    fun `singleton instance handles unavailable library cleanly on JVM`() {
        val err = assertThrows(VaultError::class.java) {
            JniTdJsonClient.instance.createClientId()
        }
        assertEquals("tdlib_unavailable", err.code)
    }

    @Test
    fun `metadata constants pin TDLib 1_8_72 commit and arm64-v8a`() {
        assertEquals("vaultgram_tdjni", JniTdJsonClient.NATIVE_LIB_NAME)
        assertEquals("1.8.72", JniTdJsonClient.EXPECTED_TDLIB_VERSION)
        assertTrue(JniTdJsonClient.EXPECTED_TDLIB_COMMIT.startsWith("13dc0eb"))
        assertEquals("arm64-v8a", JniTdJsonClient.SUPPORTED_ABI)
    }

    @Test
    fun `cpp bridge declares all four exact JNI symbols over td_json_client`() {
        val cppFile = locateFile("src/main/cpp/vaultgram_tdjni.cpp")
        assertTrue(cppFile.isFile, "Arquivo C++ não encontrado em ${cppFile.absolutePath}")
        val source = cppFile.readText(Charsets.UTF_8)

        assertTrue(source.contains("#include <td/telegram/td_json_client.h>"))
        listOf(
            "Java_com_vaultgram_platform_JniTdJsonClient_nativeCreateClientId",
            "Java_com_vaultgram_platform_JniTdJsonClient_nativeSend",
            "Java_com_vaultgram_platform_JniTdJsonClient_nativeReceive",
            "Java_com_vaultgram_platform_JniTdJsonClient_nativeExecute",
            "td_create_client_id(",
            "td_send(",
            "td_receive(",
            "td_execute(",
        ).forEach { expected ->
            assertTrue(source.contains(expected), "Símbolo ausente em vaultgram_tdjni.cpp: $expected")
        }
    }

    private fun locateFile(relativePath: String): File {
        val candidates = listOf(
            File(relativePath),
            File("platform/$relativePath"),
            File("android/platform/$relativePath"),
        )
        return candidates.firstOrNull { it.exists() } ?: File(relativePath)
    }
}
