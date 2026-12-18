package com.example.bro.bridge

import android.app.AlarmManager
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import com.example.bro.MainActivity
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.util.Collections

data class ReminderAlertEvent(
    val reminderId: String,
    val title: String,
    val sessionId: String,
    val timestampMs: Long
)

/**
 * Schedules exact local backup alarms (`bro_reminders` channel) and deduplicates
 * reminder notifications between `/ws/phone` `reminder_alert` and `AlarmManager`.
 */
object ReminderAlarmScheduler {
    const val CHANNEL_ID = "bro_reminders"
    const val ACTION_DISMISS_REMINDER = "com.example.bro.DISMISS_REMINDER"
    private val firedIds = Collections.synchronizedSet(mutableSetOf<String>())

    private val _latestReminder = MutableStateFlow<ReminderAlertEvent?>(null)
    val latestReminder: StateFlow<ReminderAlertEvent?> = _latestReminder.asStateFlow()

    fun notificationIdFor(reminderId: String): Int {
        val raw = reminderId.hashCode()
        return if (raw == 7042 || raw == 0) 7043 else raw
    }

    fun clearBanner() {
        _latestReminder.value = null
    }

    fun dismiss(context: Context, reminderId: String, notifId: Int = notificationIdFor(reminderId)) {
        runCatching { NotificationManagerCompat.from(context.applicationContext).cancel(notifId) }
        if (reminderId.isNotBlank()) {
            runCatching { NotificationManagerCompat.from(context.applicationContext).cancel(notificationIdFor(reminderId)) }
        }
        clearBanner()
    }

    fun ensureChannel(context: Context) {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        if (nm.getNotificationChannel(CHANNEL_ID) == null) {
            val soundUri = android.media.RingtoneManager.getDefaultUri(android.media.RingtoneManager.TYPE_NOTIFICATION)
            val ch = NotificationChannel(
                CHANNEL_ID,
                "B.R.O. Reminders",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Scheduled B.R.O. voice & chat reminders"
                enableVibration(true)
                lockscreenVisibility = android.app.Notification.VISIBILITY_PUBLIC
                setSound(
                    soundUri,
                    android.media.AudioAttributes.Builder()
                        .setUsage(android.media.AudioAttributes.USAGE_ALARM)
                        .setContentType(android.media.AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .build()
                )
            }
            nm.createNotificationChannel(ch)
        }
    }

    fun scheduleExact(
        context: Context,
        reminderId: String,
        title: String,
        triggerEpochMs: Long,
        sessionId: String = "default"
    ) {
        if (reminderId.isBlank() || triggerEpochMs <= 0L) return
        val appCtx = context.applicationContext
        ensureChannel(appCtx)
        val am = appCtx.getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return
        val intent = Intent(appCtx, BroReminderReceiver::class.java).apply {
            putExtra("reminder_id", reminderId)
            putExtra("title", title)
            putExtra("session_id", sessionId)
        }
        val pi = PendingIntent.getBroadcast(
            appCtx,
            notificationIdFor(reminderId),
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val showIntent = Intent(appCtx, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
        }
        val showPi = PendingIntent.getActivity(
            appCtx,
            notificationIdFor(reminderId) + 2,
            showIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && !am.canScheduleExactAlarms()) {
                am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, triggerEpochMs, pi)
            } else {
                am.setAlarmClock(AlarmManager.AlarmClockInfo(triggerEpochMs, showPi), pi)
            }
        }
    }

    fun fireOnce(context: Context, reminderId: String, title: String, sessionId: String = "default") {
        val key = reminderId.ifBlank { "rem-${title.hashCode()}" }
        if (!firedIds.add(key)) return

        val appCtx = context.applicationContext
        ensureChannel(appCtx)
        val notifId = notificationIdFor(key)

        val openIntent = Intent(appCtx, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra("reminder_id", key)
            putExtra("dismiss_reminder", true)
            putExtra("notification_id", notifId)
        }
        val contentPi = PendingIntent.getActivity(
            appCtx,
            notifId,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val dismissIntent = Intent(appCtx, BroReminderReceiver::class.java).apply {
            action = ACTION_DISMISS_REMINDER
            putExtra("reminder_id", key)
            putExtra("notification_id", notifId)
        }
        val dismissPi = PendingIntent.getBroadcast(
            appCtx,
            notifId + 1,
            dismissIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val nm = appCtx.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
        if (nm != null) {
            val notif = NotificationCompat.Builder(appCtx, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_lock_idle_alarm)
                .setContentTitle("B.R.O. Reminder")
                .setContentText(title)
                .setStyle(NotificationCompat.BigTextStyle().bigText(title))
                .setPriority(NotificationCompat.PRIORITY_MAX)
                .setCategory(NotificationCompat.CATEGORY_ALARM)
                .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
                .setDefaults(NotificationCompat.DEFAULT_ALL)
                .setAutoCancel(true)
                .setOngoing(false)
                .setContentIntent(contentPi)
                .addAction(0, "Dismiss", dismissPi)
                .build()
            nm.notify(notifId, notif)
        }

        val pm = appCtx.getSystemService(Context.POWER_SERVICE) as? android.os.PowerManager
        if (pm != null && !pm.isInteractive) {
            PiHubKeepAliveService.speakWhileLocked(appCtx, "Reminder: $title")
        }

        _latestReminder.value = ReminderAlertEvent(
            reminderId = key,
            title = title,
            sessionId = sessionId,
            timestampMs = System.currentTimeMillis()
        )
    }
}
