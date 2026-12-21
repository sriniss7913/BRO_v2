package com.example.bro.bridge

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.NoiseSuppressor
import android.net.Uri
import android.os.Build
import android.util.Base64
import android.util.Log
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Isolated full-duplex VOICE_COMMUNICATION + hardware AEC/NS + instant barge-in
 * audio engine for "B.R.O. Live (AEC Beta)", kept separate from GeminiLiveWsClient.
 */
class BroLiveAudioEngine(context: Context) {

    companion object {
        private const val TAG = "BRO_LIVE_AEC"
        private const val CAPTURE_SAMPLE_RATE = 16000
        private const val PLAYBACK_SAMPLE_RATE = 24000
        private const val CHUNK_20MS_BYTES = 640 // 16000 Hz * 2 bytes * 0.020 s

        /** Toggle between "HIGH" and "LOW" to tune Gemini Live start-of-speech sensitivity. */
        const val START_OF_SPEECH_SENSITIVITY = "HIGH"
    }

    private val appContext = context.applicationContext
    private val audioManager = appContext.getSystemService(Context.AUDIO_SERVICE) as? AudioManager

    private val client = OkHttpClient.Builder()
        .connectTimeout(8, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    private val _isConnected = MutableStateFlow(false)
    val isConnected: StateFlow<Boolean> = _isConnected

    private val _isModelSpeaking = MutableStateFlow(false)
    val isModelSpeaking: StateFlow<Boolean> = _isModelSpeaking

    private val running = AtomicBoolean(false)
    private var webSocket: WebSocket? = null
    private var recordThread: Thread? = null
    private var playbackThread: Thread? = null
    private var audioTrack: AudioTrack? = null
    private val playbackQueue = LinkedBlockingQueue<ByteArray>()

    @Volatile
    private var lastAudioChunkAtMs = 0L
    private var savedAudioMode: Int? = null
    private var savedSpeakerphoneOn: Boolean? = null

    @SuppressLint("MissingPermission")
    fun start(
        baseHttpUrl: String,
        token: String,
        sessionId: String,
        onReady: (String) -> Unit,
        onTranscript: (role: String, text: String) -> Unit,
        onSwitchToDefault: () -> Unit,
        onError: (String) -> Unit
    ) {
        stop()
        configureAudioRouting()
        initAudioTrack()

        val wsUrl = buildWsUrl(baseHttpUrl, token, sessionId)
        running.set(true)
        startPlaybackLoop()

        val req = Request.Builder()
            .url(wsUrl)
            .apply {
                if (token.isNotBlank()) header("Authorization", "Bearer $token")
            }
            .build()

        webSocket = client.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(ws: WebSocket, response: Response) {
                _isConnected.value = true
                Log.i(TAG, "WebSocket opened: mode=bro_live sensitivity=$START_OF_SPEECH_SENSITIVITY")
                startContinuousCapture(ws, onError)
            }

            override fun onMessage(ws: WebSocket, bytes: ByteString) {
                if (!running.get()) return
                val data = bytes.toByteArray()
                if (data.isEmpty()) return
                lastAudioChunkAtMs = System.currentTimeMillis()
                _isModelSpeaking.value = true
                playbackQueue.offer(data)
            }

            override fun onMessage(ws: WebSocket, text: String) {
                if (!running.get()) return
                runCatching {
                    val obj = JSONObject(text)
                    val type = obj.optString("type")
                    val serverContent = obj.optJSONObject("serverContent")
                    if (type == "interrupted" || serverContent?.optBoolean("interrupted", false) == true) {
                        onBargeIn()
                        return
                    }
                    when (type) {
                        "ready" -> onReady(obj.optString("model", "gemini-3.8-live"))
                        "transcript" -> {
                            val role = obj.optString("role", "assistant")
                            val tx = obj.optString("text", "").trim()
                            if (tx.isNotBlank()) {
                                val label = if (role == "user") "inputAudioTranscription" else "outputAudioTranscription"
                                Log.d(TAG, "$label: $tx")
                                onTranscript(role, tx)
                            }
                        }
                        "turn_complete" -> {
                            _isModelSpeaking.value = false
                        }
                        "mode_switch" -> {
                            if (obj.optString("mode") == "default") {
                                onSwitchToDefault()
                            }
                        }
                        "error" -> onError(obj.optString("error", "B.R.O. Live WebSocket error"))
                        else -> {
                            // Optional raw Gemini serverContent transcription/audio support
                            serverContent?.optJSONObject("inputTranscription")?.optString("text")?.trim()
                                ?.takeIf { it.isNotBlank() }?.let {
                                    Log.d(TAG, "inputAudioTranscription: $it")
                                    onTranscript("user", it)
                                }
                            serverContent?.optJSONObject("outputTranscription")?.optString("text")?.trim()
                                ?.takeIf { it.isNotBlank() }?.let {
                                    Log.d(TAG, "outputAudioTranscription: $it")
                                    onTranscript("assistant", it)
                                }
                            val parts = serverContent?.optJSONObject("modelTurn")?.optJSONArray("parts")
                            if (parts != null) {
                                for (i in 0 until parts.length()) {
                                    val b64 = parts.optJSONObject(i)
                                        ?.optJSONObject("inlineData")
                                        ?.optString("data")
                                        .orEmpty()
                                    if (b64.isNotBlank()) {
                                        val pcm = Base64.decode(b64, Base64.DEFAULT)
                                        if (pcm.isNotEmpty()) {
                                            lastAudioChunkAtMs = System.currentTimeMillis()
                                            _isModelSpeaking.value = true
                                            playbackQueue.offer(pcm)
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }

            override fun onFailure(ws: WebSocket, t: Throwable, response: Response?) {
                val wasRunning = running.getAndSet(false)
                _isConnected.value = false
                _isModelSpeaking.value = false
                Log.e(TAG, "WebSocket failure: ${t.message}")
                if (wasRunning) {
                    onError(t.message ?: "B.R.O. Live WebSocket connection failed")
                }
            }

            override fun onClosed(ws: WebSocket, code: Int, reason: String) {
                running.set(false)
                _isConnected.value = false
                _isModelSpeaking.value = false
                Log.i(TAG, "WebSocket closed: code=$code reason=$reason")
            }
        })
    }

    /**
     * Immediately clears queued audio and flushes the AudioTrack buffer for <200 ms barge-in.
     */
    fun onBargeIn() {
        val startNs = System.nanoTime()
        val dropped = playbackQueue.size
        playbackQueue.clear()
        _isModelSpeaking.value = false
        val track = audioTrack
        if (track != null) {
            runCatching {
                synchronized(track) {
                    if (track.state == AudioTrack.STATE_INITIALIZED) {
                        track.pause()
                        track.flush()
                        track.play()
                    }
                }
            }
        }
        val elapsedMs = (System.nanoTime() - startNs) / 1_000_000.0
        Log.i(
            TAG,
            "Barge-in flush at ts=${System.currentTimeMillis()} droppedChunks=$dropped durationMs=${"%.2f".format(elapsedMs)}"
        )
    }

    fun stop() {
        running.set(false)
        _isConnected.value = false
        _isModelSpeaking.value = false
        playbackQueue.clear()

        runCatching { webSocket?.send("""{"type":"close"}""") }
        runCatching { webSocket?.close(1000, "client_stop") }
        webSocket = null

        runCatching { recordThread?.join(450) }
        recordThread = null

        playbackThread?.interrupt()
        runCatching { playbackThread?.join(450) }
        playbackThread = null

        val track = audioTrack
        audioTrack = null
        if (track != null) {
            runCatching {
                synchronized(track) {
                    track.pause()
                    track.flush()
                    track.release()
                }
            }
        }
        restoreAudioRouting()
    }

    fun destroy() {
        stop()
    }

    private fun buildWsUrl(baseHttpUrl: String, token: String, sessionId: String): String {
        val clean = baseHttpUrl.trim().trimEnd('/')
        val wsBase = when {
            clean.startsWith("https://", ignoreCase = true) -> "wss://" + clean.substring(8)
            clean.startsWith("http://", ignoreCase = true) -> "ws://" + clean.substring(7)
            else -> "ws://$clean"
        }
        return "$wsBase/live/ws?token=${Uri.encode(token)}&session_id=${Uri.encode(sessionId)}&mode=bro_live&sensitivity=$START_OF_SPEECH_SENSITIVITY"
    }

    private fun configureAudioRouting() {
        val am = audioManager ?: return
        if (savedAudioMode == null) {
            savedAudioMode = am.mode
        }
        @Suppress("DEPRECATION")
        if (savedSpeakerphoneOn == null) {
            savedSpeakerphoneOn = am.isSpeakerphoneOn
        }
        am.mode = AudioManager.MODE_IN_COMMUNICATION

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val devices = am.availableCommunicationDevices
            val preferred = devices.firstOrNull {
                it.type == AudioDeviceInfo.TYPE_BLE_HEADSET ||
                    it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO ||
                    it.type == AudioDeviceInfo.TYPE_WIRED_HEADSET ||
                    it.type == AudioDeviceInfo.TYPE_USB_HEADSET
            } ?: devices.firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER }
            val routed = preferred?.let { am.setCommunicationDevice(it) } ?: false
            Log.i(TAG, "Audio routing (API 31+): device=${preferred?.type} routed=$routed mode=MODE_IN_COMMUNICATION")
        } else {
            @Suppress("DEPRECATION")
            val hasBt = am.isBluetoothScoAvailableOffCall
            @Suppress("DEPRECATION")
            am.isSpeakerphoneOn = !hasBt
            Log.i(TAG, "Audio routing (legacy): speakerphone=${!hasBt} mode=MODE_IN_COMMUNICATION")
        }
    }

    private fun restoreAudioRouting() {
        val am = audioManager ?: return
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            runCatching { am.clearCommunicationDevice() }
        } else {
            savedSpeakerphoneOn?.let { prevSpk ->
                @Suppress("DEPRECATION")
                runCatching { am.isSpeakerphoneOn = prevSpk }
            }
        }
        savedSpeakerphoneOn = null
        savedAudioMode?.let { prevMode ->
            runCatching { am.mode = prevMode }
        }
        savedAudioMode = null
    }

    private fun initAudioTrack() {
        val minBuf = AudioTrack.getMinBufferSize(
            PLAYBACK_SAMPLE_RATE,
            AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        ).coerceAtLeast(4096)
        audioTrack = AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build()
            )
            .setAudioFormat(
                AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(PLAYBACK_SAMPLE_RATE)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build()
            )
            .setBufferSizeInBytes(minBuf * 2)
            .setTransferMode(AudioTrack.MODE_STREAM)
            .build()
            .apply { play() }
    }

    private fun startPlaybackLoop() {
        playbackThread = Thread({
            while (running.get()) {
                try {
                    val chunk = playbackQueue.poll(100, TimeUnit.MILLISECONDS)
                    if (chunk != null) {
                        val track = audioTrack
                        if (track != null && running.get()) {
                            synchronized(track) {
                                if (track.state == AudioTrack.STATE_INITIALIZED &&
                                    track.playState == AudioTrack.PLAYSTATE_PLAYING
                                ) {
                                    track.write(chunk, 0, chunk.size)
                                }
                            }
                        }
                    } else if (_isModelSpeaking.value && System.currentTimeMillis() - lastAudioChunkAtMs > 600) {
                        _isModelSpeaking.value = false
                    }
                } catch (_: InterruptedException) {
                    break
                } catch (e: Exception) {
                    Log.w(TAG, "Playback error: ${e.message}")
                }
            }
        }, "BroLivePlaybackThread").apply { start() }
    }

    @SuppressLint("MissingPermission")
    private fun startContinuousCapture(ws: WebSocket, onError: (String) -> Unit) {
        val minBuf = AudioRecord.getMinBufferSize(
            CAPTURE_SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        ).coerceAtLeast(CHUNK_20MS_BYTES * 4)

        val recorder = try {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                CAPTURE_SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                minBuf * 2
            )
        } catch (e: Exception) {
            onError("AudioRecord failed: ${e.message}")
            return
        }

        if (recorder.state != AudioRecord.STATE_INITIALIZED) {
            recorder.release()
            onError("AudioRecord not initialized")
            return
        }

        val sessionId = recorder.audioSessionId
        val aec = runCatching {
            if (AcousticEchoCanceler.isAvailable()) {
                AcousticEchoCanceler.create(sessionId)?.apply { enabled = true }
            } else null
        }.getOrNull()
        val ns = runCatching {
            if (NoiseSuppressor.isAvailable()) {
                NoiseSuppressor.create(sessionId)?.apply { enabled = true }
            } else null
        }.getOrNull()

        Log.i(
            TAG,
            "Capture started: sessionId=$sessionId aecAvailable=${AcousticEchoCanceler.isAvailable()} aecEnabled=${aec?.enabled ?: false} nsAvailable=${NoiseSuppressor.isAvailable()} nsEnabled=${ns?.enabled ?: false}"
        )

        recordThread = Thread({
            val frame = ByteArray(CHUNK_20MS_BYTES) // 20ms @ 16kHz PCM16 LE
            var chunksSent = 0L
            try {
                recorder.startRecording()
                while (running.get()) {
                    val read = recorder.read(frame, 0, frame.size)
                    if (read > 0) {
                        ws.send(frame.toByteString(0, read))
                        chunksSent++
                        if (chunksSent % 100L == 0L) {
                            Log.d(TAG, "Streaming 20ms PCM chunks: total=$chunksSent lastBytes=$read")
                        }
                    }
                }
            } catch (e: Exception) {
                Log.w(TAG, "Capture loop ended: ${e.message}")
            } finally {
                runCatching { ns?.release() }
                runCatching { aec?.release() }
                runCatching { recorder.stop() }
                runCatching { recorder.release() }
                Log.i(TAG, "Capture released after chunksSent=$chunksSent")
            }
        }, "BroLiveMicThread").apply { start() }
    }
}
