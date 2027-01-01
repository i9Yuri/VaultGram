package com.vaultgram.core

data class ManifestVolume(
    val index: Int,
    val size: Long,
    val sha256: String?,
    val chat: Long,
    val msg: Long,
    val uid: String,
) {
    fun toJsonObject(): JsonObject = JsonObject(
        mapOf(
            "i" to JsonInt(index.toLong()),
            "size" to JsonInt(size),
            "sha256" to (sha256?.let(::JsonString) ?: JsonNull),
            "chat" to JsonInt(chat),
            "msg" to JsonInt(msg),
            "uid" to JsonString(uid),
        ),
    )
}

data class ManifestV1(
    val v: Int = 1,
    val type: String = "file",
    val id: String,
    val size: Long,
    val sha256: String?,
    val volumeSize: Long,
    val volumes: List<ManifestVolume>,
    val hasName: Boolean = false,
    val name: String? = null,
    val hasParent: Boolean = false,
    val parent: String? = null,
    val hasMime: Boolean = false,
    val mime: String? = null,
    val hasCreated: Boolean = false,
    val created: Long? = null,
    val hasSrcCreatedNs: Boolean = false,
    val srcCreatedNs: Long? = null,
    val hasSrcModifiedNs: Boolean = false,
    val srcModifiedNs: Long? = null,
    val storage: String? = null,
    val importKey: String? = null,
    val importNs: String? = null,
    val hasTelegramDate: Boolean = false,
    val telegramDate: Long? = null,
) {
    fun toJsonObject(): JsonObject {
        val map = LinkedHashMap<String, JsonValue>()
        map["v"] = JsonInt(v.toLong())
        map["type"] = JsonString(type)
        map["id"] = JsonString(id)
        map["size"] = JsonInt(size)
        map["sha256"] = sha256?.let(::JsonString) ?: JsonNull
        map["volume_size"] = JsonInt(volumeSize)
        map["volumes"] = JsonArray(volumes.map { it.toJsonObject() })
        if (hasName || name != null) map["name"] = name?.let(::JsonString) ?: JsonNull
        if (hasParent) map["parent"] = parent?.let(::JsonString) ?: JsonNull
        if (hasMime) map["mime"] = mime?.let(::JsonString) ?: JsonNull
        if (hasCreated) map["created"] = created?.let(::JsonInt) ?: JsonNull
        if (hasSrcCreatedNs) map["src_created_ns"] = srcCreatedNs?.let(::JsonInt) ?: JsonNull
        if (hasSrcModifiedNs) map["src_modified_ns"] = srcModifiedNs?.let(::JsonInt) ?: JsonNull
        if (storage != null) map["storage"] = JsonString(storage)
        if (importKey != null) map["import_key"] = JsonString(importKey)
        if (importNs != null) map["import_ns"] = JsonString(importNs)
        if (hasTelegramDate) map["telegram_date"] = telegramDate?.let(::JsonInt) ?: JsonNull
        return JsonObject(map)
    }

    companion object {
        private val REQUIRED_KEYS = listOf("v", "type", "id", "size", "sha256", "volume_size", "volumes")
        private const val MAX_TELEGRAM_DATE = 1L shl 31

        fun validateJson(raw: JsonObject, chatId: Long? = null) {
            val v = raw["v"]
            val type = raw["type"]
            if (v !is JsonInt || v.value != 1L || type !is JsonString || type.value != "file") {
                throw VaultError("integrity", "Versão ou tipo de manifesto inválido.")
            }
            for (key in REQUIRED_KEYS) {
                if (!raw.containsKey(key)) {
                    throw VaultError("integrity", "Campos obrigatórios ausentes no manifesto.")
                }
            }
            val nodeId = raw["id"]
            val sizeVal = raw["size"]
            val digestVal = raw["sha256"]
            val limitVal = raw["volume_size"]
            val volumesVal = raw["volumes"]
            val hasStorage = raw.containsKey("storage")
            val storageVal = raw["storage"]
            val single = storageVal is JsonString && storageVal.value == "telegram"
            val imported = raw.containsKey("import_key")

            if (
                nodeId !is JsonString || !isId(nodeId.value) ||
                sizeVal !is JsonInt || sizeVal.value < 0L ||
                limitVal !is JsonInt || limitVal.value !in 1L..MAX_VOLUME ||
                volumesVal !is JsonArray ||
                (hasStorage && (!single || !imported))
            ) {
                throw VaultError("integrity", "Estrutura do manifesto inválida.")
            }

            val size = sizeVal.value
            val limit = limitVal.value
            val digestValid = if (single) {
                digestVal == JsonNull
            } else {
                digestVal is JsonString && isHex64(digestVal.value)
            }
            if (!digestValid) {
                throw VaultError("integrity", "Estrutura do manifesto inválida.")
            }

            val expectedVolumeCount = if (single) 1L else planVolumeCount(size, limit)
            if (volumesVal.elements.size.toLong() != expectedVolumeCount) {
                throw VaultError("integrity", "Estrutura do manifesto inválida.")
            }

            if (imported) {
                val importKeyVal = raw["import_key"]
                val importNsVal = raw["import_ns"]
                val tgDateVal = raw["telegram_date"]
                val tgDateValid = tgDateVal == null ||
                    tgDateVal == JsonNull ||
                    (tgDateVal is JsonInt && tgDateVal.value > 0L && tgDateVal.value < MAX_TELEGRAM_DATE)
                if (
                    importKeyVal !is JsonString || !isHex64(importKeyVal.value) ||
                    importNsVal !is JsonString || !isNamespace(importNsVal.value) ||
                    !tgDateValid
                ) {
                    throw VaultError("integrity", "Metadados de importação do manifesto inválidos.")
                }
            }

            val seenMsgs = HashSet<Long>(volumesVal.elements.size)
            for ((index, volVal) in volumesVal.elements.withIndex()) {
                if (volVal !is JsonObject) {
                    throw VaultError("integrity", "Volume de manifesto inválido.")
                }
                val volI = volVal["i"]
                val volSize = volVal["size"]
                val volSha = volVal["sha256"]
                val volChat = volVal["chat"]
                val volMsg = volVal["msg"]
                val volUid = volVal["uid"]
                val expectedVolSize = if (single) {
                    size
                } else {
                    minOf(limit, size - index.toLong() * limit)
                }
                val volShaValid = if (single) {
                    volSha == JsonNull
                } else {
                    volSha is JsonString && isHex64(volSha.value)
                }
                if (
                    volI !is JsonInt || volI.value != index.toLong() ||
                    volSize !is JsonInt || volSize.value != expectedVolSize ||
                    !volShaValid ||
                    volChat !is JsonInt || volChat.value == 0L ||
                    (chatId != null && volChat.value != chatId) ||
                    volMsg !is JsonInt || volMsg.value < 1L ||
                    !seenMsgs.add(volMsg.value) ||
                    volUid !is JsonString || volUid.value.isEmpty()
                ) {
                    throw VaultError("integrity", "Referência de volume no manifesto inválida.")
                }
            }

            for (key in listOf("src_created_ns", "src_modified_ns")) {
                val ts = raw[key]
                if (ts != null && ts != JsonNull && !isInt64(ts)) {
                    throw VaultError("integrity", "Timestamp de origem no manifesto inválido.")
                }
            }
        }

        fun fromJson(raw: JsonObject, chatId: Long? = null): ManifestV1 {
            validateJson(raw, chatId = chatId)
            val volumes = raw.requireArray("volumes").elements.map { elem ->
                val obj = elem as JsonObject
                ManifestVolume(
                    index = obj.requireLong("i").toInt(),
                    size = obj.requireLong("size"),
                    sha256 = obj.getStringOrNull("sha256"),
                    chat = obj.requireLong("chat"),
                    msg = obj.requireLong("msg"),
                    uid = obj.requireString("uid"),
                )
            }
            return ManifestV1(
                v = raw.requireLong("v").toInt(),
                type = raw.requireString("type"),
                id = raw.requireString("id"),
                size = raw.requireLong("size"),
                sha256 = raw.getStringOrNull("sha256"),
                volumeSize = raw.requireLong("volume_size"),
                volumes = volumes,
                hasName = raw.containsKey("name"),
                name = raw.getStringOrNull("name"),
                hasParent = raw.containsKey("parent"),
                parent = raw.getStringOrNull("parent"),
                hasMime = raw.containsKey("mime"),
                mime = raw.getStringOrNull("mime"),
                hasCreated = raw.containsKey("created"),
                created = raw.getLongOrNull("created"),
                hasSrcCreatedNs = raw.containsKey("src_created_ns"),
                srcCreatedNs = raw.getLongOrNull("src_created_ns"),
                hasSrcModifiedNs = raw.containsKey("src_modified_ns"),
                srcModifiedNs = raw.getLongOrNull("src_modified_ns"),
                storage = raw.getStringOrNull("storage"),
                importKey = raw.getStringOrNull("import_key"),
                importNs = raw.getStringOrNull("import_ns"),
                hasTelegramDate = raw.containsKey("telegram_date"),
                telegramDate = raw.getLongOrNull("telegram_date"),
            )
        }

        fun decode(raw: ByteArray, chatId: Long? = null): ManifestV1 =
            fromJson(CanonicalJson.decode(raw), chatId = chatId)

        fun decode(raw: String, chatId: Long? = null): ManifestV1 =
            fromJson(CanonicalJson.decode(raw), chatId = chatId)

        fun encode(manifest: ManifestV1, chatId: Long? = null): String {
            val obj = manifest.toJsonObject()
            validateJson(obj, chatId = chatId)
            return CanonicalJson.encode(obj)
        }

        fun volumeCaptionFor(manifest: JsonObject, index: Int): String {
            val volumes = manifest.requireArray("volumes").elements
            if (index !in volumes.indices) {
                throw VaultError("integrity", "Índice de volume fora dos limites do manifesto.")
            }
            return if (manifest.containsKey("import_key")) {
                copyCaption(
                    namespace = manifest.requireString("import_ns"),
                    nodeId = manifest.requireString("id"),
                    index = index,
                    importKey = manifest.requireString("import_key"),
                )
            } else {
                val vol = volumes[index] as JsonObject
                volumeCaption(
                    uploadUuid = manifest.requireString("id"),
                    index = index,
                    total = volumes.size,
                    sha256 = vol.requireString("sha256"),
                )
            }
        }
    }
}
