package com.vaultgram.core

import java.io.InputStream
import java.io.OutputStream
import java.nio.file.Files
import java.nio.file.Path
import java.nio.file.StandardCopyOption
import java.security.MessageDigest

data class VolumeStreamSource(
    val expected: VolumeDigest,
    val openStream: () -> InputStream,
)

data class ReassembleResult(
    val totalSize: Long,
    val sha256: String,
    val volumeCount: Int,
)

object VolumeStreaming {
    const val DEFAULT_BUFFER_SIZE: Int = CHUNK_SIZE

    /**
     * Particiona `input` em streaming usando buffer fixo (1 MiB por padrão),
     * abrindo no máximo um `OutputStream` de volume por vez e calculando SHA-256
     * de cada volume e do fluxo integral simultaneamente.
     */
    fun splitToStreams(
        input: InputStream,
        volumeSize: Long = MAX_VOLUME,
        bufferSize: Int = DEFAULT_BUFFER_SIZE,
        openVolumeOutput: (volumeIndex: Int) -> OutputStream,
    ): SplitResult {
        require(volumeSize in 1L..MAX_VOLUME) { "volumeSize deve estar em 1..MAX_VOLUME" }
        require(bufferSize > 0) { "bufferSize deve ser > 0" }

        val buffer = ByteArray(bufferSize)
        val totalDigest = MessageDigest.getInstance("SHA-256")
        val volumes = ArrayList<VolumeDigest>()
        var totalSize = 0L
        var volumeIndex = 0
        var volumeBytes = 0L
        var volumeDigest = MessageDigest.getInstance("SHA-256")
        var currentOut: OutputStream? = null

        try {
            while (true) {
                val remaining = volumeSize - volumeBytes
                val maxRead = minOf(buffer.size.toLong(), remaining).toInt()
                val read = input.read(buffer, 0, maxRead)
                if (read < 0) break
                if (read == 0) continue

                val out = currentOut ?: openVolumeOutput(volumeIndex).also { currentOut = it }
                out.write(buffer, 0, read)
                volumeDigest.update(buffer, 0, read)
                totalDigest.update(buffer, 0, read)
                volumeBytes += read.toLong()
                totalSize += read.toLong()

                if (volumeBytes == volumeSize) {
                    out.flush()
                    out.close()
                    currentOut = null
                    volumes.add(
                        VolumeDigest(
                            index = volumeIndex,
                            size = volumeBytes,
                            sha256 = bytesToHex(volumeDigest.digest()),
                        ),
                    )
                    volumeIndex++
                    volumeBytes = 0L
                    volumeDigest = MessageDigest.getInstance("SHA-256")
                }
            }

            currentOut?.let { out ->
                out.flush()
                out.close()
                currentOut = null
            }

            if (volumeBytes > 0L) {
                volumes.add(
                    VolumeDigest(
                        index = volumeIndex,
                        size = volumeBytes,
                        sha256 = bytesToHex(volumeDigest.digest()),
                    ),
                )
            }
        } catch (t: Throwable) {
            currentOut?.let { out -> runCatching { out.close() } }
            currentOut = null
            throw t
        }

        if (totalSize == 0L) {
            throw VaultError("invalid_state", "arquivo vazio")
        }

        return SplitResult(
            totalSize = totalSize,
            sha256 = bytesToHex(totalDigest.digest()),
            volumes = volumes,
        )
    }

    /**
     * Remonta volumes em streaming para `output` usando buffer fixo (1 MiB por padrão),
     * validando sequência contígua de índices, tamanho e SHA-256 de cada volume,
     * além do SHA-256 e tamanho total (quando informado) ao final.
     */
    fun reassembleToStream(
        volumes: List<VolumeStreamSource>,
        output: OutputStream,
        expectedSha256: String,
        expectedTotalSize: Long? = null,
        bufferSize: Int = DEFAULT_BUFFER_SIZE,
    ): ReassembleResult {
        require(bufferSize > 0) { "bufferSize deve ser > 0" }
        if (volumes.isEmpty()) {
            throw VaultError("integrity", "Nenhum volume fornecido para remontagem.")
        }

        val ordered = volumes.sortedBy { it.expected.index }
        for (i in ordered.indices) {
            val expectedIndex = ordered[i].expected.index
            if (expectedIndex != i) {
                throw VaultError("integrity", "Sequência de volumes inválida: esperado índice $i, encontrado $expectedIndex.")
            }
        }

        val buffer = ByteArray(bufferSize)
        val totalDigest = MessageDigest.getInstance("SHA-256")
        var totalRead = 0L

        for (source in ordered) {
            val vol = source.expected
            if (vol.size < 0L) {
                throw VaultError("integrity", "Tamanho inválido no volume ${vol.index}.")
            }
            val volDigest = MessageDigest.getInstance("SHA-256")
            var volRead = 0L
            source.openStream().use { input ->
                while (true) {
                    val read = input.read(buffer)
                    if (read < 0) break
                    if (read == 0) continue
                    output.write(buffer, 0, read)
                    volDigest.update(buffer, 0, read)
                    totalDigest.update(buffer, 0, read)
                    volRead += read.toLong()
                    totalRead += read.toLong()
                }
            }
            if (volRead != vol.size) {
                throw VaultError(
                    "integrity",
                    "Tamanho divergente no volume ${vol.index}: esperado=${vol.size}, lido=$volRead.",
                )
            }
            val actualVolSha = bytesToHex(volDigest.digest())
            if (actualVolSha != vol.sha256) {
                throw VaultError("integrity", "SHA-256 divergente no volume ${vol.index}.")
            }
        }

        output.flush()

        if (expectedTotalSize != null && totalRead != expectedTotalSize) {
            throw VaultError(
                "integrity",
                "Tamanho total divergente: esperado=$expectedTotalSize, lido=$totalRead.",
            )
        }

        val finalSha = bytesToHex(totalDigest.digest())
        if (finalSha != expectedSha256) {
            throw VaultError("integrity", "SHA-256 total diverge.")
        }

        return ReassembleResult(
            totalSize = totalRead,
            sha256 = finalSha,
            volumeCount = ordered.size,
        )
    }

    fun splitFileStreaming(
        src: Path,
        outDir: Path,
        volumeSize: Long = MAX_VOLUME,
        bufferSize: Int = DEFAULT_BUFFER_SIZE,
    ): SplitResult {
        require(volumeSize in 1L..MAX_VOLUME) { "volumeSize deve estar em 1..MAX_VOLUME" }
        if (Files.size(src) == 0L) {
            throw VaultError("invalid_state", "arquivo vazio")
        }
        Files.createDirectories(outDir)
        return Files.newInputStream(src).use { input ->
            splitToStreams(
                input = input,
                volumeSize = volumeSize,
                bufferSize = bufferSize,
            ) { index ->
                val partPath = outDir.resolve("%03d.vol".format(index))
                Files.newOutputStream(partPath)
            }
        }
    }

    fun reassembleToFileStreaming(
        parts: List<Pair<VolumeDigest, Path>>,
        dest: Path,
        expectedSha256: String,
        expectedTotalSize: Long? = null,
        bufferSize: Int = DEFAULT_BUFFER_SIZE,
    ): ReassembleResult {
        val tmp = dest.resolveSibling("${dest.fileName}.part")
        try {
            val result = Files.newOutputStream(tmp).use { output ->
                reassembleToStream(
                    volumes = parts.map { (digest, path) ->
                        VolumeStreamSource(
                            expected = digest,
                            openStream = { Files.newInputStream(path) },
                        )
                    },
                    output = output,
                    expectedSha256 = expectedSha256,
                    expectedTotalSize = expectedTotalSize,
                    bufferSize = bufferSize,
                )
            }
            Files.move(tmp, dest, StandardCopyOption.REPLACE_EXISTING)
            return result
        } catch (t: Throwable) {
            runCatching { Files.deleteIfExists(tmp) }
            throw t
        }
    }
}
