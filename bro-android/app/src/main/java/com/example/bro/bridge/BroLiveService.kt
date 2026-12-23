package com.example.bro.bridge

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.example.bro.MainActivity
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import java.util.UUID

/**
 * Foreground service (`microphone|mediaPlayback`) that keeps B.R.O. Live (AEC Beta)
 * audio capture, WebSocket streaming, and playback alive when the app is backgrounded or locked.
 * Acquires a PARTIAL_WAKE_LOCK only while a session is active, and stops cleanly with 0% idle drain.
 */
class BroLiveService : Service() {

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var engine: BroLiveAudioEngine? = null
    private var wakeEngine: BroWakeWordEngine? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var lastBaseUrl: String = ""
    private var lastToken: String = ""
    private var lastSessionId: String = "default"
    private var lastTargetAgent: String = "pi_bro"

    override fun onCreate() {
        super.onCreate()
        ensureChannel()
        startAsForeground("Connecting to B.R.O. Live...")
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                stopSession(speakConfirm = false, notifyStatus = "Switched to Default Mode (TTS + Flash-Lite).", resumeWakeIfEnabled = true)
                return START_NOT_STICKY
            }
            ACTION_STOP_WAKE_WORD -> {
                stopWakeListening()
                if (!_isRunning.value) {
                    releaseWakeLock()
                    runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
                    stopSelf()
                }
                return START_NOT_STICKY
            }
            ACTION_START_WAKE_WORD -> {
                lastBaseUrl = intent.getStringExtra(EXTRA_BASE_URL).orEmpty()
                lastToken = intent.getStringExtra(EXTRA_TOKEN).orEmpty()
                lastSessionId = intent.getStringExtra(EXTRA_SESSION_ID).orEmpty().ifBlank { "default" }
                lastTargetAgent = intent.getStringExtra(EXTRA_TARGET_AGENT).orEmpty().ifBlank { "pi_bro" }
                if (!_isRunning.value) {
                    startWakeListening()
                }
                return START_NOT_STICKY
            }
            ACTION_START -> {
                val baseHttpUrl = intent.getStringExtra(EXTRA_BASE_URL).orEmpty()
                val token = intent.getStringExtra(EXTRA_TOKEN).orEmpty()
                val sessionId = intent.getStringExtra(EXTRA_SESSION_ID).orEmpty().ifBlank { "default" }
                val targetAgent = intent.getStringExtra(EXTRA_TARGET_AGENT).orEmpty().ifBlank { "pi_bro" }
                if (baseHttpUrl.isBlank()) {
                    stopSession(speakConfirm = false, notifyStatus = "B.R.O. Live error: missing bridge URL.", resumeWakeIfEnabled = false)
                    return START_NOT_STICKY
                }
                lastBaseUrl = baseHttpUrl
                lastToken = token
                lastSessionId = sessionId
                lastTargetAgent = targetAgent
                val wasWakeActive = _isWakeListening.value || wakeEngine != null
                stopWakeListening()
                if (wasWakeActive) {
                    runCatching { Thread.sleep(180L) }
                }
                startSession(baseHttpUrl, token, sessionId, targetAgent)
            }
        }
        return START_NOT_STICKY
    }

    private fun startSession(
        baseHttpUrl: String,
        token: String,
        sessionId: String,
        targetAgent: String
    ) {
        acquireWakeLock()
        _isRunning.value = true
        _statusText.value = "Connecting to B.R.O. Live ($targetAgent)..."
        updateNotification("Connecting ($targetAgent)...")

        engine?.stop()
        val eng = BroLiveAudioEngine(applicationContext).also { engine = it }

        serviceScope.launch {
            eng.isConnected.collect { conn ->
                _isConnected.value = conn
                if (conn && !_isModelSpeaking.value) {
                    updateNotification("Listening (B.R.O. Live) — tap Stop to end")
                }
            }
        }
        serviceScope.launch {
            eng.isModelSpeaking.collect { speaking ->
                _isModelSpeaking.value = speaking
                if (_isConnected.value) {
                    updateNotification(
                        if (speaking) "Speaking (speak anytime to barge in)"
                        else "Listening (B.R.O. Live) — tap Stop to end"
                    )
                }
            }
        }

        val db = BridgeDatabase.get(applicationContext)
        val syncRepo = TurnSyncRepository(db.turnDao(), BridgeConfig(applicationContext))

        eng.start(
            baseHttpUrl = baseHttpUrl,
            token = token,
            sessionId = sessionId,
            onReady = { model ->
                _statusText.value = "B.R.O. Live active ($model). Works even when locked."
                updateNotification("Listening ($model) — tap Stop to end")
            },
            onTranscript = { role, tx ->
                serviceScope.launch {
                    val ent = syncRepo.recordTurn(
                        turnId = UUID.randomUUID().toString(),
                        sessionId = sessionId,
                        sourceAgent = if (role == "user") "phone_s24" else targetAgent,
                        targetAgent = if (role == "user") targetAgent else "phone_s24",
                        role = role,
                        text = tx,
                        syncedToPi = 0
                    )
                    _transcripts.emit(ent)
                    if (role == "user" && BYE_EXIT_REGEX.containsMatchIn(tx)) {
                        Log.i(TAG, "Exit phrase detected in transcript: '$tx'")
                        stopSession(speakConfirm = false, notifyStatus = "B.R.O. Live ended (bye).", resumeWakeIfEnabled = false)
                    }
                }
            },
            onSwitchToDefault = {
                stopSession(speakConfirm = true, notifyStatus = "Switched to Default Mode (TTS + Flash-Lite).", resumeWakeIfEnabled = true)
            },
            onError = { err ->
                stopSession(speakConfirm = false, notifyStatus = "B.R.O. Live error: $err", resumeWakeIfEnabled = false)
            }
        )
    }

    private fun startWakeListening() {
        val cfg = BridgeConfig(applicationContext)
        if (!cfg.wakeWordEnabled || _isRunning.value) return
        val phrase = cfg.wakeWordPhrase
        val vp = if (cfg.wakeWordVoiceMatchEnabled) {
            BroWakeWordEngine.parseVoiceprint(cfg.wakeWordVoiceprint)
        } else null
        _isWakeListening.value = true
        _statusText.value = "Wake word active: say \"$phrase\""
        updateNotification("Listening for \"$phrase\" — tap Stop to end")
        wakeEngine?.stop()
        val we = BroWakeWordEngine(applicationContext).also { wakeEngine = it }
        we.start(
            phrase = phrase,
            enrolledVoiceprint = vp,
            onDetected = { kw, sim ->
                Log.i(TAG, "Wake word detected: '$kw' sim=$sim -> launching B.R.O. Live")
                playWakeChime(readyPip = false)
                _isWakeListening.value = false
                if (lastBaseUrl.isNotBlank()) {
                    startSession(lastBaseUrl, lastToken, lastSessionId, lastTargetAgent)
                } else {
                    _statusText.value = "Wake word \"$kw\" heard, but bridge URL is missing."
                }
            },
            onError = { err ->
                _isWakeListening.value = false
                _statusText.value = "Wake word error: $err"
            }
        )
    }

    private fun stopWakeListening() {
        runCatching { wakeEngine?.stop() }
        wakeEngine = null
        _isWakeListening.value = false
    }

    private fun playWakeChime(readyPip: Boolean) {
        runCatching {
            val tg = android.media.ToneGenerator(android.media.AudioManager.STREAM_NOTIFICATION, 85)
            val tone = if (readyPip) android.media.ToneGenerator.TONE_PROP_ACK else android.media.ToneGenerator.TONE_PROP_BEEP
            tg.startTone(tone, if (readyPip) 85 else 120)
            android.os.Handler(android.os.Looper.getMainLooper()).postDelayed({
                runCatching { tg.release() }
            }, 300L)
        }
    }

    private fun stopSession(speakConfirm: Boolean, notifyStatus: String, resumeWakeIfEnabled: Boolean) {
        Log.i(TAG, "Stopping BroLiveService: $notifyStatus")
        runCatching { engine?.destroy() }
        engine = null
        _isRunning.value = false
        _isConnected.value = false
        _isModelSpeaking.value = false
        _statusText.value = notifyStatus
        if (speakConfirm) {
            serviceScope.launch { _switchToDefaultEvents.emit(Unit) }
        }
        val cfg = BridgeConfig(applicationContext)
        if (resumeWakeIfEnabled && cfg.wakeWordEnabled && lastBaseUrl.isNotBlank()) {
            startWakeListening()
            return
        }
        releaseWakeLock()
        runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
        stopSelf()
    }

    override fun onDestroy() {
        stopWakeListening()
        runCatching { engine?.destroy() }
        engine = null
        _isRunning.value = false
        _isConnected.value = false
        _isModelSpeaking.value = false
        _isWakeListening.value = false
        releaseWakeLock()
        serviceScope.cancel()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun acquireWakeLock() {
        if (wakeLock?.isHeld == true) return
        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "bro:bro_live_audio").apply {
            setReferenceCounted(false)
            runCatching { acquire(60 * 60 * 1000L) } // 1h safety cap per session
        }
    }

    private fun releaseWakeLock() {
        runCatching {
            if (wakeLock?.isHeld == true) wakeLock?.release()
        }
        wakeLock = null
    }

    private fun ensureChannel() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        if (nm.getNotificationChannel(CHANNEL_ID) == null) {
            nm.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_ID,
                    "B.R.O. Live Voice Session",
                    NotificationManager.IMPORTANCE_LOW
                )
            )
        }
    }

    private fun startAsForeground(subtitle: String) {
        val notif = buildNotification(subtitle)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            startForeground(
                NOTIF_ID,
                notif,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
            )
        } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK)
        } else {
            startForeground(NOTIF_ID, notif)
        }
    }

    private fun updateNotification(subtitle: String) {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        nm.notify(NOTIF_ID, buildNotification(subtitle))
    }

    private fun buildNotification(subtitle: String): Notification {
        val openIntent = PendingIntent.getActivity(
            this,
            1,
            Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            },
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val stopIntent = PendingIntent.getService(
            this,
            2,
            Intent(this, BroLiveService::class.java).apply { action = ACTION_STOP },
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("B.R.O. Live · AEC Beta")
            .setContentText(subtitle)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setOngoing(true)
            .setContentIntent(openIntent)
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Stop", stopIntent)
            .build()
    }

    companion object {
        private const val TAG = "BRO_LIVE_AEC"
        private val BYE_EXIT_REGEX = Regex(
            """\b(bye(\s+bye)?|goodbye|see\s+you\s+later|go\s+to\s+default\s+mode|switch\s+to\s+default\s+mode)\b""",
            RegexOption.IGNORE_CASE
        )
        private const val CHANNEL_ID = "bro_live_audio"
        private const val NOTIF_ID = 7043
        private const val ACTION_START = "com.example.bro.BRO_LIVE_START"
        private const val ACTION_STOP = "com.example.bro.BRO_LIVE_STOP"
        private const val ACTION_START_WAKE_WORD = "com.example.bro.BRO_WAKE_START"
        private const val ACTION_STOP_WAKE_WORD = "com.example.bro.BRO_WAKE_STOP"
        private const val EXTRA_BASE_URL = "base_url"
        private const val EXTRA_TOKEN = "token"
        private const val EXTRA_SESSION_ID = "session_id"
        private const val EXTRA_TARGET_AGENT = "target_agent"

        private val _isRunning = MutableStateFlow(false)
        val isRunning: StateFlow<Boolean> = _isRunning.asStateFlow()

        private val _isWakeListening = MutableStateFlow(false)
        val isWakeListening: StateFlow<Boolean> = _isWakeListening.asStateFlow()

        private val _isConnected = MutableStateFlow(false)
        val isConnected: StateFlow<Boolean> = _isConnected.asStateFlow()

        private val _isModelSpeaking = MutableStateFlow(false)
        val isModelSpeaking: StateFlow<Boolean> = _isModelSpeaking.asStateFlow()

        private val _statusText = MutableStateFlow<String?>(null)
        val statusText: StateFlow<String?> = _statusText.asStateFlow()

        private val _transcripts = MutableSharedFlow<TurnEntity>(extraBufferCapacity = 32)
        val transcripts: SharedFlow<TurnEntity> = _transcripts.asSharedFlow()

        private val _switchToDefaultEvents = MutableSharedFlow<Unit>(extraBufferCapacity = 4)
        val switchToDefaultEvents: SharedFlow<Unit> = _switchToDefaultEvents.asSharedFlow()

        fun start(
            context: Context,
            baseHttpUrl: String,
            token: String,
            sessionId: String,
            targetAgent: String
        ) {
            val appCtx = context.applicationContext
            val intent = Intent(appCtx, BroLiveService::class.java).apply {
                action = ACTION_START
                putExtra(EXTRA_BASE_URL, baseHttpUrl)
                putExtra(EXTRA_TOKEN, token)
                putExtra(EXTRA_SESSION_ID, sessionId)
                putExtra(EXTRA_TARGET_AGENT, targetAgent)
            }
            ContextCompat.startForegroundService(appCtx, intent)
        }

        fun stop(context: Context) {
            val appCtx = context.applicationContext
            val intent = Intent(appCtx, BroLiveService::class.java).apply {
                action = ACTION_STOP
            }
            runCatching { appCtx.startService(intent) }
        }

        fun startWakeWord(
            context: Context,
            baseHttpUrl: String,
            token: String,
            sessionId: String,
            targetAgent: String
        ) {
            val appCtx = context.applicationContext
            val intent = Intent(appCtx, BroLiveService::class.java).apply {
                action = ACTION_START_WAKE_WORD
                putExtra(EXTRA_BASE_URL, baseHttpUrl)
                putExtra(EXTRA_TOKEN, token)
                putExtra(EXTRA_SESSION_ID, sessionId)
                putExtra(EXTRA_TARGET_AGENT, targetAgent)
            }
            ContextCompat.startForegroundService(appCtx, intent)
        }

        fun stopWakeWord(context: Context) {
            val appCtx = context.applicationContext
            val intent = Intent(appCtx, BroLiveService::class.java).apply {
                action = ACTION_STOP_WAKE_WORD
            }
            runCatching { appCtx.startService(intent) }
        }
    }
}
