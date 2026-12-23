package com.example.bro.bridge

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import android.view.KeyEvent
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.example.bro.MainActivity
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import java.util.UUID

/**
 * Hands-free background "BRO" voice conversation service:
 * Pure STT -> DeepSeek -> TTS loop with:
 * - Zero Gemini Live cost (pins llmProvider = "deepseek")
 * - Works with phone locked (PARTIAL_WAKE_LOCK + foreground service)
 * - Bluetooth headset double-tap barge-in via MediaSession
 *   (KEYCODE_MEDIA_NEXT or double-tap KEYCODE_MEDIA_PLAY_PAUSE / KEYCODE_HEADSETHOOK)
 * - "bye" / "bye bye" / "see you" voice exit
 */
class LiveConvService : Service() {

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private val mainHandler = Handler(Looper.getMainLooper())

    private lateinit var config: BridgeConfig
    private lateinit var speech: LocalSpeechController
    private lateinit var db: BridgeDatabase
    private lateinit var syncRepo: TurnSyncRepository
    private lateinit var router: RemoteAgentRouter

    private var wakeLock: PowerManager.WakeLock? = null
    private var mediaSession: MediaSession? = null
    private var isProcessing = false
    private var lastHookDownMs = 0L

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ensureChannel()
        config = BridgeConfig(applicationContext)
        config.llmProvider = "deepseek"
        config.liveConversationLoop = true
        speech = LocalSpeechController(applicationContext)
        speech.applyLocale(config.ttsLocale)
        db = BridgeDatabase.get(applicationContext)
        syncRepo = TurnSyncRepository(db.turnDao(), config)
        val brainSync = BrainSyncManager(applicationContext, config)
        val phoneDirect = PhoneDirectGeminiAgent(applicationContext, brainSync)
        router = RemoteAgentRouter(
            config = config,
            wsClient = PiHubWsClientHolder.get(applicationContext, config),
            brainSync = brainSync,
            phoneDirectAgent = phoneDirect,
            appContext = applicationContext
        )

        startAsForeground("BRO listening (DeepSeek)...")
        setupMediaSession()
        observeSpeechLoop()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                stopBroSession("BRO stopped")
                return START_NOT_STICKY
            }
            ACTION_BARGE_IN -> {
                triggerBargeIn()
                return START_NOT_STICKY
            }
            else -> {
                acquireWakeLock()
                _isRunning.value = true
                _statusText.value = "BRO listening..."
                updateNotification("Listening — double-tap headset to barge in")
                mainHandler.postDelayed({ listenNextTurn() }, 250L)
            }
        }
        return START_NOT_STICKY
    }

    private fun setupMediaSession() {
        runCatching {
            val ms = MediaSession(this, "BRO_Voice_Session").apply {
                @Suppress("DEPRECATION")
                setFlags(
                    MediaSession.FLAG_HANDLES_MEDIA_BUTTONS or
                        MediaSession.FLAG_HANDLES_TRANSPORT_CONTROLS
                )
                setPlaybackState(
                    PlaybackState.Builder()
                        .setActions(
                            PlaybackState.ACTION_PLAY or
                                PlaybackState.ACTION_PAUSE or
                                PlaybackState.ACTION_PLAY_PAUSE or
                                PlaybackState.ACTION_SKIP_TO_NEXT or
                                PlaybackState.ACTION_STOP
                        )
                        .setState(PlaybackState.STATE_PLAYING, 0L, 1.0f)
                        .build()
                )
                setCallback(object : MediaSession.Callback() {
                    override fun onMediaButtonEvent(mediaButtonIntent: Intent): Boolean {
                        val ev = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                            mediaButtonIntent.getParcelableExtra(Intent.EXTRA_KEY_EVENT, KeyEvent::class.java)
                        } else {
                            @Suppress("DEPRECATION")
                            mediaButtonIntent.getParcelableExtra(Intent.EXTRA_KEY_EVENT)
                        } ?: return super.onMediaButtonEvent(mediaButtonIntent)
                        if (ev.action != KeyEvent.ACTION_DOWN) return true
                        when (ev.keyCode) {
                            KeyEvent.KEYCODE_MEDIA_NEXT -> {
                                Log.i(TAG, "Headset NEXT -> barge in")
                                triggerBargeIn()
                                return true
                            }
                            KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE, KeyEvent.KEYCODE_HEADSETHOOK -> {
                                val now = System.currentTimeMillis()
                                if (now - lastHookDownMs <= 480L) {
                                    lastHookDownMs = 0L
                                    Log.i(TAG, "Headset double-tap -> barge in")
                                    triggerBargeIn()
                                } else {
                                    lastHookDownMs = now
                                }
                                return true
                            }
                            KeyEvent.KEYCODE_MEDIA_STOP -> {
                                stopBroSession("BRO stopped by headset")
                                return true
                            }
                        }
                        return super.onMediaButtonEvent(mediaButtonIntent)
                    }

                    override fun onSkipToNext() {
                        triggerBargeIn()
                    }

                    override fun onStop() {
                        stopBroSession("BRO stopped")
                    }
                })
                isActive = true
            }
            mediaSession = ms
        }.onFailure {
            Log.w(TAG, "MediaSession init failed: ${it.message}")
        }
    }

    private fun observeSpeechLoop() {
        serviceScope.launch {
            speech.ttsFinishedTick.collect { tick ->
                if (tick > 0 && _isRunning.value && !isProcessing) {
                    delay(800L)
                    if (_isRunning.value && !isProcessing && !speech.isSpeaking.value) {
                        listenNextTurn()
                    }
                }
            }
        }
        serviceScope.launch {
            speech.sttNoMatchTick.collect { tick ->
                if (tick > 0 && _isRunning.value && !isProcessing && !speech.isSpeaking.value) {
                    delay(500L)
                    if (_isRunning.value && !isProcessing && !speech.isSpeaking.value) {
                        listenNextTurn()
                    }
                }
            }
        }
    }

    private fun triggerBargeIn() {
        if (!_isRunning.value) return
        mainHandler.post {
            speech.stopSpeaking()
            speech.cancelListening()
            isProcessing = false
            _statusText.value = "BRO listening..."
            updateNotification("Listening (barge-in)...")
            mainHandler.postDelayed({ listenNextTurn() }, 120L)
        }
    }

    private fun listenNextTurn() {
        if (!_isRunning.value || isProcessing || speech.isSpeaking.value) return
        speech.setCommunicationAudioMode(true)
        _statusText.value = "BRO listening..."
        updateNotification("Listening — double-tap headset to barge in")
        speech.startListening(config.ttsLocale) { spoken ->
            val clean = spoken.trim()
            if (clean.isBlank()) {
                mainHandler.postDelayed({ listenNextTurn() }, 400L)
                return@startListening
            }
            if (BYE_EXIT_REGEX.containsMatchIn(clean)) {
                Log.i(TAG, "Exit phrase heard: '$clean'")
                speech.speak("Bye Srini!")
                mainHandler.postDelayed({ stopBroSession("BRO ended (bye)") }, 1400L)
                return@startListening
            }
            dispatchToDeepSeek(clean)
        }
    }

    private fun dispatchToDeepSeek(text: String) {
        isProcessing = true
        _statusText.value = "BRO thinking..."
        updateNotification("Thinking (DeepSeek)...")
        serviceScope.launch {
            try {
                config.llmProvider = "deepseek"
                val turnId = UUID.randomUUID().toString()
                val sid = config.sessionId
                syncRepo.recordTurn(turnId, sid, "phone_s24", "pi_bro", "user", text, 0)
                val res = router.sendChat(
                    message = text,
                    turnId = turnId,
                    sessionId = sid,
                    routeMode = BridgeRouteMode.ROUTE_PI
                )
                val reply = if (res.ok) res.reply.ifBlank { "Done." } else (res.error ?: "Unable to reach Pi.")
                syncRepo.recordTurn(
                    turnId = "$turnId-reply",
                    sessionId = sid,
                    sourceAgent = res.targetAgent,
                    targetAgent = "phone_s24",
                    role = "assistant",
                    text = reply,
                    syncedToPi = if (res.targetAgent == "pi_bro") 1 else 0
                )
                syncRepo.flushPendingTurns(sid)
                _statusText.value = "BRO speaking..."
                updateNotification("Speaking — double-tap headset to barge in")
                speech.speak(reply)
            } catch (e: Exception) {
                Log.w(TAG, "BRO turn error: ${e.message}")
                speech.speak("Sorry, I hit an error.")
            } finally {
                isProcessing = false
            }
        }
    }

    private fun stopBroSession(status: String) {
        Log.i(TAG, status)
        _isRunning.value = false
        _statusText.value = status
        speech.cancelListening()
        speech.stopSpeaking()
        speech.setCommunicationAudioMode(false)
        releaseWakeLock()
        runCatching {
            mediaSession?.isActive = false
            mediaSession?.release()
        }
        mediaSession = null
        runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
        stopSelf()
    }

    private fun acquireWakeLock() {
        if (wakeLock?.isHeld == true) return
        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "bro:live_conv").apply {
            acquire(6 * 60 * 60 * 1000L)
        }
    }

    private fun releaseWakeLock() {
        runCatching { if (wakeLock?.isHeld == true) wakeLock?.release() }
        wakeLock = null
    }

    private fun ensureChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        if (nm.getNotificationChannel(CHANNEL_ID) == null) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "BRO Voice Mode", NotificationManager.IMPORTANCE_LOW)
            )
        }
    }

    private fun startAsForeground(subtitle: String) {
        startForeground(NOTIF_ID, buildNotification(subtitle))
    }

    private fun updateNotification(subtitle: String) {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        nm.notify(NOTIF_ID, buildNotification(subtitle))
    }

    private fun buildNotification(subtitle: String): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_REORDER_TO_FRONT)
        }
        val openPi = PendingIntent.getActivity(this, 0, openIntent, PendingIntent.FLAG_IMMUTABLE)
        val stopIntent = Intent(this, LiveConvService::class.java).apply { action = ACTION_STOP }
        val stopPi = PendingIntent.getService(this, 1, stopIntent, PendingIntent.FLAG_IMMUTABLE)
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("BRO")
            .setContentText(subtitle)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setOngoing(true)
            .setContentIntent(openPi)
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Stop", stopPi)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build()
    }

    override fun onDestroy() {
        _isRunning.value = false
        mainHandler.removeCallbacksAndMessages(null)
        runCatching { speech.destroy() }
        runCatching {
            mediaSession?.isActive = false
            mediaSession?.release()
        }
        releaseWakeLock()
        serviceScope.cancel()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "BRO_CONV"
        private const val CHANNEL_ID = "bro_conv_channel"
        private const val NOTIF_ID = 4102
        const val ACTION_START = "com.example.bro.BRO_CONV_START"
        const val ACTION_STOP = "com.example.bro.BRO_CONV_STOP"
        const val ACTION_BARGE_IN = "com.example.bro.BRO_CONV_BARGE_IN"

        private val BYE_EXIT_REGEX = Regex(
            """\b(bye|bye bye|goodbye|see you|see you later|stop bro|exit bro)\b""",
            RegexOption.IGNORE_CASE
        )

        private val _isRunning = MutableStateFlow(false)
        val isRunning: StateFlow<Boolean> = _isRunning.asStateFlow()

        private val _statusText = MutableStateFlow("")
        val statusText: StateFlow<String> = _statusText.asStateFlow()

        fun start(context: Context) {
            val intent = Intent(context, LiveConvService::class.java).apply { action = ACTION_START }
            ContextCompat.startForegroundService(context, intent)
        }

        fun stop(context: Context) {
            val intent = Intent(context, LiveConvService::class.java).apply { action = ACTION_STOP }
            runCatching { context.startService(intent) }
        }

        fun bargeIn(context: Context) {
            val intent = Intent(context, LiveConvService::class.java).apply { action = ACTION_BARGE_IN }
            runCatching { context.startService(intent) }
        }
    }
}
