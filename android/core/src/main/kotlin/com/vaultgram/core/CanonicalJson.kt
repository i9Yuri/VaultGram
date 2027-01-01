package com.vaultgram.core

import java.math.BigInteger
import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.charset.CodingErrorAction

sealed interface JsonValue

data object JsonNull : JsonValue

data class JsonBool(val value: Boolean) : JsonValue

data class JsonInt(val value: Long) : JsonValue {
    init {
        if (value == Long.MIN_VALUE) {
            throw VaultError("integrity", "Inteiro fora do intervalo de 64 bits.")
        }
    }
}

data class JsonString(val value: String) : JsonValue {
    init {
        if (hasIsolatedSurrogate(value)) {
            throw VaultError("integrity", "Surrogate isolado proibido em JSON canônico.")
        }
    }
}

data class JsonArray(val elements: List<JsonValue>) : JsonValue

data class JsonObject(val fields: Map<String, JsonValue>) : JsonValue {
    operator fun get(key: String): JsonValue? = fields[key]

    fun containsKey(key: String): Boolean = fields.containsKey(key)

    fun requireString(key: String): String {
        val value = fields[key]
        if (value is JsonString) return value.value
        throw VaultError("integrity", "Campo '$key' deve ser string.")
    }

    fun getStringOrNull(key: String): String? = when (val value = fields[key]) {
        null, JsonNull -> null
        is JsonString -> value.value
        else -> throw VaultError("integrity", "Campo '$key' deve ser string ou null.")
    }

    fun requireLong(key: String): Long {
        val value = fields[key]
        if (value is JsonInt) return value.value
        throw VaultError("integrity", "Campo '$key' deve ser inteiro.")
    }

    fun getLongOrNull(key: String): Long? = when (val value = fields[key]) {
        null, JsonNull -> null
        is JsonInt -> value.value
        else -> throw VaultError("integrity", "Campo '$key' deve ser inteiro ou null.")
    }

    fun requireBool(key: String): Boolean {
        val value = fields[key]
        if (value is JsonBool) return value.value
        throw VaultError("integrity", "Campo '$key' deve ser booleano.")
    }

    fun requireObject(key: String): JsonObject {
        val value = fields[key]
        if (value is JsonObject) return value
        throw VaultError("integrity", "Campo '$key' deve ser objeto.")
    }

    fun getObjectOrNull(key: String): JsonObject? = when (val value = fields[key]) {
        null, JsonNull -> null
        is JsonObject -> value
        else -> throw VaultError("integrity", "Campo '$key' deve ser objeto ou null.")
    }

    fun requireArray(key: String): JsonArray {
        val value = fields[key]
        if (value is JsonArray) return value
        throw VaultError("integrity", "Campo '$key' deve ser array.")
    }

    fun deepCopy(): JsonObject = copyJsonObject(this)
}

fun hasIsolatedSurrogate(text: String): Boolean {
    var i = 0
    val len = text.length
    while (i < len) {
        val ch = text[i]
        if (Character.isHighSurrogate(ch)) {
            if (i + 1 >= len || !Character.isLowSurrogate(text[i + 1])) {
                return true
            }
            i += 2
        } else if (Character.isLowSurrogate(ch)) {
            return true
        } else {
            i += 1
        }
    }
    return false
}

fun isAsciiString(text: String): Boolean {
    for (ch in text) {
        if (ch.code >= 0x80) return false
    }
    return true
}

internal fun copyJsonValue(value: JsonValue): JsonValue = when (value) {
    JsonNull, is JsonBool, is JsonInt, is JsonString -> value
    is JsonArray -> JsonArray(value.elements.map(::copyJsonValue))
    is JsonObject -> copyJsonObject(value)
}

internal fun copyJsonObject(obj: JsonObject): JsonObject {
    val copied = LinkedHashMap<String, JsonValue>(obj.fields.size)
    for ((k, v) in obj.fields) {
        copied[k] = copyJsonValue(v)
    }
    return JsonObject(copied)
}

object CanonicalJson {
    private const val MAX_DEPTH = 128
    private val MAX_INT64_BOUND = BigInteger.valueOf(Long.MAX_VALUE)

    fun decode(raw: ByteArray): JsonObject {
        if (raw.isEmpty() || raw.size > MAX_METADATA_BYTES) {
            throw VaultError("integrity", "Tamanho do documento JSON fora dos limites.")
        }
        if (raw.size >= 3 &&
            raw[0] == 0xEF.toByte() &&
            raw[1] == 0xBB.toByte() &&
            raw[2] == 0xBF.toByte()
        ) {
            throw VaultError("integrity", "BOM UTF-8 não permitido em JSON canônico.")
        }
        val text = try {
            Charsets.UTF_8.newDecoder()
                .onMalformedInput(CodingErrorAction.REPORT)
                .onUnmappableCharacter(CodingErrorAction.REPORT)
                .decode(ByteBuffer.wrap(raw))
                .toString()
        } catch (_: CharacterCodingException) {
            throw VaultError("integrity", "UTF-8 inválido no documento JSON.")
        }
        return parseRoot(text)
    }

    fun decode(raw: String): JsonObject {
        if (hasIsolatedSurrogate(raw)) {
            throw VaultError("integrity", "Surrogate isolado proibido em JSON canônico.")
        }
        val byteLen = utf8ByteLength(raw)
        if (byteLen == 0 || byteLen > MAX_METADATA_BYTES) {
            throw VaultError("integrity", "Tamanho do documento JSON fora dos limites.")
        }
        if (raw.startsWith('\uFEFF')) {
            throw VaultError("integrity", "BOM UTF-8 não permitido em JSON canônico.")
        }
        return parseRoot(raw)
    }

    fun encode(obj: JsonObject): String {
        val sb = StringBuilder()
        writeObjectSorted(sb, obj)
        return sb.toString()
    }

    fun encodeBytes(obj: JsonObject): ByteArray {
        val bytes = encode(obj).toByteArray(Charsets.UTF_8)
        if (bytes.size > MAX_METADATA_BYTES) {
            throw VaultError("metadata_size", "Documento canônico excede o limite de 16 MiB.")
        }
        return bytes
    }

    fun encodeOrdered(entries: List<Pair<String, JsonValue>>): String {
        val sb = StringBuilder()
        sb.append('{')
        val seen = HashSet<String>(entries.size)
        for ((index, pair) in entries.withIndex()) {
            val (key, value) = pair
            if (!isAsciiString(key) || hasIsolatedSurrogate(key)) {
                throw VaultError("integrity", "Chave JSON não ASCII proibida.")
            }
            if (!seen.add(key)) {
                throw VaultError("integrity", "Chave JSON duplicada: $key.")
            }
            if (index > 0) sb.append(',')
            writeString(sb, key)
            sb.append(':')
            writeValue(sb, value)
        }
        sb.append('}')
        return sb.toString()
    }

    private fun utf8ByteLength(text: String): Int {
        var total = 0
        var i = 0
        while (i < text.length) {
            val cp = text.codePointAt(i)
            total += when {
                cp <= 0x7F -> 1
                cp <= 0x7FF -> 2
                cp <= 0xFFFF -> 3
                else -> 4
            }
            if (total > MAX_METADATA_BYTES) return total
            i += Character.charCount(cp)
        }
        return total
    }

    private fun writeValue(sb: StringBuilder, value: JsonValue) {
        when (value) {
            JsonNull -> sb.append("null")
            is JsonBool -> sb.append(if (value.value) "true" else "false")
            is JsonInt -> {
                if (value.value == Long.MIN_VALUE) {
                    throw VaultError("integrity", "Inteiro fora do intervalo de 64 bits.")
                }
                sb.append(value.value)
            }
            is JsonString -> writeString(sb, value.value)
            is JsonArray -> {
                sb.append('[')
                for ((index, item) in value.elements.withIndex()) {
                    if (index > 0) sb.append(',')
                    writeValue(sb, item)
                }
                sb.append(']')
            }
            is JsonObject -> writeObjectSorted(sb, value)
        }
    }

    private fun writeObjectSorted(sb: StringBuilder, obj: JsonObject) {
        for (key in obj.fields.keys) {
            if (!isAsciiString(key) || hasIsolatedSurrogate(key)) {
                throw VaultError("integrity", "Chave JSON não ASCII proibida.")
            }
        }
        val sortedKeys = obj.fields.keys.sorted()
        sb.append('{')
        for ((index, key) in sortedKeys.withIndex()) {
            if (index > 0) sb.append(',')
            writeString(sb, key)
            sb.append(':')
            writeValue(sb, obj.fields.getValue(key))
        }
        sb.append('}')
    }

    private fun writeString(sb: StringBuilder, text: String) {
        if (hasIsolatedSurrogate(text)) {
            throw VaultError("integrity", "Surrogate isolado proibido em JSON canônico.")
        }
        sb.append('"')
        for (ch in text) {
            when (ch) {
                '"' -> sb.append("\\\"")
                '\\' -> sb.append("\\\\")
                '\b' -> sb.append("\\b")
                '\u000C' -> sb.append("\\f")
                '\n' -> sb.append("\\n")
                '\r' -> sb.append("\\r")
                '\t' -> sb.append("\\t")
                else -> {
                    val code = ch.code
                    if (code in 0x00..0x1F) {
                        sb.append("\\u00")
                        sb.append(HEX_DIGITS[(code ushr 4) and 0xF])
                        sb.append(HEX_DIGITS[code and 0xF])
                    } else {
                        sb.append(ch)
                    }
                }
            }
        }
        sb.append('"')
    }

    private const val HEX_DIGITS = "0123456789abcdef"

    private fun parseRoot(text: String): JsonObject {
        val parser = Parser(text)
        parser.skipWhitespace()
        if (parser.isEof() || parser.peek() != '{') {
            throw VaultError("integrity", "A raiz do JSON canônico deve ser um objeto.")
        }
        val obj = parser.parseObject(depth = 1)
        parser.skipWhitespace()
        if (!parser.isEof()) {
            throw VaultError("integrity", "JSON inválido.")
        }
        return obj
    }

    private class Parser(private val text: String) {
        private var pos = 0

        fun isEof(): Boolean = pos >= text.length

        fun peek(): Char = text[pos]

        fun skipWhitespace() {
            while (pos < text.length) {
                when (text[pos]) {
                    ' ', '\t', '\n', '\r' -> pos++
                    else -> return
                }
            }
        }

        private fun expect(ch: Char) {
            if (isEof() || text[pos] != ch) {
                throw VaultError("integrity", "JSON inválido.")
            }
            pos++
        }

        private fun parseValue(depth: Int): JsonValue {
            if (depth > MAX_DEPTH) {
                throw VaultError("integrity", "JSON inválido.")
            }
            skipWhitespace()
            if (isEof()) {
                throw VaultError("integrity", "JSON inválido.")
            }
            return when (val ch = text[pos]) {
                '{' -> parseObject(depth + 1)
                '[' -> parseArray(depth + 1)
                '"' -> JsonString(parseString())
                't' -> {
                    consumeLiteral("true")
                    JsonBool(true)
                }
                'f' -> {
                    consumeLiteral("false")
                    JsonBool(false)
                }
                'n' -> {
                    consumeLiteral("null")
                    JsonNull
                }
                '-', in '0'..'9' -> JsonInt(parseInt())
                else -> {
                    if (ch == 'N' || ch == 'I') {
                        throw VaultError("integrity", "Constantes numéricas não finitas são proibidas.")
                    }
                    throw VaultError("integrity", "JSON inválido.")
                }
            }
        }

        private fun consumeLiteral(literal: String) {
            if (!text.startsWith(literal, pos)) {
                throw VaultError("integrity", "JSON inválido.")
            }
            pos += literal.length
        }

        fun parseObject(depth: Int): JsonObject {
            if (depth > MAX_DEPTH) {
                throw VaultError("integrity", "JSON inválido.")
            }
            expect('{')
            skipWhitespace()
            val map = LinkedHashMap<String, JsonValue>()
            if (!isEof() && text[pos] == '}') {
                pos++
                return JsonObject(map)
            }
            while (true) {
                skipWhitespace()
                if (isEof() || text[pos] != '"') {
                    throw VaultError("integrity", "JSON inválido.")
                }
                val key = parseString()
                if (!isAsciiString(key) || hasIsolatedSurrogate(key)) {
                    throw VaultError("integrity", "Chave JSON não ASCII proibida.")
                }
                if (map.containsKey(key)) {
                    throw VaultError("integrity", "Chave JSON duplicada: $key.")
                }
                skipWhitespace()
                expect(':')
                val value = parseValue(depth)
                map[key] = value
                skipWhitespace()
                if (isEof()) {
                    throw VaultError("integrity", "JSON inválido.")
                }
                when (text[pos]) {
                    ',' -> pos++
                    '}' -> {
                        pos++
                        return JsonObject(map)
                    }
                    else -> throw VaultError("integrity", "JSON inválido.")
                }
            }
        }

        private fun parseArray(depth: Int): JsonArray {
            if (depth > MAX_DEPTH) {
                throw VaultError("integrity", "JSON inválido.")
            }
            expect('[')
            skipWhitespace()
            val items = ArrayList<JsonValue>()
            if (!isEof() && text[pos] == ']') {
                pos++
                return JsonArray(items)
            }
            while (true) {
                items.add(parseValue(depth))
                skipWhitespace()
                if (isEof()) {
                    throw VaultError("integrity", "JSON inválido.")
                }
                when (text[pos]) {
                    ',' -> pos++
                    ']' -> {
                        pos++
                        return JsonArray(items)
                    }
                    else -> throw VaultError("integrity", "JSON inválido.")
                }
            }
        }

        private fun parseString(): String {
            expect('"')
            val sb = StringBuilder()
            while (pos < text.length) {
                val ch = text[pos++]
                when {
                    ch == '"' -> return sb.toString()
                    ch.code in 0x00..0x1F -> throw VaultError("integrity", "JSON inválido.")
                    ch == '\\' -> {
                        if (isEof()) throw VaultError("integrity", "JSON inválido.")
                        when (val esc = text[pos++]) {
                            '"' -> sb.append('"')
                            '\\' -> sb.append('\\')
                            '/' -> sb.append('/')
                            'b' -> sb.append('\b')
                            'f' -> sb.append('\u000C')
                            'n' -> sb.append('\n')
                            'r' -> sb.append('\r')
                            't' -> sb.append('\t')
                            'u' -> {
                                val codeUnit = parseHex4()
                                if (Character.isHighSurrogate(codeUnit)) {
                                    if (pos + 6 > text.length ||
                                        text[pos] != '\\' ||
                                        text[pos + 1] != 'u'
                                    ) {
                                        throw VaultError(
                                            "integrity",
                                            "Surrogate isolado proibido em JSON canônico.",
                                        )
                                    }
                                    pos += 2
                                    val lowUnit = parseHex4()
                                    if (!Character.isLowSurrogate(lowUnit)) {
                                        throw VaultError(
                                            "integrity",
                                            "Surrogate isolado proibido em JSON canônico.",
                                        )
                                    }
                                    sb.append(codeUnit)
                                    sb.append(lowUnit)
                                } else if (Character.isLowSurrogate(codeUnit)) {
                                    throw VaultError(
                                        "integrity",
                                        "Surrogate isolado proibido em JSON canônico.",
                                    )
                                } else {
                                    sb.append(codeUnit)
                                }
                            }
                            else -> throw VaultError("integrity", "JSON inválido.")
                        }
                    }
                    Character.isHighSurrogate(ch) -> {
                        if (pos >= text.length || !Character.isLowSurrogate(text[pos])) {
                            throw VaultError(
                                "integrity",
                                "Surrogate isolado proibido em JSON canônico.",
                            )
                        }
                        sb.append(ch)
                        sb.append(text[pos++])
                    }
                    Character.isLowSurrogate(ch) -> {
                        throw VaultError(
                            "integrity",
                            "Surrogate isolado proibido em JSON canônico.",
                        )
                    }
                    else -> sb.append(ch)
                }
            }
            throw VaultError("integrity", "JSON inválido.")
        }

        private fun parseHex4(): Char {
            if (pos + 4 > text.length) {
                throw VaultError("integrity", "JSON inválido.")
            }
            var value = 0
            for (i in 0 until 4) {
                val c = text[pos++]
                val digit = when (c) {
                    in '0'..'9' -> c - '0'
                    in 'a'..'f' -> c - 'a' + 10
                    in 'A'..'F' -> c - 'A' + 10
                    else -> throw VaultError("integrity", "JSON inválido.")
                }
                value = (value shl 4) or digit
            }
            return value.toChar()
        }

        private fun parseInt(): Long {
            val start = pos
            if (text[pos] == '-') {
                pos++
                if (isEof()) throw VaultError("integrity", "JSON inválido.")
            }
            if (text[pos] == '0') {
                pos++
                if (pos < text.length && text[pos] in '0'..'9') {
                    throw VaultError("integrity", "JSON inválido.")
                }
            } else if (text[pos] in '1'..'9') {
                while (pos < text.length && text[pos] in '0'..'9') {
                    pos++
                }
            } else {
                throw VaultError("integrity", "JSON inválido.")
            }
            if (pos < text.length) {
                val next = text[pos]
                if (next == '.' || next == 'e' || next == 'E') {
                    throw VaultError("integrity", "Números decimais ou com expoente são proibidos.")
                }
            }
            val token = text.substring(start, pos)
            if (token == "-0") {
                throw VaultError("integrity", "Número -0 proibido em JSON canônico.")
            }
            val absDigits = if (token.startsWith('-')) token.substring(1) else token
            if (absDigits.length > 19) {
                throw VaultError("integrity", "Inteiro fora do intervalo de 64 bits.")
            }
            if (absDigits.length == 19) {
                val big = BigInteger(absDigits)
                if (big > MAX_INT64_BOUND) {
                    throw VaultError("integrity", "Inteiro fora do intervalo de 64 bits.")
                }
            }
            val value = token.toLong()
            if (value == Long.MIN_VALUE) {
                throw VaultError("integrity", "Inteiro fora do intervalo de 64 bits.")
            }
            return value
        }
    }
}
