package com.vaultgram.transport

/**
 * Codec JSON RFC 8259 sem dependências externas para comunicação com a TDLib 1.8.72.
 * Preserva inteiros de 64 bits (`Long`) sem passar por `Double`, evitando perda de precisão
 * em `chat_id` e `message_id` (`server_id << 20`).
 */
sealed class TdJsonValue

data class TdJsonObject(val fields: Map<String, TdJsonValue>) : TdJsonValue() {
    val type: String?
        get() = stringOrNull("@type")

    operator fun get(key: String): TdJsonValue? = fields[key]

    fun containsKey(key: String): Boolean = key in fields

    fun stringOrNull(key: String): String? = (fields[key] as? TdJsonString)?.value

    fun longOrNull(key: String): Long? = (fields[key] as? TdJsonLong)?.value

    fun intOrNull(key: String): Int? = longOrNull(key)?.let { v ->
        if (v in Int.MIN_VALUE.toLong()..Int.MAX_VALUE.toLong()) v.toInt() else null
    }

    fun boolOrNull(key: String): Boolean? = (fields[key] as? TdJsonBool)?.value

    fun objOrNull(key: String): TdJsonObject? = fields[key] as? TdJsonObject

    fun arrayOrNull(key: String): TdJsonArray? = fields[key] as? TdJsonArray

    fun withField(key: String, value: TdJsonValue): TdJsonObject {
        val next = LinkedHashMap<String, TdJsonValue>(fields.size + 1)
        next.putAll(fields)
        next[key] = value
        return TdJsonObject(next)
    }
}

data class TdJsonArray(val elements: List<TdJsonValue>) : TdJsonValue()

data class TdJsonString(val value: String) : TdJsonValue()

data class TdJsonLong(val value: Long) : TdJsonValue()

data class TdJsonDouble(val value: Double) : TdJsonValue()

data class TdJsonBool(val value: Boolean) : TdJsonValue()

data object TdJsonNull : TdJsonValue()

fun tdJsonObject(vararg pairs: Pair<String, TdJsonValue>): TdJsonObject {
    val map = LinkedHashMap<String, TdJsonValue>(pairs.size)
    for ((k, v) in pairs) {
        map[k] = v
    }
    return TdJsonObject(map)
}

object TdJson {
    fun parse(raw: String): TdJsonValue {
        val parser = Parser(raw)
        val value = parser.parseValue()
        parser.skipWhitespace()
        if (!parser.isAtEnd()) {
            throw IllegalArgumentException("Conteúdo extra após JSON da TDLib.")
        }
        return value
    }

    fun parseObject(raw: String): TdJsonObject =
        parse(raw) as? TdJsonObject ?: throw IllegalArgumentException("Esperado objeto JSON da TDLib.")

    fun encode(value: TdJsonValue): String {
        val sb = StringBuilder(128)
        writeValue(sb, value)
        return sb.toString()
    }

    private fun writeValue(sb: StringBuilder, value: TdJsonValue) {
        when (value) {
            is TdJsonNull -> sb.append("null")
            is TdJsonBool -> sb.append(if (value.value) "true" else "false")
            is TdJsonLong -> sb.append(value.value)
            is TdJsonDouble -> {
                require(value.value.isFinite()) { "Número não finito no JSON da TDLib." }
                sb.append(value.value)
            }
            is TdJsonString -> writeString(sb, value.value)
            is TdJsonArray -> {
                sb.append('[')
                for (i in value.elements.indices) {
                    if (i > 0) sb.append(',')
                    writeValue(sb, value.elements[i])
                }
                sb.append(']')
            }
            is TdJsonObject -> {
                sb.append('{')
                var first = true
                for ((k, v) in value.fields) {
                    if (!first) sb.append(',')
                    first = false
                    writeString(sb, k)
                    sb.append(':')
                    writeValue(sb, v)
                }
                sb.append('}')
            }
        }
    }

    private fun writeString(sb: StringBuilder, text: String) {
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
                        sb.append("\\u")
                        sb.append(code.toString(16).padStart(4, '0'))
                    } else {
                        sb.append(ch)
                    }
                }
            }
        }
        sb.append('"')
    }

    private class Parser(private val src: String) {
        private var pos = 0

        fun isAtEnd(): Boolean = pos >= src.length

        fun skipWhitespace() {
            while (pos < src.length) {
                when (src[pos]) {
                    ' ', '\t', '\r', '\n' -> pos++
                    else -> return
                }
            }
        }

        fun parseValue(): TdJsonValue {
            skipWhitespace()
            if (isAtEnd()) throw IllegalArgumentException("JSON truncado.")
            return when (val ch = src[pos]) {
                '{' -> parseObject()
                '[' -> parseArray()
                '"' -> TdJsonString(parseString())
                't' -> parseLiteral("true", TdJsonBool(true))
                'f' -> parseLiteral("false", TdJsonBool(false))
                'n' -> parseLiteral("null", TdJsonNull)
                '-', in '0'..'9' -> parseNumber()
                else -> throw IllegalArgumentException("Caractere inesperado '$ch' na posição $pos.")
            }
        }

        private fun parseLiteral(expected: String, result: TdJsonValue): TdJsonValue {
            if (!src.startsWith(expected, pos)) {
                throw IllegalArgumentException("Literal JSON inválido na posição $pos.")
            }
            pos += expected.length
            return result
        }

        private fun parseObject(): TdJsonObject {
            pos++ // '{'
            skipWhitespace()
            val fields = LinkedHashMap<String, TdJsonValue>()
            if (!isAtEnd() && src[pos] == '}') {
                pos++
                return TdJsonObject(fields)
            }
            while (true) {
                skipWhitespace()
                if (isAtEnd() || src[pos] != '"') {
                    throw IllegalArgumentException("Chave de objeto esperada na posição $pos.")
                }
                val key = parseString()
                skipWhitespace()
                if (isAtEnd() || src[pos] != ':') {
                    throw IllegalArgumentException("':' esperado após chave na posição $pos.")
                }
                pos++
                val value = parseValue()
                fields[key] = value
                skipWhitespace()
                if (isAtEnd()) throw IllegalArgumentException("Objeto JSON não fechado.")
                when (src[pos]) {
                    ',' -> pos++
                    '}' -> {
                        pos++
                        return TdJsonObject(fields)
                    }
                    else -> throw IllegalArgumentException("',' ou '}' esperado na posição $pos.")
                }
            }
        }

        private fun parseArray(): TdJsonArray {
            pos++ // '['
            skipWhitespace()
            val items = ArrayList<TdJsonValue>()
            if (!isAtEnd() && src[pos] == ']') {
                pos++
                return TdJsonArray(items)
            }
            while (true) {
                items.add(parseValue())
                skipWhitespace()
                if (isAtEnd()) throw IllegalArgumentException("Array JSON não fechado.")
                when (src[pos]) {
                    ',' -> pos++
                    ']' -> {
                        pos++
                        return TdJsonArray(items)
                    }
                    else -> throw IllegalArgumentException("',' ou ']' esperado na posição $pos.")
                }
            }
        }

        private fun parseString(): String {
            pos++ // '"'
            val sb = StringBuilder()
            while (pos < src.length) {
                val ch = src[pos++]
                when (ch) {
                    '"' -> return sb.toString()
                    '\\' -> {
                        if (pos >= src.length) throw IllegalArgumentException("Escape truncado.")
                        when (val esc = src[pos++]) {
                            '"', '\\', '/' -> sb.append(esc)
                            'b' -> sb.append('\b')
                            'f' -> sb.append('\u000C')
                            'n' -> sb.append('\n')
                            'r' -> sb.append('\r')
                            't' -> sb.append('\t')
                            'u' -> {
                                if (pos + 4 > src.length) {
                                    throw IllegalArgumentException("Escape unicode truncado.")
                                }
                                val hex = src.substring(pos, pos + 4)
                                sb.append(hex.toInt(16).toChar())
                                pos += 4
                            }
                            else -> throw IllegalArgumentException("Escape inválido '\\$esc'.")
                        }
                    }
                    else -> sb.append(ch)
                }
            }
            throw IllegalArgumentException("String JSON não fechada.")
        }

        private fun parseNumber(): TdJsonValue {
            val start = pos
            var isFloat = false
            if (src[pos] == '-') pos++
            while (pos < src.length && src[pos] in '0'..'9') pos++
            if (pos < src.length && src[pos] == '.') {
                isFloat = true
                pos++
                while (pos < src.length && src[pos] in '0'..'9') pos++
            }
            if (pos < src.length && (src[pos] == 'e' || src[pos] == 'E')) {
                isFloat = true
                pos++
                if (pos < src.length && (src[pos] == '+' || src[pos] == '-')) pos++
                while (pos < src.length && src[pos] in '0'..'9') pos++
            }
            val token = src.substring(start, pos)
            if (isFloat) {
                val value = token.toDoubleOrNull()
                    ?: throw IllegalArgumentException("Número inválido '$token'.")
                if (!value.isFinite()) {
                    throw IllegalArgumentException("Número não finito '$token'.")
                }
                return TdJsonDouble(value)
            }
            val longVal = token.toLongOrNull()
            return if (longVal != null) {
                TdJsonLong(longVal)
            } else {
                TdJsonDouble(token.toDouble())
            }
        }
    }
}
