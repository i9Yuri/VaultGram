package com.vaultgram.core.db

import java.nio.file.Files
import java.nio.file.Path
import java.sql.Connection
import java.sql.DriverManager
import java.sql.PreparedStatement
import java.sql.ResultSet
import java.sql.SQLException
import java.sql.Types
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

private fun mapSqlException(exc: SQLException): Exception {
    val msg = exc.message ?: ""
    val isConstraint = exc.errorCode == 19 ||
        msg.contains("SQLITE_CONSTRAINT", ignoreCase = true) ||
        msg.contains("constraint failed", ignoreCase = true)
    return if (isConstraint) SqlConstraintException(msg, exc) else exc
}

private class JdbcSqlCursor(private val rs: ResultSet) : SqlCursor {
    private val columnIndexMap: Map<String, Int> by lazy {
        val meta = rs.metaData
        val map = HashMap<String, Int>(meta.columnCount)
        for (i in 1..meta.columnCount) {
            val label = meta.getColumnLabel(i)
            map[label] = i
            map.putIfAbsent(label.lowercase(), i)
        }
        map
    }

    private fun resolveIndex(column: String): Int {
        return columnIndexMap[column]
            ?: columnIndexMap[column.lowercase()]
            ?: throw IllegalArgumentException("Coluna não encontrada: $column")
    }

    override fun next(): Boolean = rs.next()

    override fun isNull(index: Int): Boolean = rs.getObject(index + 1) == null

    override fun getString(index: Int): String? = rs.getString(index + 1)

    override fun getLong(index: Int): Long = rs.getLong(index + 1)

    override fun getLongOrNull(index: Int): Long? {
        val raw = rs.getLong(index + 1)
        return if (rs.wasNull()) null else raw
    }

    override fun getDouble(index: Int): Double = rs.getDouble(index + 1)

    override fun getInt(index: Int): Int = rs.getInt(index + 1)

    override fun getString(column: String): String? = rs.getString(resolveIndex(column))

    override fun getLong(column: String): Long = rs.getLong(resolveIndex(column))

    override fun getLongOrNull(column: String): Long? {
        val raw = rs.getLong(resolveIndex(column))
        return if (rs.wasNull()) null else raw
    }

    override fun getDouble(column: String): Double = rs.getDouble(resolveIndex(column))

    override fun getInt(column: String): Int = rs.getInt(resolveIndex(column))

    override fun close() {
        rs.close()
    }
}

private class JdbcSqlStatement(private val ps: PreparedStatement) : SqlStatement {
    override fun bindNull(index: Int) {
        ps.setNull(index, Types.NULL)
    }

    override fun bindLong(index: Int, value: Long) {
        ps.setLong(index, value)
    }

    override fun bindDouble(index: Int, value: Double) {
        ps.setDouble(index, value)
    }

    override fun bindString(index: Int, value: String) {
        ps.setString(index, value)
    }

    override fun executeUpdate(): Int = try {
        ps.executeUpdate()
    } catch (exc: SQLException) {
        throw mapSqlException(exc)
    }

    override fun executeQuery(): SqlCursor = try {
        JdbcSqlCursor(ps.executeQuery())
    } catch (exc: SQLException) {
        throw mapSqlException(exc)
    }

    override fun close() {
        ps.close()
    }
}

class JdbcVaultSqlDatabase private constructor(
    private val connection: Connection,
) : VaultSqlDatabase {
    private val lock = ReentrantLock()
    private var txDepth = 0

    override fun exec(sql: String) {
        lock.withLock {
            connection.createStatement().use { stmt ->
                try {
                    stmt.execute(sql)
                } catch (exc: SQLException) {
                    throw mapSqlException(exc)
                }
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

    override fun prepare(sql: String): SqlStatement {
        return try {
            JdbcSqlStatement(connection.prepareStatement(sql))
        } catch (exc: SQLException) {
            throw mapSqlException(exc)
        }
    }

    override fun <T> inTransaction(block: (VaultSqlDatabase) -> T): T {
        return lock.withLock {
            val isOuter = txDepth == 0
            if (isOuter) {
                exec("BEGIN IMMEDIATE")
            }
            txDepth++
            try {
                val result = block(this)
                txDepth--
                if (isOuter) {
                    exec("COMMIT")
                }
                result
            } catch (t: Throwable) {
                txDepth--
                if (isOuter) {
                    runCatching { exec("ROLLBACK") }
                }
                throw t
            }
        }
    }

    override fun close() {
        lock.withLock {
            if (!connection.isClosed) {
                connection.close()
            }
        }
    }

    companion object {
        fun open(path: Path): JdbcVaultSqlDatabase {
            val parent = path.toAbsolutePath().parent
            if (parent != null) {
                Files.createDirectories(parent)
            }
            val conn = DriverManager.getConnection("jdbc:sqlite:${path.toAbsolutePath()}")
            conn.autoCommit = true
            return JdbcVaultSqlDatabase(conn)
        }

        fun openInMemory(): JdbcVaultSqlDatabase {
            val conn = DriverManager.getConnection("jdbc:sqlite::memory:")
            conn.autoCommit = true
            return JdbcVaultSqlDatabase(conn)
        }
    }
}
