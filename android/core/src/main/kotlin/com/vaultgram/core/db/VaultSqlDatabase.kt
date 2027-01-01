package com.vaultgram.core.db

import java.io.Closeable

class SqlConstraintException(message: String, cause: Throwable? = null) : RuntimeException(message, cause)

interface SqlCursor : Closeable {
    fun next(): Boolean
    fun isNull(index: Int): Boolean

    fun getString(index: Int): String?
    fun getLong(index: Int): Long
    fun getLongOrNull(index: Int): Long?
    fun getDouble(index: Int): Double
    fun getInt(index: Int): Int

    fun getString(column: String): String?
    fun getLong(column: String): Long
    fun getLongOrNull(column: String): Long?
    fun getDouble(column: String): Double
    fun getInt(column: String): Int
}

interface SqlStatement : Closeable {
    fun bindNull(index: Int)
    fun bindLong(index: Int, value: Long)
    fun bindDouble(index: Int, value: Double)
    fun bindString(index: Int, value: String)

    fun executeUpdate(): Int
    fun executeQuery(): SqlCursor
}

interface VaultSqlDatabase : Closeable {
    fun exec(sql: String)
    fun execScript(sqlScript: String)
    fun prepare(sql: String): SqlStatement

    fun execute(sql: String, args: List<Any?> = emptyList()): Int {
        prepare(sql).use { stmt ->
            bindAll(stmt, args)
            return stmt.executeUpdate()
        }
    }

    fun <T> query(sql: String, args: List<Any?> = emptyList(), mapper: (SqlCursor) -> T): List<T> {
        prepare(sql).use { stmt ->
            bindAll(stmt, args)
            stmt.executeQuery().use { cursor ->
                val result = ArrayList<T>()
                while (cursor.next()) {
                    result.add(mapper(cursor))
                }
                return result
            }
        }
    }

    fun <T> queryOne(sql: String, args: List<Any?> = emptyList(), mapper: (SqlCursor) -> T): T? {
        prepare(sql).use { stmt ->
            bindAll(stmt, args)
            stmt.executeQuery().use { cursor ->
                return if (cursor.next()) mapper(cursor) else null
            }
        }
    }

    fun <T> inTransaction(block: (VaultSqlDatabase) -> T): T
}

internal fun bindAll(stmt: SqlStatement, args: List<Any?>) {
    for (i in args.indices) {
        val paramIndex = i + 1
        when (val arg = args[i]) {
            null -> stmt.bindNull(paramIndex)
            is Boolean -> stmt.bindLong(paramIndex, if (arg) 1L else 0L)
            is Byte -> stmt.bindLong(paramIndex, arg.toLong())
            is Short -> stmt.bindLong(paramIndex, arg.toLong())
            is Int -> stmt.bindLong(paramIndex, arg.toLong())
            is Long -> stmt.bindLong(paramIndex, arg)
            is Float -> stmt.bindDouble(paramIndex, arg.toDouble())
            is Double -> stmt.bindDouble(paramIndex, arg)
            is String -> stmt.bindString(paramIndex, arg)
            else -> throw IllegalArgumentException("Tipo de parâmetro SQL não suportado: ${arg::class.java.name}")
        }
    }
}

/**
 * Divide um script SQL em instruções individuais respeitando literais de string `'...'`,
 * identificadores `"..."`, comentários `--` / `/* ... */` e blocos `BEGIN ... END;` de triggers.
 */
fun splitSqlStatements(script: String): List<String> {
    val statements = ArrayList<String>()
    val current = StringBuilder()
    val len = script.length
    var i = 0
    var inSingleQuote = false
    var inDoubleQuote = false
    var inLineComment = false
    var inBlockComment = false
    var inTriggerBody = false
    var sawCreateTrigger = false
    var triggerBeginDepth = 0
    val recentWords = ArrayList<String>()
    val wordBuf = StringBuilder()

    fun flushWord() {
        if (wordBuf.isEmpty()) return
        val word = wordBuf.toString().uppercase()
        wordBuf.setLength(0)

        if (!inTriggerBody) {
            recentWords.add(word)
            if (recentWords.size > 4) {
                recentWords.removeAt(0)
            }
            if (recentWords.size >= 2 &&
                recentWords[recentWords.size - 2] == "CREATE" &&
                recentWords[recentWords.size - 1] == "TRIGGER"
            ) {
                sawCreateTrigger = true
            } else if (recentWords.size >= 3 &&
                recentWords[recentWords.size - 3] == "CREATE" &&
                recentWords[recentWords.size - 2] == "TEMP" &&
                recentWords[recentWords.size - 1] == "TRIGGER"
            ) {
                sawCreateTrigger = true
            } else if (recentWords.size >= 3 &&
                recentWords[recentWords.size - 3] == "CREATE" &&
                recentWords[recentWords.size - 2] == "TEMPORARY" &&
                recentWords[recentWords.size - 1] == "TRIGGER"
            ) {
                sawCreateTrigger = true
            }
            if (sawCreateTrigger && word == "BEGIN") {
                inTriggerBody = true
                triggerBeginDepth = 1
            }
        } else {
            when (word) {
                "BEGIN" -> triggerBeginDepth++
                "CASE" -> triggerBeginDepth++
                "END" -> {
                    triggerBeginDepth--
                    if (triggerBeginDepth <= 0) {
                        triggerBeginDepth = 0
                        inTriggerBody = false
                        sawCreateTrigger = false
                    }
                }
            }
        }
    }

    fun isWordChar(ch: Char): Boolean = ch.isLetterOrDigit() || ch == '_'

    while (i < len) {
        val ch = script[i]
        val next = if (i + 1 < len) script[i + 1] else '\u0000'

        if (inLineComment) {
            current.append(ch)
            if (ch == '\n') inLineComment = false
            i++
            continue
        }

        if (inBlockComment) {
            current.append(ch)
            if (ch == '*' && next == '/') {
                current.append(next)
                inBlockComment = false
                i += 2
            } else {
                i++
            }
            continue
        }

        if (inSingleQuote) {
            current.append(ch)
            if (ch == '\'') {
                if (next == '\'') {
                    current.append(next)
                    i += 2
                    continue
                }
                inSingleQuote = false
            }
            i++
            continue
        }

        if (inDoubleQuote) {
            current.append(ch)
            if (ch == '"') {
                if (next == '"') {
                    current.append(next)
                    i += 2
                    continue
                }
                inDoubleQuote = false
            }
            i++
            continue
        }

        if (ch == '-' && next == '-') {
            flushWord()
            current.append(ch).append(next)
            inLineComment = true
            i += 2
            continue
        }

        if (ch == '/' && next == '*') {
            flushWord()
            current.append(ch).append(next)
            inBlockComment = true
            i += 2
            continue
        }

        if (ch == '\'') {
            flushWord()
            current.append(ch)
            inSingleQuote = true
            i++
            continue
        }

        if (ch == '"') {
            flushWord()
            current.append(ch)
            inDoubleQuote = true
            i++
            continue
        }

        if (isWordChar(ch)) {
            wordBuf.append(ch)
            current.append(ch)
            i++
            continue
        }

        flushWord()

        if (ch == ';' && !inTriggerBody) {
            val stmt = current.toString().trim()
            if (stmt.isNotEmpty()) {
                statements.add(stmt)
            }
            current.setLength(0)
            recentWords.clear()
            sawCreateTrigger = false
            triggerBeginDepth = 0
            i++
            continue
        }

        current.append(ch)
        i++
    }

    flushWord()
    val tail = current.toString().trim()
    if (tail.isNotEmpty()) {
        statements.add(tail)
    }
    return statements
}
