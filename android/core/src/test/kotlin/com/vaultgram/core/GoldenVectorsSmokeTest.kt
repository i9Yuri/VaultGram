package com.vaultgram.core

import java.nio.file.Files
import java.nio.file.Path
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test

class GoldenVectorsSmokeTest {
    @Test
    fun `reads interop core golden vectors fixture`() {
        val fixture = Path.of("../../tests/fixtures/interop_core_golden_vectors.json")
        assertTrue(
            Files.isRegularFile(fixture),
            "Fixture nao encontrada em ${fixture.toAbsolutePath().normalize()}",
        )
        val content = Files.readString(fixture, Charsets.UTF_8)
        assertTrue(content.isNotBlank(), "Fixture vazia")
        assertTrue(content.trimStart().startsWith("{"), "Fixture deve ser um objeto JSON")
    }
}
