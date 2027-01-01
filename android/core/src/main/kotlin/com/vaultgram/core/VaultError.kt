package com.vaultgram.core

const val STORAGE_PROTOCOL_VERSION: Int = 1
const val SYNC_PROTOCOL_VERSION: Int = 2
const val MAX_VOLUME: Long = 2_000_000_000L
const val MAX_METADATA_BYTES: Int = 16 shl 20
const val MAX_OPS_PER_EVENT: Int = 512
const val MAX_NAME_CODEPOINTS: Int = 255
const val MAX_LABEL_CODEPOINTS: Int = 64
const val MAX_EXTENSION_CODEPOINTS: Int = 16
const val CHUNK_SIZE: Int = 1 shl 20
const val SERVER_ID_UNIT: Long = 1L shl 20
const val TDLIB_CHANNEL_ID_BASE: Long = -1_000_000_000_000L

class VaultError(
    val code: String,
    message: String,
    val retryAfter: Double? = null,
) : RuntimeException(message)
