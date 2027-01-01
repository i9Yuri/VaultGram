package com.vaultgram.platform

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import androidx.work.Constraints
import androidx.work.Data
import androidx.work.ExistingWorkPolicy
import androidx.work.ForegroundInfo
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OutOfQuotaPolicy
import androidx.work.WorkManager
import com.vaultgram.transport.BackgroundTransferScheduler
import com.vaultgram.transport.TransferNotificationState
import kotlin.math.abs

/**
 * Agendador em segundo plano via `WorkManager` + `ForegroundService` (`dataSync`).
 * Cria canais de notificação compatíveis com Android 8+ e verifica `POST_NOTIFICATIONS` no Android 13+.
 */
class AndroidBackgroundTransferScheduler(
    private val context: Context,
) : BackgroundTransferScheduler {
    private val appContext = context.applicationContext

    override fun enqueueWork(profileKey: String, expedited: Boolean) {
        ensureNotificationChannels(appContext)
        val inputData = Data.Builder()
            .putString(EXTRA_PROFILE_KEY, profileKey)
            .build()
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()
        val builder = OneTimeWorkRequestBuilder<TransferWorker>()
            .setInputData(inputData)
            .setConstraints(constraints)
            .addTag(workTag(profileKey))
        if (expedited) {
            builder.setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
        }
        WorkManager.getInstance(appContext).enqueueUniqueWork(
            uniqueWorkName(profileKey),
            ExistingWorkPolicy.KEEP,
            builder.build(),
        )
    }

    override fun cancelWork(profileKey: String) {
        WorkManager.getInstance(appContext).cancelUniqueWork(uniqueWorkName(profileKey))
        clearNotification(profileKey)
    }

    @SuppressLint("MissingPermission")
    override fun updateNotification(profileKey: String, state: TransferNotificationState) {
        ensureNotificationChannels(appContext)
        if (!canPostNotifications(appContext)) return
        val notification = buildNotification(appContext, profileKey, state)
        NotificationManagerCompat.from(appContext).notify(notificationId(profileKey), notification)
    }

    override fun clearNotification(profileKey: String) {
        NotificationManagerCompat.from(appContext).cancel(notificationId(profileKey))
    }

    companion object {
        const val CHANNEL_ONGOING_ID: String = "transfers_ongoing"
        const val CHANNEL_ALERTS_ID: String = "transfers_alerts"
        const val ACTION_PAUSE_TRANSFERS: String = "com.vaultgram.action.PAUSE_TRANSFERS"
        const val ACTION_RESUME_TRANSFERS: String = "com.vaultgram.action.RESUME_TRANSFERS"
        const val ACTION_CANCEL_TRANSFERS: String = "com.vaultgram.action.CANCEL_TRANSFERS"
        const val EXTRA_PROFILE_KEY: String = "profile_key"
        private const val BASE_NOTIFICATION_ID: Int = 4100

        fun uniqueWorkName(profileKey: String): String = "vaultgram_transfer_$profileKey"

        fun workTag(profileKey: String): String = "vaultgram_transfer_tag_$profileKey"

        fun notificationId(profileKey: String): Int {
            val offset = abs(profileKey.hashCode()) % 1000
            return BASE_NOTIFICATION_ID + offset
        }

        fun ensureNotificationChannels(context: Context) {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
            val manager = context.getSystemService(NotificationManager::class.java) ?: return
            val ongoing = NotificationChannel(
                CHANNEL_ONGOING_ID,
                "Transferências em andamento",
                NotificationManager.IMPORTANCE_LOW,
            ).apply {
                description = "Progresso e controles de upload e download do VaultGram."
                setShowBadge(false)
            }
            val alerts = NotificationChannel(
                CHANNEL_ALERTS_ID,
                "Alertas de transferências",
                NotificationManager.IMPORTANCE_DEFAULT,
            ).apply {
                description = "Conclusões, falhas, conflitos e quarentena de sincronização."
            }
            manager.createNotificationChannel(ongoing)
            manager.createNotificationChannel(alerts)
        }

        fun canPostNotifications(context: Context): Boolean {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
                return true
            }
            return ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
        }

        fun buildNotification(
            context: Context,
            profileKey: String,
            state: TransferNotificationState,
        ): Notification {
            ensureNotificationChannels(context)
            val title = state.currentTitle?.takeIf { it.isNotBlank() }
                ?: if (state.paused) "Transferências pausadas" else "VaultGram sincronizando"
            val text = state.stageDetail.ifBlank {
                "${state.activeCount} em execução · ${state.queuedCount} na fila"
            }

            val builder = NotificationCompat.Builder(context, CHANNEL_ONGOING_ID)
                .setSmallIcon(android.R.drawable.stat_sys_upload_done)
                .setContentTitle(title)
                .setContentText(text)
                .setOnlyAlertOnce(true)
                .setOngoing(!state.paused && (state.activeCount > 0 || state.queuedCount > 0))
                .setPriority(NotificationCompat.PRIORITY_LOW)
                .setCategory(NotificationCompat.CATEGORY_PROGRESS)

            if (state.determinate && state.totalBytes > 0L) {
                val progress = ((state.bytesDone.coerceAtLeast(0L) * 1000L) / state.totalBytes)
                    .coerceIn(0L, 1000L)
                    .toInt()
                builder.setProgress(1000, progress, false)
            } else {
                builder.setProgress(0, 0, !state.paused)
            }

            val toggleAction = if (state.paused) ACTION_RESUME_TRANSFERS else ACTION_PAUSE_TRANSFERS
            val toggleLabel = if (state.paused) "Retomar" else "Pausar"
            builder.addAction(
                0,
                toggleLabel,
                actionPendingIntent(context, profileKey, toggleAction, requestCodeOffset = 1),
            )
            builder.addAction(
                0,
                "Cancelar",
                actionPendingIntent(context, profileKey, ACTION_CANCEL_TRANSFERS, requestCodeOffset = 2),
            )
            return builder.build()
        }

        fun buildForegroundInfo(
            context: Context,
            profileKey: String,
            state: TransferNotificationState,
        ): ForegroundInfo {
            val id = notificationId(profileKey)
            val notification = buildNotification(context, profileKey, state)
            return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                ForegroundInfo(id, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
            } else {
                ForegroundInfo(id, notification)
            }
        }

        private fun actionPendingIntent(
            context: Context,
            profileKey: String,
            action: String,
            requestCodeOffset: Int,
        ): PendingIntent {
            val intent = Intent(action).apply {
                setPackage(context.packageName)
                putExtra(EXTRA_PROFILE_KEY, profileKey)
            }
            val requestCode = notificationId(profileKey) * 10 + requestCodeOffset
            return PendingIntent.getBroadcast(
                context,
                requestCode,
                intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
        }
    }
}
