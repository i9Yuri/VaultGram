package com.vaultgram.core

import java.io.InputStream
import java.nio.file.Files
import java.nio.file.Path
import java.nio.file.StandardCopyOption
import java.security.MessageDigest

data class VolumeSlice(
    val index: Int,
    val offset: Long,
    val size: Long,
)

data class VolumeDigest(
    val index: Int,
    val size: Long,
    val sha256: String,
)

data class SplitResult(
    val totalSize: Long,
    val sha256: String,
    val volumes: List<VolumeDigest>,
)

fun planVolumeCount(totalSize: Long, volumeSize: Long = MAX_VOLUME): Long {
    require(totalSize >= 0L) { "totalSize deve ser >= 0" }
    require(volumeSize in 1L..MAX_VOLUME) { "volumeSize deve estar em 1..MAX_VOLUME" }
    return if (totalSize == 0L) 0L else ((totalSize - 1L) / volumeSize) + 1L
}

fun planVolumes(totalSize: Long, volumeSize: Long = MAX_VOLUME): List<VolumeSlice> {
    val count = planVolumeCount(totalSize, volumeSize)
    val result = ArrayList<VolumeSlice>(count.toInt())
    var offset = 0L
    for (i in 0L until count) {
        val size = minOf(volumeSize, totalSize - offset)
        result.add(VolumeSlice(index = i.toInt(), offset = offset, size = size))
        offset += size
    }
    return result
}

fun sha256Stream(input: InputStream, bufferSize: Int = CHUNK_SIZE): Pair<Long, String> {
    require(bufferSize > 0) { "bufferSize deve ser > 0" }
    val digest = MessageDigest.getInstance("SHA-256")
    val buffer = ByteArray(bufferSize)
    var total = 0L
    while (true) {
        val read = input.read(buffer)
        if (read < 0) break
        if (read > 0) {
            digest.update(buffer, 0, read)
            total += read.toLong()
        }
    }
    return total to bytesToHex(digest.digest())
}

fun sha256File(path: Path): String {
    Files.newInputStream(path).use { input ->
        return sha256Stream(input).second
    }
}

fun splitStream(
    input: InputStream,
    volumeSize: Long = MAX_VOLUME,
    bufferSize: Int = CHUNK_SIZE,
    onChunk: ((volumeIndex: Int, buffer: ByteArray, offset: Int, length: Int) -> Unit)? = null,
): SplitResult {
    require(volumeSize in 1L..MAX_VOLUME) { "volumeSize deve estar em 1..MAX_VOLUME" }
    require(bufferSize > 0) { "bufferSize deve ser > 0" }
    val totalDigest = MessageDigest.getInstance("SHA-256")
    val volumes = ArrayList<VolumeDigest>()
    val buffer = ByteArray(bufferSize)
    var totalSize = 0L
    var volumeDigest = MessageDigest.getInstance("SHA-256")
    var currentVolumeSize = 0L
    var currentVolumeIndex = 0

    while (true) {
        val remaining = volumeSize - currentVolumeSize
        val toRead = minOf(buffer.size.toLong(), remaining).toInt()
        val read = input.read(buffer, 0, toRead)
        if (read < 0) break
        if (read == 0) continue

        volumeDigest.update(buffer, 0, read)
        totalDigest.update(buffer, 0, read)
        onChunk?.invoke(currentVolumeIndex, buffer, 0, read)
        currentVolumeSize += read.toLong()
        totalSize += read.toLong()

        if (currentVolumeSize == volumeSize) {
            volumes.add(
                VolumeDigest(
                    index = currentVolumeIndex,
                    size = currentVolumeSize,
                    sha256 = bytesToHex(volumeDigest.digest()),
                ),
            )
            currentVolumeIndex++
            currentVolumeSize = 0L
            volumeDigest = MessageDigest.getInstance("SHA-256")
        }
    }

    if (currentVolumeSize > 0L) {
        volumes.add(
            VolumeDigest(
                index = currentVolumeIndex,
                size = currentVolumeSize,
                sha256 = bytesToHex(volumeDigest.digest()),
            ),
        )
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

fun splitFile(src: Path, volumeSize: Long = MAX_VOLUME, outDir: Path): SplitResult {
    require(volumeSize in 1L..MAX_VOLUME) { "volumeSize deve estar em 1..MAX_VOLUME" }
    if (Files.size(src) == 0L) {
        throw VaultError("invalid_state", "arquivo vazio")
    }
    Files.createDirectories(outDir)
    val openStreams = HashMap<Int, java.io.OutputStream>()
    try {
        Files.newInputStream(src).use { input ->
            val result = splitStream(input, volumeSize = volumeSize) { volIndex, buf, off, len ->
                val out = openStreams.getOrPut(volIndex) {
                    val fileName = "%03d.vol".format(volIndex)
                    Files.newOutputStream(outDir.resolve(fileName))
                }
                out.write(buf, off, len)
            }
            return result
        }
    } finally {
        for (stream in openStreams.values) {
            runCatching { stream.close() }
        }
    }
}

fun reassembleFiles(
    parts: List<Pair<VolumeDigest, Path>>,
    dest: Path,
    expectedSha256: String,
): String {
    val tmp = dest.resolveSibling("${dest.fileName}.part")
    val totalDigest = MessageDigest.getInstance("SHA-256")
    val buffer = ByteArray(CHUNK_SIZE)
    try {
        Files.newOutputStream(tmp).use { out ->
            for ((vol, partPath) in parts.sortedBy { it.first.index }) {
                val volDigest = MessageDigest.getInstance("SHA-256")
                var readTotal = 0L
                Files.newInputStream(partPath).use { input ->
                    while (true) {
                        val read = input.read(buffer)
                        if (read < 0) break
                        if (read > 0) {
                            volDigest.update(buffer, 0, read)
                            totalDigest.update(buffer, 0, read)
                            out.write(buffer, 0, read)
                            readTotal += read.toLong()
                        }
                    }
                }
                if (readTotal != vol.size || bytesToHex(volDigest.digest()) != vol.sha256) {
                    throw VaultError("integrity", "volume ${vol.index} corrompido")
                }
            }
        }
        val finalDigest = bytesToHex(totalDigest.digest())
        if (finalDigest != expectedSha256) {
            throw VaultError("integrity", "sha256 total diverge")
        }
        Files.move(tmp, dest, StandardCopyOption.REPLACE_EXISTING)
        return finalDigest
    } catch (t: Throwable) {
        runCatching { Files.deleteIfExists(tmp) }
        throw t
    }
}
