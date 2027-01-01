package com.vaultgram.platform

import android.database.Cursor
import android.database.sqlite.SQLiteConstraintException
import android.database.sqlite.SQLiteCursor
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteException
import android.database.sqlite.SQLiteProgram
import com.vaultgram.core.VaultError
import com.vaultgram.core.db.SqlConstraintException
import com.vaultgram.core.db.SqlCursor
import com.vaultgram.core.db.SqlStatement
import com.vaultgram.core.db.VaultSqlDatabase
import com.vaultgram.core.db.splitSqlStatements
import java.io.File
import java.nio.file.Path
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

private sealed interface BoundArg {
    data object Null : BoundArg
    data class LongArg(val value: Long) : BoundArg
    data class DoubleArg(val value: Double) : BoundArg
    data class StringArg(val value: String) : BoundArg
}

private fun mapAndroidSqlException(exc: SQLiteException): Exception {
    val msg = exc.message ?: ""
    val isConstraint = exc is SQLiteConstraintException ||
        msg.contains("SQLITE_CONSTRAINT", ignoreCase = true) ||
        msg.contains("constraint failed", ignoreCase = true)
    return if (isConstraint) SqlConstraintException(msg, exc) else exc
}

private fun bindArgsToProgram(program: SQLiteProgram, args: Map<Int, BoundArg>) {
    program.clearBindings()
    for ((index, arg) in args) {
        when (arg) {
            is BoundArg.Null -> program.bindNull(index)
            is BoundArg.LongArg -> program.bindLong(index, arg.value)
            is BoundArg.DoubleArg -> program.bindDouble(index, arg.value)
            is BoundArg.StringArg -> program.bindString(index, arg.value)
        }
    }
}

private class AndroidSqlCursor(
    private val cursor: Cursor,
) : SqlCursor {
    private val columnIndexCache = HashMap<String, Int>()

    private fun resolveColumn(column: String): Int {
        columnIndexCache[column]?.let { return it }
        val direct = cursor.getColumnIndex(column)
        if (direct >= 0) {
            columnIndexCache[column] = direct
            return direct
        }
        val lower = column.lowercase()
        for (i in 0 until cursor.columnCount) {
            if (cursor.getColumnName(i).lowercase() == lower) {
                columnIndexCache[column] = i
                return i
            }
        }
        throw IllegalArgumentException("Coluna não encontrada: $column")
    }

    override fun next(): Boolean = cursor.moveToNext()

    override fun isNull(index: Int): Boolean = cursor.isNull(index)

    override fun getString(index: Int): String? = if (cursor.isNull(index)) null else cursor.getString(index)

    override fun getLong(index: Int): Long = cursor.getLong(index)

    override fun getLongOrNull(index: Int): Long? = if (cursor.isNull(index)) null else cursor.getLong(index)

    override fun getDouble(index: Int): Double = cursor.getDouble(index)

    override fun getInt(index: Int): Int = cursor.getInt(index)

    override fun getString(column: String): String? {
        val idx = resolveColumn(column)
        return if (cursor.isNull(idx)) null else cursor.getString(idx)
    }

    override fun getLong(column: String): Long = cursor.getLong(resolveColumn(column))

    override fun getLongOrNull(column: String): Long? {
        val idx = resolveColumn(column)
        return if (cursor.isNull(idx)) null else cursor.getLong(idx)
    }

    override fun getDouble(column: String): Double = cursor.getDouble(resolveColumn(column))

    override fun getInt(column: String): Int = cursor.getInt(resolveColumn(column))

    override fun close() {
        cursor.close()
    }
}

private class AndroidSqlStatement(
    private val db: SQLiteDatabase,
    private val sql: String,
    private val lock: ReentrantLock,
) : SqlStatement {
    private val args = HashMap<Int, BoundArg>()

    override fun bindNull(index: Int) {
        args[index] = BoundArg.Null
    }

    override fun bindLong(index: Int, value: Long) {
        args[index] = BoundArg.LongArg(value)
    }

    override fun bindDouble(index: Int, value: Double) {
        args[index] = BoundArg.DoubleArg(value)
    }

    override fun bindString(index: Int, value: String) {
        args[index] = BoundArg.StringArg(value)
    }

    override fun executeUpdate(): Int = lock.withLock {
        val boundSnapshot = args.toMap()
        try {
            db.compileStatement(sql).use { stmt ->
                bindArgsToProgram(stmt, boundSnapshot)
                stmt.executeUpdateDelete()
            }
        } catch (exc: SQLiteException) {
            throw mapAndroidSqlException(exc)
        }
    }

    override fun executeQuery(): SqlCursor = lock.withLock {
        val boundSnapshot = args.toMap()
        try {
            val factory = SQLiteDatabase.CursorFactory { _, masterQuery, editTable, query ->
                bindArgsToProgram(query, boundSnapshot)
                SQLiteCursor(masterQuery, editTable, query)
            }
            AndroidSqlCursor(db.rawQueryWithFactory(factory, sql, null, ""))
        } catch (exc: SQLiteException) {
            throw mapAndroidSqlException(exc)
        }
    }

    override fun close() {
        args.clear()
    }
}

/**
 * Adaptador de [VaultSqlDatabase] sobre `android.database.sqlite.SQLiteDatabase`.
 * Garante WAL, `PRAGMA foreign_keys = ON`, `PRAGMA synchronous = FULL`,
 * execução segura de triggers (via [splitSqlStatements]) e verificação explícita
 * de suporte a FTS5 `unicode61` na abertura.
 */
class AndroidVaultSqlDatabase private constructor(
    private val db: SQLiteDatabase,
) : VaultSqlDatabase {
    private val lock = ReentrantLock()
    private var txDepth = 0

    override fun exec(sql: String) {
        lock.withLock {
            val trimmed = sql.trim()
            if (trimmed.isEmpty()) return
            try {
                if (isPragmaReturningRows(trimmed)) {
                    db.rawQuery(trimmed, null).use { cursor ->
                        cursor.moveToFirst()
                    }
                } else {
                    db.execSQL(trimmed)
                }
            } catch (exc: SQLiteException) {
                throw mapAndroidSqlException(exc)
            }
        }
    }

    override fun execScript(sqlScript: String) {
        lock.withLock {
            for (statement in splitSqlStatements(sqlScript)) {
                exec(statement)
            }
        }
    }

    override fun prepare(sql: String): SqlStatement = AndroidSqlStatement(db, sql, lock)

    override fun <T> inTransaction(block: (VaultSqlDatabase) -> T): T = lock.withLock {
        val isOuter = txDepth == 0
        if (isOuter) {
            db.beginTransactionNonExclusive()
        }
        txDepth++
        try {
            val result = block(this)
            txDepth--
            if (isOuter) {
                db.setTransactionSuccessful()
            }
            result
        } finally {
            if (isOuter) {
                db.endTransaction()
            }
        }
    }

    override fun close() {
        lock.withLock {
            if (db.isOpen) {
                db.close()
            }
        }
    }

    private fun isPragmaReturningRows(sql: String): Boolean {
        val upper = sql.uppercase()
        if (!upper.startsWith("PRAGMA ")) return false
        return upper.contains("JOURNAL_MODE") || !upper.contains('=')
    }

    companion object {
        private const val FTS5_PROBE_TABLE = "__vg_fts5_probe"

        fun open(path: Path): AndroidVaultSqlDatabase = open(path.toFile())

        fun open(file: File): AndroidVaultSqlDatabase {
            val parent = file.parentFile
            if (parent != null && !parent.exists()) {
                parent.mkdirs()
            }
            val db = SQLiteDatabase.openDatabase(
                file.absolutePath,
                null,
                SQLiteDatabase.OPEN_READWRITE or SQLiteDatabase.CREATE_IF_NECESSARY,
            )
            return try {
                db.enableWriteAheadLogging()
                db.setForeignKeyConstraintsEnabled(true)
                val adapter = AndroidVaultSqlDatabase(db)
                adapter.exec("PRAGMA foreign_keys = ON")
                adapter.exec("PRAGMA journal_mode = WAL")
                adapter.exec("PRAGMA synchronous = FULL")
                verifyFts5Unicode61Support(adapter)
                adapter
            } catch (t: Throwable) {
                runCatching { db.close() }
                throw t
            }
        }

        private fun verifyFts5Unicode61Support(adapter: AndroidVaultSqlDatabase) {
            try {
                adapter.exec(
                    "CREATE TEMP VIRTUAL TABLE $FTS5_PROBE_TABLE USING fts5(name, tokenize='unicode61')",
                )
                adapter.exec("DROP TABLE TEMP.$FTS5_PROBE_TABLE")
            } catch (t: Throwable) {
                throw VaultError(
                    "sqlite_fts5",
                    "SQLite do dispositivo não suporta FTS5 com tokenizador unicode61.",
                )
            }
        }
    }
}
