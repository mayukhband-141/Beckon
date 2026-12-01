package com.beckon.app.ondevice

import android.content.Context
import android.util.Log
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.OfflineModelConfig
import com.k2fsa.sherpa.onnx.OfflineMoonshineModelConfig
import com.k2fsa.sherpa.onnx.OfflineRecognizer
import com.k2fsa.sherpa.onnx.OfflineRecognizerConfig
import com.k2fsa.sherpa.onnx.SileroVadModelConfig
import com.k2fsa.sherpa.onnx.Vad
import com.k2fsa.sherpa.onnx.VadModelConfig
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 100% offline standalone speech detection engine running inside Android:
 * Raw 16kHz PCM16 -> Silero VAD v5 -> Moonshine v2 Quantized ONNX -> OnDeviceNameMatcher.
 * Zero audio or speech data ever leaves the phone.
 */
class OnDeviceSpeechEngine(
    private val context: Context,
    private val onReadyChanged: (ready: Boolean, status: String) -> Unit,
    private val onAlert: (speaker: String, sentence: String, score: Double, quickReplies: List<String>) -> Unit,
    private val onTranscript: ((text: String) -> Unit)? = null
) {
    private val worker = Executors.newSingleThreadExecutor()
    private val isActive = AtomicBoolean(false)
    private val isInitialized = AtomicBoolean(false)

    private var vad: Vad? = null
    private var recognizer: OfflineRecognizer? = null

    @Volatile
    private var matcher: OnDeviceNameMatcher = OnDeviceNameMatcher(emptyList())

    // Fixed 512-sample chunking required by Silero VAD v5 at 16 kHz (32 ms per window)
    private val vadWindow = FloatArray(512)
    private var vadOffset = 0

    // Alert deduplication cooldown
    private var lastAlertTimeMs: Long = 0L
    private var lastAlertSentence: String = ""

    fun updateProfile(names: List<String>, compiledProfilesJson: String = "") {
        matcher = OnDeviceNameMatcher(
            names = names,
            threshold = 0.72,
            compiledProfilesJson = compiledProfilesJson
        )
    }

    fun start(names: List<String>, compiledProfilesJson: String = "") {
        updateProfile(names, compiledProfilesJson)
        if (isActive.getAndSet(true)) return

        worker.execute {
            try {
                if (!isInitialized.get()) {
                    onReadyChanged(false, "Loading offline Silero VAD & Moonshine ASR...")
                    val assets = context.assets

                    val vadConfig = VadModelConfig(
                        sileroVadModelConfig = SileroVadModelConfig(
                            model = "models/silero_vad_v5.onnx",
                            threshold = 0.45f,
                            minSilenceDuration = 0.28f,
                            minSpeechDuration = 0.20f,
                            windowSize = 512,
                            maxSpeechDuration = 5.0f
                        ),
                        sampleRate = 16000,
                        numThreads = 1,
                        provider = "cpu",
                        debug = false
                    )
                    vad = Vad(assetManager = assets, config = vadConfig)

                    val asrConfig = OfflineRecognizerConfig(
                        featConfig = FeatureConfig(sampleRate = 16000, featureDim = 80, dither = 0.0f),
                        modelConfig = OfflineModelConfig(
                            moonshine = OfflineMoonshineModelConfig(
                                encoder = "models/moonshine/encoder_model.ort",
                                mergedDecoder = "models/moonshine/decoder_model_merged.ort"
                            ),
                            tokens = "models/moonshine/tokens.txt",
                            numThreads = 2,
                            provider = "cpu",
                            debug = false
                        )
                    )
                    recognizer = OfflineRecognizer(assetManager = assets, config = asrConfig)
                    isInitialized.set(true)
                    Log.i(TAG, "Offline Silero VAD v5 + Moonshine v2 initialized cleanly.")
                } else {
                    vad?.reset()
                }
                vadOffset = 0
                onReadyChanged(true, "ON-DEVICE READY")
            } catch (e: Exception) {
                Log.e(TAG, "Failed to init offline speech engine: ${e.message}", e)
                isActive.set(false)
                onReadyChanged(false, "Offline model error: ${e.message}")
            }
        }
    }

    fun feedPcm16(pcmBytes: ByteArray, lengthBytes: Int) {
        if (!isActive.get() || !isInitialized.get() || lengthBytes < 2) return
        val copy = pcmBytes.copyOf(lengthBytes)
        worker.execute {
            if (!isActive.get()) return@execute
            processPcmFrame(copy)
        }
    }

    private fun processPcmFrame(pcmBytes: ByteArray) {
        val localVad = vad ?: return
        val localAsr = recognizer ?: return
        val sampleCount = pcmBytes.size / 2

        var idx = 0
        while (idx < sampleCount) {
            val lo = pcmBytes[idx * 2].toInt() and 0xFF
            val hi = pcmBytes[idx * 2 + 1].toInt()
            val s16 = (hi shl 8) or lo
            vadWindow[vadOffset++] = s16 / 32768.0f
            idx++

            if (vadOffset == vadWindow.size) {
                localVad.acceptWaveform(vadWindow)
                vadOffset = 0

                while (!localVad.empty()) {
                    val segment = localVad.front()
                    localVad.pop()
                    val samples = segment.samples
                    if (samples.size < 3200) continue  // ignore <200ms transient clicks

                    val stream = localAsr.createStream()
                    try {
                        stream.acceptWaveform(samples, 16000)
                        localAsr.decode(stream)
                        val text = localAsr.getResult(stream).text.trim()
                        if (text.isNotEmpty()) {
                            Log.d(TAG, "[On-Device Heard]: \"$text\"")
                            onTranscript?.invoke(text)
                            evaluateTranscript(text)
                        }
                    } finally {
                        stream.release()
                    }
                }
            }
        }
    }

    private fun evaluateTranscript(text: String) {
        val hit = matcher.evaluateText(text) ?: return
        val now = System.currentTimeMillis()
        val sameSentence = hit.sentence.equals(lastAlertSentence, ignoreCase = true)
        if (sameSentence && (now - lastAlertTimeMs) < 6000L) return
        if ((now - lastAlertTimeMs) < 2500L) return

        lastAlertTimeMs = now
        lastAlertSentence = hit.sentence
        Log.i(TAG, "[On-Device MATCH] target=${hit.targetName} score=${hit.score} phrase='${hit.detectedPhrase}'")
        onAlert("Speaker", hit.sentence, hit.score, hit.quickReplies)
    }

    fun stop() {
        isActive.set(false)
        worker.execute {
            try { vad?.flush() } catch (_: Exception) {}
            try { vad?.release() } catch (_: Exception) {}
            vad = null
            try { recognizer?.release() } catch (_: Exception) {}
            recognizer = null
            isInitialized.set(false)
            vadOffset = 0
        }
    }

    fun shutdown() {
        stop()
        worker.shutdown()
    }

    companion object {
        private const val TAG = "BeckonOnDeviceASR"
    }
}
