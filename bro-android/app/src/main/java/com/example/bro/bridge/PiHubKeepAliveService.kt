package com.example.bro.bridge

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat

/**
 * Shared singleton holder so ChatScreen and PiHubKeepAliveService share the same PiHubWsClient.
 */
object PiHubWsClientHolder {
    @Volatile
    private var instance: PiHubWsClient? = null

    fun get(context: Context, config: BridgeConfig? = null): PiHubWsClient {
        return instance ?: synchronized(this) {
            instance ?: PiHubWsClient(
                config = config ?: BridgeConfig(context.applicationContext),
                appContext = context.applicationContext
            ).also { instance = it }
        }
    }
}

/**
 * Lightweight FOREGROUND_SERVICE_DATA_SYNC keeping `/ws/phone` alive when the screen is off.
 */
class PiHubKeepAliveService : Service() {

    override fun onCreate() {
        super.onCreate()
        ensureChannel()
        val notif = NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("B.R.O. connected to Pi")
            .setContentText("Listening for reminders, live steps, and Pi commands")
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(NOTIF_ID, notif)
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val client = PiHubWsClientHolder.get(applicationContext)
        client.connect()
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun ensureChannel() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        if (nm.getNotificationChannel(CHANNEL_ID) == null) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "B.R.O. Background Sync", NotificationManager.IMPORTANCE_LOW)
            )
        }
    }

    companion object {
        private const val CHANNEL_ID = "bro_keepalive"
        private const val NOTIF_ID = 7042
        @Volatile
        private var bgSpeech: LocalSpeechController? = null

        fun speakWhileLocked(context: Context, text: String) {
            val appCtx = context.applicationContext
            val pm = appCtx.getSystemService(Context.POWER_SERVICE) as? PowerManager
            val wl = pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "bro:reminder_tts")
            runCatching { wl?.acquire(30_000L) }
            val controller = bgSpeech ?: synchronized(this) {
                bgSpeech ?: LocalSpeechController(appCtx).also { bgSpeech = it }
            }
            controller.speak(text)
        }

        fun start(context: Context) {
            val appCtx = context.applicationContext
            val intent = Intent(appCtx, PiHubKeepAliveService::class.java)
            runCatching { ContextCompat.startForegroundService(appCtx, intent) }
        }
    }
}
