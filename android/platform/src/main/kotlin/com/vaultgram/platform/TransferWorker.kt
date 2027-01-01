package com.vaultgram.platform

import android.content.Context
import androidx.work.CoroutineWorker
import androidx.work.ForegroundInfo
import androidx.work.WorkerParameters
import com.vaultgram.core.VaultError
import com.vaultgram.transport.TransferNotificationState
import java.util.concurrent.ConcurrentHashMap

fun interface ProfileTransferRunner {
    suspend fun run(
        profileKey: String,
        stopRequested: () -> Boolean,
        onState: (TransferNotificationState) -> Unit,
    )
}

/**
 * Registro thread-safe em processo para conectar o `TransferWorker` ao `VaultCoreService`
 * do perfil ativo sem acoplar o módulo `:platform` ao lifecycle da UI (`:app`).
 */
object TransferWorkerRegistry {
    private val runners = ConcurrentHashMap<String, ProfileTransferRunner>()

    fun register(profileKey: String, runner: ProfileTransferRunner) {
        runners[profileKey] = runner
    }

    fun unregister(profileKey: String) {
        runners.remove(profileKey)
    }

    fun get(profileKey: String): ProfileTransferRunner? = runners[profileKey]

    fun clear() {
        runners.clear()
    }
}

/**
 * Worker de segundo plano com promoção para `ForegroundService` (`FOREGROUND_SERVICE_TYPE_DATA_SYNC`).
 */
class TransferWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun getForegroundInfo(): ForegroundInfo {
        val profileKey = inputData.getString(AndroidBackgroundTransferScheduler.EXTRA_PROFILE_KEY)
            ?.takeIf { it.isNotBlank() }
            ?: "default"
        return AndroidBackgroundTransferScheduler.buildForegroundInfo(
            context = applicationContext,
            profileKey = profileKey,
            state = initialNotificationState(),
        )
    }

    override suspend fun doWork(): Result {
        val profileKey = inputData.getString(AndroidBackgroundTransferScheduler.EXTRA_PROFILE_KEY)
            ?.takeIf { it.isNotBlank() }
            ?: return Result.failure()

        val runner = TransferWorkerRegistry.get(profileKey) ?: return Result.retry()
        val scheduler = AndroidBackgroundTransferScheduler(applicationContext)
        setForeground(
            AndroidBackgroundTransferScheduler.buildForegroundInfo(
                context = applicationContext,
                profileKey = profileKey,
                state = initialNotificationState(),
            ),
        )

        return try {
            runner.run(
                profileKey = profileKey,
                stopRequested = { isStopped },
                onState = { state ->
                    scheduler.updateNotification(profileKey, state)
                },
            )
            Result.success()
        } catch (exc: VaultError) {
            if (exc.code == "flood_wait" || exc.code == "network") {
                Result.retry()
            } else {
                Result.failure()
            }
        } catch (_: Exception) {
            Result.retry()
        }
    }

    private fun initialNotificationState(): TransferNotificationState = TransferNotificationState(
        activeCount = 0,
        queuedCount = 0,
        currentTitle = "VaultGram",
        stageDetail = "Preparando fila de transferências…",
        bytesDone = 0L,
        totalBytes = 0L,
        determinate = false,
        paused = false,
    )
}
