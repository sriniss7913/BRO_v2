package com.example.bro.bridge

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.util.Log
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.KeywordSpotter
import com.k2fsa.sherpa.onnx.KeywordSpotterConfig
import com.k2fsa.sherpa.onnx.OnlineModelConfig
import com.k2fsa.sherpa.onnx.OnlineStream
import com.k2fsa.sherpa.onnx.OnlineTransducerModelConfig
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.ln
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * Offline custom wake-word engine powered by Sherpa-ONNX Zipformer KWS +
 * optional 3-sample "Hey Google"-style spectral voiceprint verification.
 */
class BroWakeWordEngine(context: Context) {

    companion object {
        private const val TAG = "BRO_WAKE_WORD"
        private const val SAMPLE_RATE = 16000
        private const val CHUNK_SAMPLES = 1600 // 100 ms
        private const val RING_SAMPLES = SAMPLE_RATE * 2 // 2 s rolling buffer
        private const val VOICEPRINT_BANDS = 16
        private const val VOICEPRINT_MIN_COSINE = 0.62f

        fun encodePhraseToBpeTokens(phrase: String, vocab: Set<String>): String {
            val words = phrase.trim().uppercase()
                .replace(Regex("[^A-Z0-9' ]"), " ")
                .split(Regex("\\s+"))
                .filter { it.isNotBlank() }
            if (words.isEmpty()) return "▁HE Y ▁B R O"
            val out = mutableListOf<String>()
            for (word in words) {
                val target = "▁$word"
                var idx = 0
                while (idx < target.length) {
                    var matched: String? = null
                    var end = target.length
                    while (end > idx) {
                        val sub = target.substring(idx, end)
                        if (vocab.contains(sub)) {
                            matched = sub
                            break
                        }
                        end--
                    }
                    if (matched != null) {
                        out.add(matched)
                        idx += matched.length
                    } else {
                        val ch = target.substring(idx, idx + 1)
                        if (vocab.contains(ch)) out.add(ch)
                        idx++
                    }
                }
            }
            return out.joinToString(" ")
        }

        /**
         * Computes a lightweight normalized 16-band log-spectral voiceprint over voiced frames.
         */
        fun computeVoiceprint(samples: FloatArray): FloatArray? {
            if (samples.size < 3200) return null
            val frameSize = 400 // 25 ms
            val hop = 160 // 10 ms
            val bins = VOICEPRINT_BANDS
            val acc = DoubleArray(bins)
            var voicedFrames = 0
            // Goertzel-spaced frequencies from 120 Hz to 3800 Hz
            val freqs = DoubleArray(bins) { i -> 120.0 + i * ((3800.0 - 120.0) / (bins - 1)) }

            var pos = 0
            while (pos + frameSize <= samples.size) {
                var energy = 0.0
                for (i in 0 until frameSize) {
                    val s = samples[pos + i].toDouble()
                    energy += s * s
                }
                val rms = sqrt(energy / frameSize)
                if (rms > 0.015) {
                    voicedFrames++
                    for (b in 0 until bins) {
                        val omega = 2.0 * PI * freqs[b] / SAMPLE_RATE
                        val coeff = 2.0 * cos(omega)
                        var q1 = 0.0
                        var q2 = 0.0
                        for (i in 0 until frameSize) {
                            val win = 0.54 - 0.46 * cos(2.0 * PI * i / (frameSize - 1))
                            val q0 = coeff * q1 - q2 + samples[pos + i] * win
                            q2 = q1
                            q1 = q0
                        }
                        val magSq = (q1 * q1 + q2 * q2 - q1 * q2 * coeff).coerceAtLeast(1e-9)
                        acc[b] += ln(1.0 + sqrt(magSq))
                    }
                }
                pos += hop
            }
            if (voicedFrames < 6) return null
            val vec = FloatArray(bins) { i -> (acc[i] / voicedFrames).toFloat() }
            var norm = 0.0
            for (v in vec) norm += v * v
            val inv = (1.0 / sqrt(norm).coerceAtLeast(1e-6)).toFloat()
            for (i in vec.indices) vec[i] *= inv
            return vec
        }

        fun averageVoiceprints(list: List<FloatArray>): FloatArray? {
            if (list.isEmpty()) return null
            val avg = FloatArray(VOICEPRINT_BANDS)
            for (vp in list) {
                if (vp.size != VOICEPRINT_BANDS) continue
                for (i in avg.indices) avg[i] += vp[i]
            }
            var norm = 0.0
            for (v in avg) norm += v * v
            if (norm < 1e-6) return null
            val inv = (1.0 / sqrt(norm)).toFloat()
            for (i in avg.indices) avg[i] *= inv
            return avg
        }

        fun cosineSimilarity(a: FloatArray, b: FloatArray): Float {
            if (a.size != b.size) return 0f
            var dot = 0f
            for (i in a.indices) dot += a[i] * b[i]
            return dot
        }

        fun serializeVoiceprint(vp: FloatArray): String = vp.joinToString(",")

        fun parseVoiceprint(raw: String): FloatArray? {
            if (raw.isBlank()) return null
            val parts = raw.split(",").mapNotNull { it.trim().toFloatOrNull() }
            return if (parts.size == VOICEPRINT_BANDS) parts.toFloatArray() else null
        }

        /**
         * Records a 2-second voice enrollment sample on a background thread.
         */
        @SuppressLint("MissingPermission")
        fun recordEnrollmentSample(onResult: (FloatArray?) -> Unit) {
            Thread({
                val totalSamples = SAMPLE_RATE * 2
                val minBuf = AudioRecord.getMinBufferSize(
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT
                ).coerceAtLeast(CHUNK_SAMPLES * 4)
                val recorder = runCatching {
                    AudioRecord(
                        MediaRecorder.AudioSource.VOICE_RECOGNITION,
                        SAMPLE_RATE,
                        AudioFormat.CHANNEL_IN_MONO,
                        AudioFormat.ENCODING_PCM_16BIT,
                        minBuf * 2
                    )
                }.getOrNull()
                if (recorder == null || recorder.state != AudioRecord.STATE_INITIALIZED) {
                    runCatching { recorder?.release() }
                    onResult(null)
                    return@Thread
                }
                val collected = FloatArray(totalSamples)
                val shortBuf = ShortArray(CHUNK_SAMPLES)
                var offset = 0
                try {
                    recorder.startRecording()
                    while (offset < totalSamples) {
                        val toRead = minOf(shortBuf.size, totalSamples - offset)
                        val read = recorder.read(shortBuf, 0, toRead)
                        if (read <= 0) break
                        for (i in 0 until read) {
                            collected[offset + i] = shortBuf[i] / 32768.0f
                        }
                        offset += read
                    }
                } catch (_: Exception) {
                } finally {
                    runCatching { recorder.stop() }
                    runCatching { recorder.release() }
                }
                val vp = if (offset >= SAMPLE_RATE / 2) computeVoiceprint(collected.copyOf(offset)) else null
                onResult(vp)
            }, "BroWakeEnrollThread").start()
        }
    }

    private val appContext = context.applicationContext
    private val running = AtomicBoolean(false)
    private var spotter: KeywordSpotter? = null
    private var stream: OnlineStream? = null
    private var listenThread: Thread? = null

    private fun loadVocab(): Set<String> {
        val set = HashSet<String>(1024)
        appContext.assets.open("kws/tokens.txt").bufferedReader().useLines { lines ->
            for (line in lines) {
                val tok = line.trim().split(" ").firstOrNull()
                if (!tok.isNullOrBlank()) set.add(tok)
            }
        }
        return set
    }

    private fun ensureKwsAsset(assetPath: String): String {
        val outFile = File(appContext.filesDir, assetPath)
        if (!outFile.exists() || outFile.length() == 0L) {
            outFile.parentFile?.mkdirs()
            appContext.assets.open(assetPath).use { input ->
                outFile.outputStream().use { output -> input.copyTo(output) }
            }
        }
        return outFile.absolutePath
    }

    private fun prepareKeywordsFile(phrase: String): String {
        val vocab = loadVocab()
        val primary = encodePhraseToBpeTokens(phrase, vocab)
        val variants = linkedSetOf(primary)
        val upper = phrase.trim().uppercase()
        if (upper.contains("BRO")) {
            variants.add(encodePhraseToBpeTokens("HEY BRO", vocab))
            variants.add(encodePhraseToBpeTokens("HI BRO", vocab))
            variants.add(encodePhraseToBpeTokens("BRO", vocab))
            val spelled = listOf("▁HE", "Y", "▁B", "R", "O")
            if (spelled.all { vocab.contains(it) }) variants.add(spelled.joinToString(" "))
        }
        val outFile = File(appContext.filesDir, "bro_kws_keywords.txt")
        outFile.writeText(variants.joinToString("\n") + "\n", Charsets.UTF_8)
        Log.i(TAG, "Prepared custom wake word '$phrase' (${variants.size} variants) -> '${variants.joinToString(" | ")}'")
        return outFile.absolutePath
    }

    @SuppressLint("MissingPermission")
    fun start(
        phrase: String,
        enrolledVoiceprint: FloatArray?,
        onDetected: (matchedKeyword: String, similarity: Float?) -> Unit,
        onError: (String) -> Unit
    ) {
        stop()
        running.set(true)

        listenThread = Thread({
            var recorder: AudioRecord? = null
            try {
                val kwPath = prepareKeywordsFile(phrase)
                val encPath = ensureKwsAsset("kws/encoder-epoch-12-avg-2-chunk-16-left-64.onnx")
                val decPath = ensureKwsAsset("kws/decoder-epoch-12-avg-2-chunk-16-left-64.onnx")
                val joinPath = ensureKwsAsset("kws/joiner-epoch-12-avg-2-chunk-16-left-64.onnx")
                val tokPath = ensureKwsAsset("kws/tokens.txt")
                val cfg = KeywordSpotterConfig(
                    featConfig = FeatureConfig(sampleRate = SAMPLE_RATE, featureDim = 80),
                    modelConfig = OnlineModelConfig(
                        transducer = OnlineTransducerModelConfig(
                            encoder = encPath,
                            decoder = decPath,
                            joiner = joinPath
                        ),
                        tokens = tokPath,
                        numThreads = 2,
                        provider = "cpu"
                    ),
                    maxActivePaths = 4,
                    keywordsFile = kwPath,
                    keywordsScore = 2.8f,
                    keywordsThreshold = 0.08f,
                    numTrailingBlanks = 1
                )
                // Pass null AssetManager so sherpa-onnx reads all paths (including keywordsFile) from filesDir
                val kws = KeywordSpotter(null, cfg).also { spotter = it }
                val st = kws.createStream("").also { stream = it }

                val minBuf = AudioRecord.getMinBufferSize(
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT
                ).coerceAtLeast(CHUNK_SAMPLES * 4)

                recorder = AudioRecord(
                    MediaRecorder.AudioSource.VOICE_RECOGNITION,
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    minBuf * 2
                )
                if (recorder.state != AudioRecord.STATE_INITIALIZED) {
                    onError("Wake-word AudioRecord failed to initialize")
                    return@Thread
                }

                val shortBuf = ShortArray(CHUNK_SAMPLES)
                val floatBuf = FloatArray(CHUNK_SAMPLES)
                val ring = FloatArray(RING_SAMPLES)
                var ringPos = 0

                recorder.startRecording()
                Log.i(TAG, "Listening for custom wake word: '$phrase' voiceMatch=${enrolledVoiceprint != null}")

                while (running.get()) {
                    val read = recorder?.read(shortBuf, 0, shortBuf.size) ?: -1
                    if (read <= 0) continue
                    for (i in 0 until read) {
                        val f = shortBuf[i] / 32768.0f
                        floatBuf[i] = f
                        ring[ringPos] = f
                        ringPos = (ringPos + 1) % RING_SAMPLES
                    }
                    st.acceptWaveform(if (read == floatBuf.size) floatBuf else floatBuf.copyOf(read), SAMPLE_RATE)
                    while (kws.isReady(st)) {
                        kws.decode(st)
                    }
                    val kw = kws.getResult(st).keyword.trim()
                    if (kw.isNotEmpty()) {
                        var sim: Float? = null
                        var accepted = true
                        if (enrolledVoiceprint != null) {
                            val linear = FloatArray(RING_SAMPLES)
                            val tail = RING_SAMPLES - ringPos
                            System.arraycopy(ring, ringPos, linear, 0, tail)
                            System.arraycopy(ring, 0, linear, tail, ringPos)
                            val candidate = computeVoiceprint(linear)
                            sim = candidate?.let { cosineSimilarity(it, enrolledVoiceprint) } ?: 0f
                            accepted = sim >= VOICEPRINT_MIN_COSINE
                            Log.i(TAG, "Wake candidate '$kw' voiceprint cosine=${"%.2f".format(sim)} accepted=$accepted")
                        }
                        kws.reset(st)
                        if (accepted) {
                            running.set(false)
                            // Release mic BEFORE invoking callback so BroLiveAudioEngine can open VOICE_COMMUNICATION cleanly
                            runCatching { recorder?.stop() }
                            runCatching { recorder?.release() }
                            recorder = null
                            onDetected(kw, sim)
                            break
                        }
                    }
                }
            } catch (e: Exception) {
                if (running.get()) {
                    Log.e(TAG, "Wake-word error: ${e.message}")
                    onError(e.message ?: "Wake-word error")
                }
            } finally {
                running.set(false)
                runCatching { recorder?.stop() }
                runCatching { recorder?.release() }
                runCatching { stream?.release() }
                stream = null
                runCatching { spotter?.release() }
                spotter = null
            }
        }, "BroWakeWordThread").apply { start() }
    }

    fun stop() {
        running.set(false)
        runCatching { listenThread?.join(1500) }
        listenThread = null
    }
}
