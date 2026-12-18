package com.example.bro.bridge

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.os.Handler
import android.os.Looper
import android.util.Log
import androidx.core.content.ContextCompat
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.io.File
import java.util.ArrayDeque
import kotlin.concurrent.thread
import kotlin.math.sqrt

/**
 * Zero-latency offline Whisper.cpp STT client with 16kHz AudioRecord capture
 * and adaptive RMS + Zero-Crossing Rate (ZCR) Voice Activity Detection (VAD).
 */
class LocalWhisperClient(context: Context) {

    companion object {
        private const val TAG = "LocalWhisperClient"
        private const val SAMPLE_RATE = 16000
        private const val PRE_ROLL_SAMPLES = 6400 // 400ms @ 16kHz
        private const val MIN_SPEECH_MS = 650L
        private const val ASSET_MODEL_PATH = "models/ggml-tiny.bin"
        private const val LOCAL_MODEL_NAME = "ggml-tiny.bin"
        private const val SMALL_MODEL_NAME = "ggml-small-q5_1.bin"
        private const val TURBO_MODEL_NAME = "ggml-large-v3-turbo-q5_0.bin"
        private val EXTERNAL_MODEL_CANDIDATES = listOf(
            TURBO_MODEL_NAME to listOf("/sdcard/Download/BRO/$TURBO_MODEL_NAME", "/sdcard/Download/$TURBO_MODEL_NAME"),
            SMALL_MODEL_NAME to listOf("/sdcard/Download/BRO/$SMALL_MODEL_NAME", "/sdcard/Download/$SMALL_MODEL_NAME")
        )

        @Volatile
        private var nativeLoaded = false

        init {
            nativeLoaded = runCatching {
                System.loadLibrary("whisper-jni")
                true
            }.getOrElse { exc ->
                Log.w(TAG, "Failed to load whisper-jni: ${exc.message}")
                false
            }
        }
    }

    private val appContext = context.applicationContext
    private val mainHandler = Handler(Looper.getMainLooper())
    private val ctxLock = Any()

    @Volatile
    private var contextPtr: Long = 0L

    @Volatile
    private var recordingActive = false
    private var captureThread: Thread? = null

    @Volatile
    var silenceCutoffMs: Int = 1600

    @Volatile
    var vadSensitivityFactor: Float = 2.1f

    private val _isListening = MutableStateFlow(false)
    val isListening: StateFlow<Boolean> = _isListening.asStateFlow()

    private val _isTranscribing = MutableStateFlow(false)
    val isTranscribing: StateFlow<Boolean> = _isTranscribing.asStateFlow()

    private val _modelReady = MutableStateFlow(false)
    val modelReady: StateFlow<Boolean> = _modelReady.asStateFlow()

    private val _lastError = MutableStateFlow<String?>(null)
    val lastError: StateFlow<String?> = _lastError.asStateFlow()

    private external fun nativeInitFromFile(modelPath: String): Long
    private external fun nativeFreeContext(contextPtr: Long)
    private external fun nativeTranscribePcm(
        contextPtr: Long,
        pcmSamples: FloatArray,
        languageCode: String,
        numThreads: Int
    ): String

    fun isNativeAvailable(): Boolean = nativeLoaded

    fun ensureModelLoaded(): Boolean {
        if (!nativeLoaded) {
            _lastError.value = "whisper-jni native library not loaded"
            return false
        }
        synchronized(ctxLock) {
            if (contextPtr != 0L) {
                _modelReady.value = true
                return true
            }
            val modelsDir = File(appContext.filesDir, "models").apply { mkdirs() }
            var selectedModel: File? = null
            for ((modelName, extPaths) in EXTERNAL_MODEL_CANDIDATES) {
                val internalFile = File(modelsDir, modelName)
                if (!internalFile.exists() || internalFile.length() < 50L * 1024L * 1024L) {
                    for (extPath in extPaths) {
                        val sdFile = File(extPath)
                        if (sdFile.exists() && sdFile.canRead() && sdFile.length() > 50L * 1024L * 1024L) {
                            runCatching {
                                sdFile.inputStream().use { input ->
                                    internalFile.outputStream().use { output -> input.copyTo(output) }
                                }
                                Log.i(TAG, "Copied $modelName from $extPath (${internalFile.length()} bytes)")
                            }.onFailure { exc ->
                                Log.w(TAG, "Failed to copy $extPath: ${exc.message}")
                            }
                            break
                        }
                    }
                }
                if (internalFile.exists() && internalFile.length() > 50L * 1024L * 1024L) {
                    selectedModel = internalFile
                    break
                }
            }

            val modelFile = selectedModel ?: run {
                val tinyFile = File(modelsDir, LOCAL_MODEL_NAME)
                if (!tinyFile.exists() || tinyFile.length() < 1024L * 1024L) {
                    val copied = runCatching {
                        appContext.assets.open(ASSET_MODEL_PATH).use { input ->
                            tinyFile.outputStream().use { output ->
                                input.copyTo(output)
                            }
                        }
                        true
                    }.getOrElse { exc ->
                        Log.e(TAG, "Failed to unpack $ASSET_MODEL_PATH: ${exc.message}")
                        _lastError.value = "Whisper model unpack failed: ${exc.message}"
                        false
                    }
                    if (!copied) return false
                }
                tinyFile
            }
            val ptr = nativeInitFromFile(modelFile.absolutePath)
            if (ptr == 0L) {
                _lastError.value = "whisper_init_from_file returned null"
                return false
            }
            contextPtr = ptr
            _modelReady.value = true
            return true
        }
    }

    fun transcribePcm(pcmFloat: FloatArray, languageCode: String = "auto"): String {
        if (pcmFloat.isEmpty() || !ensureModelLoaded()) return ""
        val ptr = synchronized(ctxLock) { contextPtr }
        if (ptr == 0L) return ""
        return runCatching {
            nativeTranscribePcm(ptr, pcmFloat, languageCode, 4).trim()
        }.getOrElse { exc ->
            Log.e(TAG, "transcribePcm error: ${exc.message}")
            ""
        }
    }

    @SuppressLint("MissingPermission")
    fun startListening(
        localeTag: String = "auto",
        onTranscript: (String) -> Unit,
        onError: (String) -> Unit = {}
    ) {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            onError("Microphone permission not granted.")
            return
        }
        stopListening()
        recordingActive = true
        _isListening.value = true
        _lastError.value = null

        captureThread = thread(start = true, isDaemon = true, name = "bro-whisper-vad") {
            if (!ensureModelLoaded()) {
                val err = _lastError.value ?: "Whisper model unavailable"
                recordingActive = false
                _isListening.value = false
                mainHandler.post { onError(err) }
                return@thread
            }

            val frameSamples = 320 // 20ms @ 16kHz
            val minBufBytes = AudioRecord.getMinBufferSize(
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT
            ).coerceAtLeast(frameSamples * 4)

            val recorder = runCatching {
                AudioRecord(
                    MediaRecorder.AudioSource.VOICE_RECOGNITION,
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    minBufBytes * 2
                )
            }.getOrNull()

            if (recorder == null || recorder.state != AudioRecord.STATE_INITIALIZED) {
                runCatching { recorder?.release() }
                recordingActive = false
                _isListening.value = false
                mainHandler.post { onError("AudioRecord initialization failed.") }
                return@thread
            }

            val aec = runCatching {
                if (AcousticEchoCanceler.isAvailable()) {
                    AcousticEchoCanceler.create(recorder.audioSessionId)?.apply { enabled = true }
                } else null
            }.getOrNull()

            val frameBuf = ShortArray(frameSamples)
            val preRollRing = ShortArray(PRE_ROLL_SAMPLES)
            var preRollWriteIdx = 0
            var preRollCount = 0
            val utteranceSamples = ArrayList<Short>(SAMPLE_RATE * 12)

            var ambientRms = 140.0
            var calibratedFrames = 0
            var speechActive = false
            var consecutiveSpeechFrames = 0
            var speechStartMs = 0L
            var lastVoiceMs = 0L
            val startWallMs = System.currentTimeMillis()

            try {
                recorder.startRecording()
                while (recordingActive) {
                    val read = recorder.read(frameBuf, 0, frameBuf.size)
                    if (read <= 0) continue

                    val (rms, zcr) = computeRmsAndZcr(frameBuf, read)
                    val now = System.currentTimeMillis()

                    if (!speechActive) {
                        // Calibrate ambient noise floor on quiet frames
                        if (calibratedFrames < 20 || rms < ambientRms * 1.4) {
                            ambientRms = (ambientRms * 0.85) + (rms * 0.15)
                            calibratedFrames++
                        }
                        val threshold = (ambientRms * vadSensitivityFactor).coerceIn(220.0, 1400.0)
                        for (i in 0 until read) {
                            preRollRing[preRollWriteIdx] = frameBuf[i]
                            preRollWriteIdx = (preRollWriteIdx + 1) % PRE_ROLL_SAMPLES
                            if (preRollCount < PRE_ROLL_SAMPLES) preRollCount++
                        }

                        val isSpeechFrame = rms > threshold && zcr in 0.015..0.48
                        if (isSpeechFrame) {
                            consecutiveSpeechFrames++
                        } else {
                            consecutiveSpeechFrames = 0
                        }
                        if (consecutiveSpeechFrames >= 3) {
                            speechActive = true
                            speechStartMs = now
                            lastVoiceMs = now
                            val startIdx = if (preRollCount == PRE_ROLL_SAMPLES) preRollWriteIdx else 0
                            for (i in 0 until preRollCount) {
                                utteranceSamples.add(preRollRing[(startIdx + i) % PRE_ROLL_SAMPLES])
                            }
                            preRollCount = 0
                            preRollWriteIdx = 0
                        } else if (now - startWallMs > 12_000L) {
                            break
                        }
                    } else {
                        for (i in 0 until read) utteranceSamples.add(frameBuf[i])
                        val holdThreshold = (ambientRms * (vadSensitivityFactor * 0.78)).coerceIn(160.0, 1000.0)
                        if (rms > holdThreshold && zcr in 0.01..0.52) {
                            lastVoiceMs = now
                        }
                        val silenceMs = now - lastVoiceMs
                        val speechDurMs = now - speechStartMs
                        if (silenceMs >= silenceCutoffMs && speechDurMs >= MIN_SPEECH_MS) {
                            break
                        }
                        if (speechDurMs >= 20_000L) {
                            break
                        }
                    }
                }
            } finally {
                recordingActive = false
                _isListening.value = false
                runCatching { recorder.stop() }
                runCatching { aec?.release() }
                runCatching { recorder.release() }
            }

            if (utteranceSamples.size < (SAMPLE_RATE * MIN_SPEECH_MS / 1000L).toInt()) {
                mainHandler.post { onError("No speech detected.") }
                return@thread
            }

            _isTranscribing.value = true
            var peakAmp = 0.0f
            val floatPcm = FloatArray(utteranceSamples.size) { i ->
                val v = utteranceSamples[i] / 32768.0f
                val av = kotlin.math.abs(v)
                if (av > peakAmp) peakAmp = av
                v
            }
            Log.i(TAG, "Whisper capture ready: samples=${floatPcm.size} peakAmp=${"%.4f".format(peakAmp)}")
            val lang = when {
                localeTag.startsWith("en", ignoreCase = true) -> "en"
                localeTag.startsWith("ta", ignoreCase = true) -> "ta"
                else -> "ta"
            }
            val rawText = transcribePcm(floatPcm, lang)
            val text = filterHallucination(rawText)
            _isTranscribing.value = false

            if (text.isNotBlank()) {
                mainHandler.post { onTranscript(text) }
            } else {
                if (rawText.isNotBlank()) {
                    Log.w(TAG, "Dropped Whisper hallucination/punctuation artifact: '$rawText'")
                }
                mainHandler.post { onError("Could not transcribe speech offline.") }
            }
        }
    }

    fun stopListening() {
        recordingActive = false
        _isListening.value = false
        runCatching { captureThread?.join(250) }
        captureThread = null
    }

    fun release() {
        stopListening()
        synchronized(ctxLock) {
            if (contextPtr != 0L) {
                nativeFreeContext(contextPtr)
                contextPtr = 0L
            }
            _modelReady.value = false
        }
    }

    private fun filterHallucination(raw: String): String {
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) return ""
        val hasLettersOrDigits = trimmed.any { it.isLetterOrDigit() }
        if (!hasLettersOrDigits) return ""
        val tokens = trimmed.split(Regex("\\s+")).filter { it.isNotBlank() }
        if (tokens.size >= 4) {
            var streak = 1
            for (i in 1 until tokens.size) {
                if (tokens[i].equals(tokens[i - 1], ignoreCase = true)) {
                    streak++
                    if (streak >= 3) return ""
                } else {
                    streak = 1
                }
            }
        }
        val phraseParts = trimmed.split(Regex("[,.;!?]+")).map { it.trim() }.filter { it.isNotEmpty() }
        if (phraseParts.size >= 3 && phraseParts.groupingBy { it.lowercase() }.eachCount().values.any { it >= 3 }) {
            return ""
        }
        return trimmed
    }

    private fun computeRmsAndZcr(buf: ShortArray, len: Int): Pair<Double, Double> {
        if (len <= 1) return 0.0 to 0.0
        var sumSq = 0.0
        var crossings = 0
        var prev = buf[0].toInt()
        sumSq += prev.toDouble() * prev.toDouble()
        for (i in 1 until len) {
            val cur = buf[i].toInt()
            sumSq += cur.toDouble() * cur.toDouble()
            if ((prev >= 0 && cur < 0) || (prev < 0 && cur >= 0)) {
                crossings++
            }
            prev = cur
        }
        val rms = sqrt(sumSq / len)
        val zcr = crossings.toDouble() / (len - 1)
        return rms to zcr
    }
}
