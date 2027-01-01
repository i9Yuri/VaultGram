package com.vaultgram.platform

import android.content.ContentResolver
import android.content.Context
import android.net.Uri
import android.os.ParcelFileDescriptor
import android.provider.DocumentsContract
import android.provider.OpenableColumns
import com.vaultgram.core.VaultError
import com.vaultgram.core.VolumeStreaming
import com.vaultgram.transport.SafDocumentMeta
import com.vaultgram.transport.SafStreamProvider
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.FilterOutputStream
import java.io.InputStream
import java.io.OutputStream

/**
 * Implementação de [SafStreamProvider] sobre `ContentResolver` / `ParcelFileDescriptor`
 * operando exclusivamente em streaming com buffer fixo de 1 MiB (adequado para arquivos >2 GB).
 */
class AndroidSafStreamProvider(
    private val contentResolver: ContentResolver,
    private val requirePersistedPermission: Boolean = true,
) : SafStreamProvider {

    constructor(
        context: Context,
        requirePersistedPermission: Boolean = true,
    ) : this(context.contentResolver, requirePersistedPermission)

    override fun hasPersistedReadPermission(uri: String): Boolean {
        val parsed = parseUri(uri)
        return contentResolver.persistedUriPermissions.any { perm ->
            perm.isReadPermission && perm.uri == parsed
        }
    }

    override fun hasPersistedWritePermission(uri: String): Boolean {
        val parsed = parseUri(uri)
        return contentResolver.persistedUriPermissions.any { perm ->
            perm.isWritePermission && perm.uri == parsed
        }
    }

    override fun stat(uri: String): SafDocumentMeta {
        val parsed = parseUri(uri)
        if (requirePersistedPermission && !hasPersistedReadPermission(uri)) {
            throw VaultError("saf_permission", "Permissão persistida de leitura ausente para a URI.")
        }
        var displayName = parsed.lastPathSegment ?: "documento"
        var size = -1L
        var lastModifiedNs: Long? = null
        val projection = arrayOf(
            OpenableColumns.DISPLAY_NAME,
            OpenableColumns.SIZE,
            DocumentsContract.Document.COLUMN_LAST_MODIFIED,
        )
        contentResolver.query(parsed, projection, null, null, null)?.use { cursor ->
            if (cursor.moveToFirst()) {
                val nameIdx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                if (nameIdx >= 0 && !cursor.isNull(nameIdx)) {
                    displayName = cursor.getString(nameIdx)
                }
                val sizeIdx = cursor.getColumnIndex(OpenableColumns.SIZE)
                if (sizeIdx >= 0 && !cursor.isNull(sizeIdx)) {
                    size = cursor.getLong(sizeIdx)
                }
                val modIdx = cursor.getColumnIndex(DocumentsContract.Document.COLUMN_LAST_MODIFIED)
                if (modIdx >= 0 && !cursor.isNull(modIdx)) {
                    val millis = cursor.getLong(modIdx)
                    if (millis > 0L) {
                        lastModifiedNs = millis * 1_000_000L
                    }
                }
            }
        }
        if (size < 0L) {
            size = contentResolver.openFileDescriptor(parsed, "r")?.use { pfd ->
                pfd.statSize
            } ?: -1L
        }
        val mimeType = contentResolver.getType(parsed)
        return SafDocumentMeta(
            uri = uri,
            displayName = displayName,
            size = size.coerceAtLeast(0L),
            mimeType = mimeType,
            lastModifiedNs = lastModifiedNs,
        )
    }

    override fun openInputStream(uri: String): InputStream {
        val parsed = parseUri(uri)
        if (requirePersistedPermission && !hasPersistedReadPermission(uri)) {
            throw VaultError("saf_permission", "Permissão persistida de leitura ausente para a URI.")
        }
        val pfd = contentResolver.openFileDescriptor(parsed, "r")
            ?: throw VaultError("saf_io", "Não foi possível abrir o arquivo para leitura em streaming.")
        return BufferedInputStream(ParcelFileDescriptor.AutoCloseInputStream(pfd), BUFFER_SIZE)
    }

    override fun openOutputStream(uri: String): OutputStream {
        val parsed = parseUri(uri)
        if (requirePersistedPermission && !hasPersistedWritePermission(uri)) {
            throw VaultError("saf_permission", "Permissão persistida de escrita ausente para a URI.")
        }
        val pfd = contentResolver.openFileDescriptor(parsed, "wt")
            ?: contentResolver.openFileDescriptor(parsed, "w")
            ?: throw VaultError("saf_io", "Não foi possível abrir o arquivo para escrita em streaming.")
        val rawOut = FsyncAutoCloseOutputStream(pfd)
        return BufferedOutputStream(rawOut, BUFFER_SIZE)
    }

    private fun parseUri(uri: String): Uri {
        if (uri.isBlank()) {
            throw VaultError("saf_uri", "URI SAF vazia.")
        }
        return Uri.parse(uri)
    }

    private class FsyncAutoCloseOutputStream(
        private val pfd: ParcelFileDescriptor,
    ) : FilterOutputStream(ParcelFileDescriptor.AutoCloseOutputStream(pfd)) {
        private var closed = false

        override fun close() {
            if (closed) return
            closed = true
            try {
                flush()
                runCatching { pfd.fileDescriptor.sync() }
            } finally {
                super.close()
            }
        }
    }

    companion object {
        const val BUFFER_SIZE: Int = VolumeStreaming.DEFAULT_BUFFER_SIZE // 1 MiB

        fun copyStreaming(
            input: InputStream,
            output: OutputStream,
            bufferSize: Int = BUFFER_SIZE,
            onProgress: ((Long) -> Unit)? = null,
        ): Long {
            require(bufferSize > 0) { "bufferSize deve ser > 0" }
            val buffer = ByteArray(bufferSize)
            var total = 0L
            while (true) {
                val read = input.read(buffer)
                if (read < 0) break
                if (read == 0) continue
                output.write(buffer, 0, read)
                total += read.toLong()
                onProgress?.invoke(total)
            }
            output.flush()
            return total
        }
    }
}
