package com.example.bro.bridge

import android.annotation.SuppressLint
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.net.Uri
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
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class GeminiLiveWsClient {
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
    private var audioTrack: AudioTrack? = null
    private var lastAudioChunkAtMs = 0L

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
        val wsUrl = buildWsUrl(baseHttpUrl, token, sessionId)
        running.set(true)
        initAudioTrack()

        val req = Request.Builder()
            .url(wsUrl)
            .apply {
                if (token.isNotBlank()) header("Authorization", "Bearer $token")
            }
            .build()

        webSocket = client.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(ws: WebSocket, response: Response) {
                _isConnected.value = true
                startMicStreaming(ws, onError)
            }

            override fun onMessage(ws: WebSocket, bytes: ByteString) {
                if (!running.get()) return
                val data = bytes.toByteArray()
                lastAudioChunkAtMs = System.currentTimeMillis()
                _isModelSpeaking.value = true
                runCatching {
                    audioTrack?.write(data, 0, data.size)
                }
            }

            override fun onMessage(ws: WebSocket, text: String) {
                if (!running.get()) return
                runCatching {
                    val obj = JSONObject(text)
                    when (obj.optString("type")) {
                        "ready" -> onReady(obj.optString("model", "gemini-3.8-live"))
                        "transcript" -> {
                            val role = obj.optString("role", "assistant")
                            val tx = obj.optString("text", "").trim()
                            if (tx.isNotBlank()) onTranscript(role, tx)
                        }
                        "interrupted" -> {
                            _isModelSpeaking.value = false
                            runCatching {
                                audioTrack?.pause()
                                audioTrack?.flush()
                                audioTrack?.play()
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
                        "error" -> onError(obj.optString("error", "Live WebSocket error"))
                    }
                }
            }

            override fun onFailure(ws: WebSocket, t: Throwable, response: Response?) {
                val wasRunning = running.getAndSet(false)
                _isConnected.value = false
                _isModelSpeaking.value = false
                if (wasRunning) {
                    onError(t.message ?: "Live WebSocket connection failed")
                }
            }

            override fun onClosed(ws: WebSocket, code: Int, reason: String) {
                running.set(false)
                _isConnected.value = false
                _isModelSpeaking.value = false
            }
        })
    }

    fun stop() {
        running.set(false)
        _isConnected.value = false
        _isModelSpeaking.value = false
        runCatching { webSocket?.send("""{"type":"close"}""") }
        runCatching { webSocket?.close(1000, "client_stop") }
        webSocket = null
        runCatching { recordThread?.join(400) }
        recordThread = null
        runCatching {
            audioTrack?.pause()
            audioTrack?.flush()
            audioTrack?.release()
        }
        audioTrack = null
    }

    private fun buildWsUrl(baseHttpUrl: String, token: String, sessionId: String): String {
        val clean = baseHttpUrl.trim().trimEnd('/')
        val wsBase = when {
            clean.startsWith("https://", ignoreCase = true) -> "wss://" + clean.substring(8)
            clean.startsWith("http://", ignoreCase = true) -> "ws://" + clean.substring(7)
            else -> "ws://$clean"
        }
        return "$wsBase/live/ws?token=${Uri.encode(token)}&session_id=${Uri.encode(sessionId)}"
    }

    private fun initAudioTrack() {
        val sampleRate = 24000
        val minBuf = AudioTrack.getMinBufferSize(
            sampleRate,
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
                    .setSampleRate(sampleRate)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build()
            )
            .setBufferSizeInBytes(minBuf * 2)
            .setTransferMode(AudioTrack.MODE_STREAM)
            .build()
            .apply { play() }
    }

    @SuppressLint("MissingPermission")
    private fun startMicStreaming(ws: WebSocket, onError: (String) -> Unit) {
        val sampleRate = 16000
        val minBuf = AudioRecord.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        ).coerceAtLeast(2560)

        val recorder = try {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                sampleRate,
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

        val aec = runCatching {
            if (AcousticEchoCanceler.isAvailable()) {
                AcousticEchoCanceler.create(recorder.audioSessionId)?.apply { enabled = true }
            } else null
        }.getOrNull()

        recordThread = Thread({
            val frame = ByteArray(1280) // 40ms @ 16kHz PCM16
            try {
                recorder.startRecording()
                while (running.get()) {
                    val read = recorder.read(frame, 0, frame.size)
                    if (read > 0) {
                        ws.send(frame.toByteString(0, read))
                    }
                    if (_isModelSpeaking.value && System.currentTimeMillis() - lastAudioChunkAtMs > 600) {
                        _isModelSpeaking.value = false
                    }
                }
            } catch (_: Exception) {
            } finally {
                runCatching { aec?.release() }
                runCatching { recorder.stop() }
                runCatching { recorder.release() }
            }
        }, "GeminiLiveMicThread").apply { start() }
    }
}
