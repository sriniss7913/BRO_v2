package com.example.bro.bridge

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.ParcelFileDescriptor
import android.speech.RecognitionListener
import android.util.Log
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import androidx.core.content.ContextCompat
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.io.ByteArrayOutputStream
import java.util.ArrayDeque
import java.util.Locale
import java.util.UUID
import kotlin.concurrent.thread
import kotlin.math.sqrt

class LocalSpeechController(context: Context) {

    private val appContext = context.applicationContext
    private var speechRecognizer: SpeechRecognizer? = null
    private var tts: TextToSpeech? = null
    private var ttsReady = false
    private var pendingSpeakText: String? = null
    private var activeLocaleTag = BridgeConfig.DEFAULT_LOCALE
    @Volatile private var bargeInActive = false
    @Volatile private var communicationModeActive = false
    @Volatile var vadSensitivityFactor: Float = 2.0f
    @Volatile var vadManualFloorEnabled: Boolean = false
    @Volatile var vadManualFloorRms: Float = 260f
    @Volatile var speechSilenceCutoffMs: Int = 1800
    @Volatile var bargeInFactor: Float = 2.4f
    private var bargeInThread: Thread? = null
    private val mainHandler = Handler(Looper.getMainLooper())

    private val _isListening = MutableStateFlow(false)
    val isListening: StateFlow<Boolean> = _isListening.asStateFlow()

    private val _isSpeaking = MutableStateFlow(false)
    val isSpeaking: StateFlow<Boolean> = _isSpeaking.asStateFlow()

    private val _partialText = MutableStateFlow("")
    val partialText: StateFlow<String> = _partialText.asStateFlow()

    private val _missingLanguage = MutableStateFlow<String?>(null)
    val missingLanguage: StateFlow<String?> = _missingLanguage.asStateFlow()

    private val _speechError = MutableStateFlow<String?>(null)
    val speechError: StateFlow<String?> = _speechError.asStateFlow()

    private val _ttsFinishedTick = MutableStateFlow(0)
    val ttsFinishedTick: StateFlow<Int> = _ttsFinishedTick.asStateFlow()

    private val _sttNoMatchTick = MutableStateFlow(0)
    val sttNoMatchTick: StateFlow<Int> = _sttNoMatchTick.asStateFlow()

    private val _ambientNoiseRms = MutableStateFlow(0)
    val ambientNoiseRms: StateFlow<Int> = _ambientNoiseRms.asStateFlow()

    private val _activeSpeechThreshold = MutableStateFlow(280)
    val activeSpeechThreshold: StateFlow<Int> = _activeSpeechThreshold.asStateFlow()

    fun updateAudioTuning(
        sensitivityFactor: Float,
        manualFloorEnabled: Boolean,
        manualFloorRms: Float,
        silenceCutoffMs: Int,
        bargeFactor: Float
    ) {
        vadSensitivityFactor = sensitivityFactor.coerceIn(1.2f, 4.0f)
        vadManualFloorEnabled = manualFloorEnabled
        vadManualFloorRms = manualFloorRms.coerceIn(80f, 1500f)
        speechSilenceCutoffMs = silenceCutoffMs.coerceIn(800, 3500)
        bargeInFactor = bargeFactor.coerceIn(1.5f, 4.0f)
    }

    @SuppressLint("MissingPermission")
    fun calibrateNow(onDone: (Int, Int) -> Unit = { _, _ -> }) {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            return
        }
        thread(start = true, isDaemon = true, name = "bro-calibrate") {
            val sampleRate = 16000
            val frameSamples = 1280 // 80ms
            val minBuf = AudioRecord.getMinBufferSize(
                sampleRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT
            ).coerceAtLeast(frameSamples * 4)
            val record = runCatching {
                AudioRecord(
                    MediaRecorder.AudioSource.VOICE_RECOGNITION,
                    sampleRate,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    minBuf
                )
            }.getOrNull() ?: return@thread
            if (record.state != AudioRecord.STATE_INITIALIZED) {
                record.release()
                return@thread
            }
            val buf = ShortArray(frameSamples)
            val samples = ArrayList<Double>(8)
            try {
                record.startRecording()
                var warmup = 2
                while (samples.size < 8) {
                    val read = record.read(buf, 0, frameSamples)
                    if (read <= 0) continue
                    if (warmup > 0) {
                        warmup--
                        continue
                    }
                    var sum = 0.0
                    for (i in 0 until read) sum += buf[i].toDouble()
                    val mean = sum / read
                    var sumSq = 0.0
                    for (i in 0 until read) {
                        val ac = buf[i].toDouble() - mean
                        sumSq += ac * ac
                    }
                    samples.add(sqrt(sumSq / read))
                }
            } catch (_: Exception) {
            } finally {
                runCatching { record.stop() }
                runCatching { record.release() }
            }
            if (samples.isNotEmpty()) {
                val sorted = samples.sorted()
                val median = sorted[sorted.size / 2].coerceAtMost(700.0)
                val headset = isHeadsetConnected()
                val minFloor = if (headset) 160.0 else 220.0
                val threshold = if (vadManualFloorEnabled) {
                    vadManualFloorRms.toDouble()
                } else {
                    maxOf(minFloor, median * vadSensitivityFactor.toDouble())
                }
                val medInt = median.toInt()
                val thrInt = threshold.toInt()
                _ambientNoiseRms.value = medInt
                _activeSpeechThreshold.value = thrInt
                mainHandler.post { onDone(medInt, thrInt) }
            }
        }
    }

    init {
        initTts()
    }

    private fun updateTtsAudioAttributes(useCommunicationPath: Boolean) {
        tts?.setAudioAttributes(
            AudioAttributes.Builder()
                .setUsage(
                    if (useCommunicationPath) AudioAttributes.USAGE_VOICE_COMMUNICATION
                    else AudioAttributes.USAGE_MEDIA
                )
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build()
        )
    }

    private fun initTts() {
        tts = TextToSpeech(appContext) { status ->
            if (status == TextToSpeech.SUCCESS) {
                ttsReady = true
                updateTtsAudioAttributes(useCommunicationPath = communicationModeActive && !isHeadsetConnected())
                tts?.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                    override fun onStart(utteranceId: String?) {
                        _isSpeaking.value = true
                    }

                    override fun onDone(utteranceId: String?) {
                        _isSpeaking.value = false
                        _ttsFinishedTick.value += 1
                    }

                    @Deprecated("Deprecated in Java")
                    override fun onError(utteranceId: String?) {
                        _isSpeaking.value = false
                        _speechError.value = "TTS playback error"
                        _ttsFinishedTick.value += 1
                    }

                    override fun onError(utteranceId: String?, errorCode: Int) {
                        _isSpeaking.value = false
                        _speechError.value = "TTS playback error ($errorCode)"
                        _ttsFinishedTick.value += 1
                    }
                })
                applyLocale(activeLocaleTag)
                pendingSpeakText?.let { queued ->
                    pendingSpeakText = null
                    speak(queued)
                }
            } else {
                ttsReady = false
                _speechError.value = "TTS engine init failed (status=$status)"
            }
        }
    }

    fun applyLocale(localeTag: String) {
        activeLocaleTag = localeTag
        val engine = tts ?: return
        if (!ttsReady) return
        val locale = Locale.forLanguageTag(localeTag)
        val avail = engine.isLanguageAvailable(locale)
        if (avail == TextToSpeech.LANG_MISSING_DATA || avail == TextToSpeech.LANG_NOT_SUPPORTED) {
            _missingLanguage.value = localeTag
            val fallbacks = listOf(
                Locale.forLanguageTag("en-IN"),
                Locale.US,
                Locale.getDefault()
            )
            for (fb in fallbacks) {
                if (engine.isLanguageAvailable(fb) >= TextToSpeech.LANG_AVAILABLE) {
                    engine.language = fb
                    break
                }
            }
        } else {
            _missingLanguage.value = null
            engine.language = locale
        }
    }

    fun openTtsDataInstaller() {
        val intent = Intent(TextToSpeech.Engine.ACTION_INSTALL_TTS_DATA).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        runCatching { appContext.startActivity(intent) }
    }

    fun speak(text: String) {
        val clean = text
            .replace(Regex("""(?is)\n\s*(sources|references)\s*:[\s\S]*$"""), "")
            .replace(Regex("""\[([^\]]+)\]\(https?://[^)]+\)""")) { it.groupValues[1] }
            .replace(Regex("""https?://\S+"""), "")
            .replace(Regex("""\[(WEB|MEMORY|USER_MD|FILE)[^\]]*\]"""), "")
            .replace(Regex("[*_`#]+"), " ")
            .replace(Regex("\\s+"), " ")
            .trim()
            .take(3500)
        if (clean.isEmpty()) return
        if (!ttsReady || tts == null) {
            pendingSpeakText = clean
            if (tts == null) initTts()
            return
        }
        stopSpeaking()
        applyLocale(activeLocaleTag)
        val useComm = communicationModeActive && !isHeadsetConnected()
        updateTtsAudioAttributes(useCommunicationPath = useComm)
        val utteranceId = UUID.randomUUID().toString()
        val params = Bundle().apply {
            putInt(
                TextToSpeech.Engine.KEY_PARAM_STREAM,
                if (useComm) AudioManager.STREAM_VOICE_CALL else AudioManager.STREAM_MUSIC
            )
        }
        val rc = tts?.speak(clean, TextToSpeech.QUEUE_FLUSH, params, utteranceId)
        if (rc == TextToSpeech.ERROR) {
            _isSpeaking.value = false
            _speechError.value = "TTS speak() failed. Check Android Text-to-Speech settings."
        }
    }

    fun stopSpeaking() {
        stopBargeInMonitor()
        tts?.stop()
        _isSpeaking.value = false
    }

    fun isHeadsetConnected(): Boolean {
        val am = appContext.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return false
        return am.getDevices(AudioManager.GET_DEVICES_OUTPUTS).any { d ->
            d.type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP ||
                d.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO ||
                d.type == AudioDeviceInfo.TYPE_BLE_HEADSET ||
                d.type == AudioDeviceInfo.TYPE_WIRED_HEADSET ||
                d.type == AudioDeviceInfo.TYPE_WIRED_HEADPHONES ||
                d.type == AudioDeviceInfo.TYPE_USB_HEADSET
        }
    }

    fun setCommunicationAudioMode(enabled: Boolean) {
        val am = appContext.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
        val headset = isHeadsetConnected()
        communicationModeActive = enabled && !headset
        // On headsets, keep MODE_NORMAL + USAGE_MEDIA so A2DP stereo output works cleanly;
        // on phone speaker, use MODE_IN_COMMUNICATION + hardware AEC.
        if (enabled && !headset) {
            am.mode = AudioManager.MODE_IN_COMMUNICATION
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                val speaker = am.availableCommunicationDevices.firstOrNull {
                    it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER
                }
                if (speaker != null) {
                    am.setCommunicationDevice(speaker)
                } else {
                    @Suppress("DEPRECATION")
                    am.isSpeakerphoneOn = true
                }
            } else {
                @Suppress("DEPRECATION")
                am.isSpeakerphoneOn = true
            }
        } else {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                runCatching { am.clearCommunicationDevice() }
            }
            @Suppress("DEPRECATION")
            am.isSpeakerphoneOn = false
            am.mode = AudioManager.MODE_NORMAL
        }
    }

    @SuppressLint("MissingPermission")
    fun startBargeInMonitor(onBargeIn: () -> Unit) {
        if (bargeInActive) return
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            return
        }
        val sampleRate = 16000
        val frameSamples = 1280 // 80ms
        val minBuf = AudioRecord.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        ).coerceAtLeast(frameSamples * 4)

        val record = runCatching {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                sampleRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                minBuf
            )
        }.getOrNull() ?: return

        if (record.state != AudioRecord.STATE_INITIALIZED) {
            record.release()
            return
        }

        val aec = if (AcousticEchoCanceler.isAvailable()) {
            runCatching { AcousticEchoCanceler.create(record.audioSessionId)?.apply { enabled = true } }.getOrNull()
        } else null

        val headset = isHeadsetConnected()
        val minFloor = if (headset) 650.0 else 1350.0
        val maxCap = 7000.0
        bargeInActive = true
        bargeInThread = thread(start = true, isDaemon = true, name = "bro-barge-in") {
            val buf = ShortArray(frameSamples)
            val calSamples = ArrayList<Double>(5)
            var threshold = minFloor
            var calibrated = false
            var hits = 0
            var triggered = false
            try {
                record.startRecording()
                // Ignore first ~160ms of TTS start transient
                var warmup = 2
                while (bargeInActive && _isSpeaking.value) {
                    val read = record.read(buf, 0, frameSamples)
                    if (read <= 0) continue
                    if (warmup > 0) {
                        warmup--
                        continue
                    }
                    var sum = 0.0
                    for (i in 0 until read) {
                        sum += buf[i].toDouble()
                    }
                    val mean = sum / read
                    var sumSq = 0.0
                    for (i in 0 until read) {
                        val ac = buf[i].toDouble() - mean
                        sumSq += ac * ac
                    }
                    val rms = sqrt(sumSq / read)
                    if (!calibrated) {
                        calSamples.add(rms)
                        if (calSamples.size >= 5) {
                            val sorted = calSamples.sorted()
                            val median = sorted[sorted.size / 2]
                            threshold = maxOf(minFloor, (median * bargeInFactor.toDouble()).coerceAtMost(maxCap))
                            calibrated = true
                            Log.d("BRO_BARGE", "Calibrated headset=$headset median=$median threshold=$threshold")
                        }
                        continue
                    }
                    if (rms >= threshold) {
                        hits++
                        if (hits >= 3) {
                            Log.d("BRO_BARGE", "Triggered barge-in rms=$rms threshold=$threshold")
                            bargeInActive = false
                            triggered = true
                            break
                        }
                    } else {
                        hits = 0
                    }
                }
            } catch (e: Exception) {
                Log.w("BRO_BARGE", "Barge-in monitor error: ${e.message}")
            } finally {
                runCatching { record.stop() }
                runCatching { aec?.release() }
                runCatching { record.release() }
            }
            if (triggered) {
                // Wait 150ms after AudioRecord.release() before opening SpeechRecognizer
                mainHandler.postDelayed({
                    stopSpeaking()
                    onBargeIn()
                }, 150L)
            }
        }
    }

    fun stopBargeInMonitor() {
        bargeInActive = false
        bargeInThread = null
    }

    private var consecutiveServerDisconnects = 0
    @Volatile private var audioPipeActive = false
    private var audioPipeThread: Thread? = null
    private var readPipeFd: ParcelFileDescriptor? = null

    private fun stopAudioPipe() {
        audioPipeActive = false
        audioPipeThread = null
        runCatching { readPipeFd?.close() }
        readPipeFd = null
    }

    @SuppressLint("MissingPermission")
    private fun attachAecAudioPipe(intent: Intent): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return false
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            return false
        }
        val sampleRate = 16000
        val frameSamples = 1280 // 80ms
        val minBuf = AudioRecord.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        ).coerceAtLeast(frameSamples * 4)

        val record = runCatching {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                sampleRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                minBuf
            )
        }.getOrNull() ?: return false

        if (record.state != AudioRecord.STATE_INITIALIZED) {
            record.release()
            return false
        }

        val pipe = runCatching { ParcelFileDescriptor.createPipe() }.getOrNull() ?: run {
            record.release()
            return false
        }
        val readFd = pipe[0]
        val writeFd = pipe[1]
        readPipeFd = readFd

        val aec = if (AcousticEchoCanceler.isAvailable()) {
            runCatching { AcousticEchoCanceler.create(record.audioSessionId)?.apply { enabled = true } }.getOrNull()
        } else null

        intent.putExtra(RecognizerIntent.EXTRA_AUDIO_SOURCE, readFd)
        intent.putExtra(RecognizerIntent.EXTRA_AUDIO_SOURCE_CHANNEL_COUNT, 1)
        intent.putExtra(RecognizerIntent.EXTRA_AUDIO_SOURCE_ENCODING, AudioFormat.ENCODING_PCM_16BIT)
        intent.putExtra(RecognizerIntent.EXTRA_AUDIO_SOURCE_SAMPLING_RATE, sampleRate)

        audioPipeActive = true
        audioPipeThread = thread(start = true, isDaemon = true, name = "bro-aec-stt-pipe") {
            val shortBuf = ShortArray(frameSamples)
            val byteBuf = ByteArray(frameSamples * 2)
            val out = ParcelFileDescriptor.AutoCloseOutputStream(writeFd)
            try {
                record.startRecording()
                while (audioPipeActive) {
                    val read = record.read(shortBuf, 0, frameSamples)
                    if (read <= 0) continue
                    for (i in 0 until read) {
                        val s = shortBuf[i].toInt()
                        byteBuf[i * 2] = (s and 0xFF).toByte()
                        byteBuf[i * 2 + 1] = ((s shr 8) and 0xFF).toByte()
                    }
                    out.write(byteBuf, 0, read * 2)
                }
            } catch (_: Exception) {
            } finally {
                runCatching { out.close() }
                runCatching { record.stop() }
                runCatching { aec?.release() }
                runCatching { record.release() }
            }
        }
        return true
    }

    fun startListening(
        localeTag: String,
        allowDuringTts: Boolean = false,
        onFinalResult: (String) -> Unit
    ) {
        if (!SpeechRecognizer.isRecognitionAvailable(appContext)) {
            _speechError.value = "Speech recognition service unavailable on this device."
            return
        }
        if (!allowDuringTts) {
            stopSpeaking()
        }
        stopAudioPipe()
        _speechError.value = null
        _partialText.value = ""
        activeLocaleTag = localeTag

        speechRecognizer?.destroy()
        speechRecognizer = SpeechRecognizer.createSpeechRecognizer(appContext).apply {
            setRecognitionListener(object : RecognitionListener {
                override fun onReadyForSpeech(params: Bundle?) {
                    consecutiveServerDisconnects = 0
                    _isListening.value = true
                }

                override fun onBeginningOfSpeech() {}
                override fun onRmsChanged(rmsdB: Float) {}
                override fun onBufferReceived(buffer: ByteArray?) {}

                override fun onEndOfSpeech() {
                    _isListening.value = false
                }

                override fun onError(error: Int) {
                    stopAudioPipe()
                    _isListening.value = false
                    _partialText.value = ""
                    when (error) {
                        SpeechRecognizer.ERROR_NO_MATCH,
                        SpeechRecognizer.ERROR_SPEECH_TIMEOUT -> {
                            _sttNoMatchTick.value += 1
                        }
                        SpeechRecognizer.ERROR_SERVER_DISCONNECTED,
                        SpeechRecognizer.ERROR_RECOGNIZER_BUSY -> {
                            runCatching { speechRecognizer?.destroy() }
                            speechRecognizer = null
                            if (consecutiveServerDisconnects < 2) {
                                consecutiveServerDisconnects++
                                mainHandler.postDelayed({ _sttNoMatchTick.value += 1 }, 250L)
                            } else {
                                _speechError.value = "Mic error ($error)"
                            }
                        }
                        SpeechRecognizer.ERROR_CLIENT -> Unit
                        else -> _speechError.value = "Mic error ($error)"
                    }
                }

                override fun onResults(results: Bundle?) {
                    stopAudioPipe()
                    consecutiveServerDisconnects = 0
                    _isListening.value = false
                    _partialText.value = ""
                    val matches = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                    val finalText = matches?.firstOrNull()?.trim().orEmpty()
                    if (finalText.isNotEmpty()) {
                        onFinalResult(finalText)
                    } else {
                        _sttNoMatchTick.value += 1
                    }
                }

                override fun onPartialResults(partialResults: Bundle?) {
                    val partial = partialResults
                        ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()
                        ?.trim()
                        .orEmpty()
                    if (partial.isNotEmpty() && _isSpeaking.value) {
                        // Immediate seamless barge-in: stop TTS while keeping this exact STT stream open!
                        stopSpeaking()
                    }
                    _partialText.value = partial
                }

                override fun onEvent(eventType: Int, params: Bundle?) {}
            })
        }

        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            putExtra(RecognizerIntent.EXTRA_LANGUAGE, localeTag)
            putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
            putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
            putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_COMPLETE_SILENCE_LENGTH_MILLIS, speechSilenceCutoffMs.toLong())
            putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_POSSIBLY_COMPLETE_SILENCE_LENGTH_MILLIS, (speechSilenceCutoffMs * 0.85).toLong())
            putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_MINIMUM_LENGTH_MILLIS, 1500L)
        }
        _isListening.value = true
        speechRecognizer?.startListening(intent)
    }

    fun cancelListening() {
        stopAudioPipe()
        speechRecognizer?.cancel()
        _isListening.value = false
        _partialText.value = ""
    }

    @Volatile private var vadActive = false
    private var vadThread: Thread? = null

    @SuppressLint("MissingPermission")
    fun startVadLoop(
        isBusyProvider: () -> Boolean,
        onUtteranceCaptured: (ByteArray) -> Unit
    ) {
        if (vadActive) return
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            _speechError.value = "Microphone permission is required."
            return
        }
        val sampleRate = 16000
        val frameSamples = 1280 // 80ms
        val frameBytes = frameSamples * 2
        val minBuf = AudioRecord.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        ).coerceAtLeast(frameBytes * 4)

        val record = runCatching {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                sampleRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                minBuf
            )
        }.getOrNull() ?: run {
            _speechError.value = "Could not open AudioRecord for VAD."
            return
        }

        if (record.state != AudioRecord.STATE_INITIALIZED) {
            record.release()
            _speechError.value = "AudioRecord init failed."
            return
        }

        val aec = if (AcousticEchoCanceler.isAvailable()) {
            runCatching { AcousticEchoCanceler.create(record.audioSessionId)?.apply { enabled = true } }.getOrNull()
        } else null

        vadActive = true
        _speechError.value = null
        _isListening.value = true
        val headset = isHeadsetConnected()

        vadThread = thread(start = true, isDaemon = true, name = "bro-vad-loop") {
            val shortBuf = ShortArray(frameSamples)
            val preRoll = ArrayDeque<ByteArray>(5)
            val calSamples = ArrayList<Double>(6)
            var calibrated = false
            var idleThreshold = if (headset) 220.0 else 320.0
            var warmup = 2
            var recording = false
            var speechFrames = 0
            var silentFrames = 0
            var bargeHits = 0
            val captured = ByteArrayOutputStream()

            try {
                record.startRecording()
                while (vadActive) {
                    val read = record.read(shortBuf, 0, frameSamples)
                    if (read <= 0) continue

                    val pcm = ByteArray(read * 2)
                    var sum = 0.0
                    for (i in 0 until read) {
                        val s = shortBuf[i].toInt()
                        pcm[i * 2] = (s and 0xFF).toByte()
                        pcm[i * 2 + 1] = ((s shr 8) and 0xFF).toByte()
                        sum += shortBuf[i].toDouble()
                    }
                    val mean = sum / read
                    var sumSq = 0.0
                    for (i in 0 until read) {
                        val ac = shortBuf[i].toDouble() - mean
                        sumSq += ac * ac
                    }
                    val rms = sqrt(sumSq / read)

                    if (warmup > 0) {
                        warmup--
                        continue
                    }

                    if (!calibrated) {
                        calSamples.add(rms)
                        if (calSamples.size >= 6) {
                            val sorted = calSamples.sorted()
                            val median = sorted[sorted.size / 2].coerceAtMost(700.0)
                            idleThreshold = if (vadManualFloorEnabled) {
                                vadManualFloorRms.toDouble()
                            } else {
                                maxOf(if (headset) 160.0 else 220.0, median * vadSensitivityFactor.toDouble())
                            }
                            _ambientNoiseRms.value = median.toInt()
                            _activeSpeechThreshold.value = idleThreshold.toInt()
                            calibrated = true
                            Log.d("BRO_VAD", "Calibrated median=$median idleThreshold=$idleThreshold manual=$vadManualFloorEnabled factor=$vadSensitivityFactor headset=$headset")
                        }
                        continue
                    }

                    if (isBusyProvider() && !_isSpeaking.value) {
                        preRoll.clear()
                        continue
                    }

                    if (!recording) {
                        if (preRoll.size >= 5) preRoll.removeFirst()
                        preRoll.addLast(pcm)

                        if (_isSpeaking.value) {
                            val bargeThreshold = maxOf(if (headset) 550.0 else 1050.0, idleThreshold * (bargeInFactor / 1.2))
                            if (rms >= bargeThreshold) {
                                bargeHits++
                                if (bargeHits >= 3) {
                                    Log.d("BRO_VAD", "VAD barge-in rms=$rms threshold=$bargeThreshold")
                                    bargeHits = 0
                                    mainHandler.post { stopSpeaking() }
                                    recording = true
                                    speechFrames = 3
                                    silentFrames = 0
                                    captured.reset()
                                    for (chunk in preRoll) captured.write(chunk)
                                    preRoll.clear()
                                    mainHandler.post { _partialText.value = "Listening (VAD)..." }
                                }
                            } else {
                                bargeHits = 0
                            }
                        } else if (rms >= idleThreshold) {
                            recording = true
                            speechFrames = 1
                            silentFrames = 0
                            captured.reset()
                            for (chunk in preRoll) captured.write(chunk)
                            preRoll.clear()
                            mainHandler.post { _partialText.value = "Listening (VAD)..." }
                        }
                    } else {
                        captured.write(pcm)
                        if (rms >= idleThreshold * 0.72) {
                            speechFrames++
                            silentFrames = 0
                        } else {
                            silentFrames++
                        }
                        // Dynamic silence cutoff from user setting (default ~1.8s -> 22 frames); max ~20s (250 frames)
                        val silentFrameLimit = (speechSilenceCutoffMs / 80).coerceIn(8, 45)
                        if (silentFrames >= silentFrameLimit || (captured.size() >= frameBytes * 250)) {
                            recording = false
                            val pcmBytes = captured.toByteArray()
                            captured.reset()
                            if (speechFrames >= 3) {
                                val wav = encodeWav16kMono(pcmBytes)
                                mainHandler.post {
                                    _partialText.value = ""
                                    onUtteranceCaptured(wav)
                                }
                            } else {
                                mainHandler.post { _partialText.value = "" }
                            }
                        }
                    }
                }
            } catch (e: Exception) {
                Log.w("BRO_VAD", "VAD loop error: ${e.message}")
            } finally {
                runCatching { record.stop() }
                runCatching { aec?.release() }
                runCatching { record.release() }
                mainHandler.post {
                    _isListening.value = false
                    _partialText.value = ""
                }
            }
        }
    }

    fun stopVadLoop() {
        vadActive = false
        vadThread = null
        _isListening.value = false
        _partialText.value = ""
    }

    private fun encodeWav16kMono(pcm: ByteArray): ByteArray {
        val totalDataLen = pcm.size + 36
        val byteRate = 16000 * 2
        val header = ByteArray(44)
        header[0] = 'R'.code.toByte(); header[1] = 'I'.code.toByte(); header[2] = 'F'.code.toByte(); header[3] = 'F'.code.toByte()
        header[4] = (totalDataLen and 0xff).toByte()
        header[5] = ((totalDataLen shr 8) and 0xff).toByte()
        header[6] = ((totalDataLen shr 16) and 0xff).toByte()
        header[7] = ((totalDataLen shr 24) and 0xff).toByte()
        header[8] = 'W'.code.toByte(); header[9] = 'A'.code.toByte(); header[10] = 'V'.code.toByte(); header[11] = 'E'.code.toByte()
        header[12] = 'f'.code.toByte(); header[13] = 'm'.code.toByte(); header[14] = 't'.code.toByte(); header[15] = ' '.code.toByte()
        header[16] = 16; header[17] = 0; header[18] = 0; header[19] = 0
        header[20] = 1; header[21] = 0 // PCM
        header[22] = 1; header[23] = 0 // mono
        header[24] = (16000 and 0xff).toByte()
        header[25] = ((16000 shr 8) and 0xff).toByte()
        header[26] = ((16000 shr 16) and 0xff).toByte()
        header[27] = ((16000 shr 24) and 0xff).toByte()
        header[28] = (byteRate and 0xff).toByte()
        header[29] = ((byteRate shr 8) and 0xff).toByte()
        header[30] = ((byteRate shr 16) and 0xff).toByte()
        header[31] = ((byteRate shr 24) and 0xff).toByte()
        header[32] = 2; header[33] = 0
        header[34] = 16; header[35] = 0
        header[36] = 'd'.code.toByte(); header[37] = 'a'.code.toByte(); header[38] = 't'.code.toByte(); header[39] = 'a'.code.toByte()
        header[40] = (pcm.size and 0xff).toByte()
        header[41] = ((pcm.size shr 8) and 0xff).toByte()
        header[42] = ((pcm.size shr 16) and 0xff).toByte()
        header[43] = ((pcm.size shr 24) and 0xff).toByte()
        return header + pcm
    }

    fun destroy() {
        stopBargeInMonitor()
        stopVadLoop()
        stopAudioPipe()
        setCommunicationAudioMode(false)
        runCatching { speechRecognizer?.cancel() }
        runCatching { speechRecognizer?.destroy() }
        speechRecognizer = null
        runCatching { tts?.stop() }
        runCatching { tts?.shutdown() }
        tts = null
        ttsReady = false
        _isListening.value = false
        _isSpeaking.value = false
    }
}
