package com.beckon.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import android.app.PendingIntent
import android.graphics.BitmapFactory
import com.beckon.app.audio.AudioStreamer
import com.beckon.app.ondevice.OnDeviceSpeechEngine
import com.beckon.app.util.ChimePlayer
import com.beckon.app.util.HapticFeedback
import com.beckon.app.util.PreferencesManager
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class AudioCaptureService : Service() {

    private var mediaProjection: MediaProjection? = null
    private var audioRecord: AudioRecord? = null
    private var streamer: AudioStreamer? = null
    private var onDeviceEngine: OnDeviceSpeechEngine? = null
    private var activeProcessingMode: String = PreferencesManager.MODE_ON_DEVICE
    private val isRecording = AtomicBoolean(false)
    private var recordingThread: Thread? = null
    private lateinit var prefs: PreferencesManager
    private var lastAlertNotifId: Int = 200
    private val httpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(2, TimeUnit.SECONDS)
            .readTimeout(3, TimeUnit.SECONDS)
            .build()
    }

    companion object {
        const val ACTION_START = "ACTION_START"
        const val ACTION_STOP = "ACTION_STOP"
        const val EXTRA_SOURCE_TYPE = "EXTRA_SOURCE_TYPE"
        const val EXTRA_RESULT_DATA = "EXTRA_RESULT_DATA"
        const val EXTRA_SERVER_URL = "EXTRA_SERVER_URL"
        const val EXTRA_NAMES = "EXTRA_NAMES"
        const val EXTRA_PROCESSING_MODE = "EXTRA_PROCESSING_MODE"

        const val SOURCE_MIC = "mic"
        const val SOURCE_INTERNAL = "internal"

        private const val CHANNEL_ID = "beckon_audio_channel"
        private const val NOTIF_ID = 101

        var instance: AudioCaptureService? = null
            private set
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        instance = this
        prefs = PreferencesManager(this)
        ensureNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent == null || intent.action == ACTION_STOP) {
            stopAudioCapture()
            stopSelf()
            return START_NOT_STICKY
        }

        val sourceType = intent.getStringExtra(EXTRA_SOURCE_TYPE) ?: SOURCE_MIC
        val resultData = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(EXTRA_RESULT_DATA, Intent::class.java)
        } else {
            @Suppress("DEPRECATION")
            intent.getParcelableExtra(EXTRA_RESULT_DATA)
        }

        // Strict re-check of RECORD_AUDIO before starting microphone FGS on targetSdk 34
        if (sourceType == SOURCE_MIC && ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            Log.e("AudioCaptureService", "RECORD_AUDIO not granted in onStartCommand — stopping service")
            MainActivity.instance?.runOnUiThread {
                MainActivity.instance?.onServiceError("Microphone permission was not granted.")
            }
            stopSelf()
            return START_NOT_STICKY
        }

        if (sourceType == SOURCE_INTERNAL && resultData == null) {
            Log.e("AudioCaptureService", "MediaProjection result data missing — stopping service")
            MainActivity.instance?.runOnUiThread {
                MainActivity.instance?.onServiceError("Internal audio permission was declined.")
            }
            stopSelf()
            return START_NOT_STICKY
        }

        try {
            val notif = buildNotification()
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val fgsType = if (sourceType == SOURCE_INTERNAL) {
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION
                } else {
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
                }
                startForeground(NOTIF_ID, notif, fgsType)
            } else {
                startForeground(NOTIF_ID, notif)
            }
        } catch (e: Exception) {
            Log.e("AudioCaptureService", "startForeground failed: ${e.message}", e)
            MainActivity.instance?.runOnUiThread {
                MainActivity.instance?.onServiceError("Foreground service failed: ${e.message}")
            }
            stopSelf()
            return START_NOT_STICKY
        }

        val serverUrl = intent.getStringExtra(EXTRA_SERVER_URL) ?: ("ws://" + prefs.serverIp)
        val names = intent.getStringArrayListExtra(EXTRA_NAMES) ?: arrayListOf(prefs.targetNames)
        val mode = intent.getStringExtra(EXTRA_PROCESSING_MODE) ?: prefs.processingMode
        startAudioCapture(sourceType, resultData, serverUrl, names, mode)

        return START_NOT_STICKY
    }

    private fun ensureNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "Beckon Listening Service",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Runs while Beckon is listening for your name"
                setShowBadge(false)
            }
            val manager = getSystemService(NotificationManager::class.java)
            manager?.createNotificationChannel(channel)
        }
    }

    private fun buildNotification(): Notification {
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("Beckon is active")
            .setContentText("Listening for configured identifiers.")
            .setSmallIcon(R.drawable.ic_notification)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setOngoing(true)
            .build()
    }

    private fun postAlertNotification(
        speaker: String,
        sentence: String,
        @Suppress("UNUSED_PARAMETER") score: Double,
        quickReplies: List<String> = emptyList(),
        isUpdate: Boolean = false
    ) {
        val alertChannelId = "beckon_alert_channel"
        val manager = getSystemService(NotificationManager::class.java)

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                alertChannelId,
                "Beckon Name Alerts",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "High priority heads-up alerts when your name is called"
                enableVibration(true)
                vibrationPattern = longArrayOf(0, 150, 100, 150)
                setShowBadge(true)
            }
            manager?.createNotificationChannel(channel)
        }

        val openAppIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
        }
        val pendingIntent = PendingIntent.getActivity(
            this,
            0,
            openAppIntent,
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            } else {
                PendingIntent.FLAG_UPDATE_CURRENT
            }
        )

        val largeIcon = try {
            BitmapFactory.decodeResource(resources, R.drawable.ic_beckon)
        } catch (_: Exception) {
            null
        }

        val notifBuilder = NotificationCompat.Builder(this, alertChannelId)
            .setContentTitle("$speaker called you!")
            .setContentText(sentence)
            .setStyle(NotificationCompat.BigTextStyle().bigText("\"$sentence\""))
            .setSmallIcon(R.drawable.ic_notification)
            .apply {
                if (largeIcon != null) setLargeIcon(largeIcon)
            }
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_ALARM)
            .setAutoCancel(true)
            .setContentIntent(pendingIntent)
            .setOnlyAlertOnce(isUpdate)
            .apply {
                if (!isUpdate) setDefaults(NotificationCompat.DEFAULT_ALL)
            }

        // Attach 1-click Quick-Reply Action Pills directly to notification
        quickReplies.take(3).forEachIndexed { idx, reply ->
            val replyIntent = Intent(this, com.beckon.app.util.QuickReplyReceiver::class.java).apply {
                action = com.beckon.app.util.QuickReplyReceiver.ACTION_COPY_REPLY
                putExtra(com.beckon.app.util.QuickReplyReceiver.EXTRA_REPLY_TEXT, reply)
            }
            val replyPendingIntent = PendingIntent.getBroadcast(
                this,
                (System.currentTimeMillis() % 10000).toInt() + idx * 100,
                replyIntent,
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                } else {
                    PendingIntent.FLAG_UPDATE_CURRENT
                }
            )
            notifBuilder.addAction(0, reply, replyPendingIntent)
        }

        val notif = notifBuilder.build()

        if (!isUpdate) {
            lastAlertNotifId = (System.currentTimeMillis() % 10000).toInt() + 200
        }
        try {
            manager?.notify(lastAlertNotifId, notif)
        } catch (e: Exception) {
            Log.e("AudioCaptureService", "Failed to post alert notification", e)
        }

        if (!isUpdate) {
            ChimePlayer.playChime()
            HapticFeedback.triggerAlertVibration(this)
        }
    }

    @SuppressLint("MissingPermission")
    private fun startAudioCapture(
        sourceType: String,
        resultData: Intent?,
        serverUrl: String,
        names: ArrayList<String>,
        mode: String = PreferencesManager.MODE_ON_DEVICE
    ) {
        if (isRecording.get()) return
        activeProcessingMode = mode

        if (mode == PreferencesManager.MODE_ON_DEVICE) {
            onDeviceEngine = OnDeviceSpeechEngine(
                context = applicationContext,
                onReadyChanged = { ready, status ->
                    MainActivity.instance?.updateOnDeviceStatus(ready, status)
                },
                onAlert = { speaker, sentence, score, quickReplies ->
                    prefs.addAlert(speaker, sentence, score)
                    postAlertNotification(speaker, sentence, score, quickReplies, isUpdate = false)
                    FloatingWidgetService.instance?.showAlert(speaker, sentence, score)
                    MainActivity.instance?.refreshAlerts()
                    maybeEnrichOnDeviceSummary(names.firstOrNull() ?: "User", speaker, sentence, score, quickReplies)
                }
            )
            onDeviceEngine?.start(names, prefs.compiledProfilesJson)
        } else {
            // Stream over WebSocket to paired Beckon PC Daemon
            streamer = AudioStreamer(
                serverUrl = serverUrl,
                onAlertReceived = { speaker, sentence, score, quickReplies ->
                    prefs.addAlert(speaker, sentence, score)
                    postAlertNotification(speaker, sentence, score, quickReplies, isUpdate = false)
                    FloatingWidgetService.instance?.showAlert(speaker, sentence, score)
                    MainActivity.instance?.refreshAlerts()
                },
                onConnectionChanged = { connected ->
                    MainActivity.instance?.updateConnectionStatus(connected)
                },
                onAlertUpdated = { speaker, sentence, score, quickReplies ->
                    postAlertNotification(speaker, sentence, score, quickReplies, isUpdate = true)
                    FloatingWidgetService.instance?.showAlert(speaker, sentence, score)
                },
                onProfilesReceived = { profilesJson ->
                    prefs.compiledProfilesJson = profilesJson
                }
            )
            streamer?.connect()
            if (names.isNotEmpty()) {
                streamer?.updateTargetNames(names[0], names.drop(1), prefs.groqApiKey)
            }
        }

        val sampleRate = 16000
        val channelConfig = AudioFormat.CHANNEL_IN_MONO
        val audioFormat = AudioFormat.ENCODING_PCM_16BIT
        val minBufferSize = AudioRecord.getMinBufferSize(sampleRate, channelConfig, audioFormat)
        if (minBufferSize == AudioRecord.ERROR_BAD_VALUE || minBufferSize == AudioRecord.ERROR) {
            Log.e("AudioCaptureService", "Invalid buffer size, aborting AudioRecord init")
            return
        }
        val bufferSize = minBufferSize.coerceAtLeast(sampleRate * 2)

        try {
            if (sourceType == SOURCE_INTERNAL && resultData != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val projectionManager = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
                mediaProjection = projectionManager.getMediaProjection(android.app.Activity.RESULT_OK, resultData)

                val config = AudioPlaybackCaptureConfiguration.Builder(mediaProjection!!)
                    .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                    .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                    .addMatchingUsage(AudioAttributes.USAGE_GAME)
                    .build()

                audioRecord = AudioRecord.Builder()
                    .setAudioPlaybackCaptureConfig(config)
                    .setAudioFormat(
                        AudioFormat.Builder()
                            .setEncoding(audioFormat)
                            .setSampleRate(sampleRate)
                            .setChannelMask(channelConfig)
                            .build()
                    )
                    .setBufferSizeInBytes(bufferSize)
                    .build()
            } else {
                audioRecord = AudioRecord(
                    MediaRecorder.AudioSource.MIC,
                    sampleRate,
                    channelConfig,
                    audioFormat,
                    bufferSize
                )
            }

            if (audioRecord?.state != AudioRecord.STATE_INITIALIZED) {
                Log.e("AudioCaptureService", "AudioRecord failed to initialize (state=${audioRecord?.state})")
                audioRecord?.release()
                audioRecord = null
                return
            }

            audioRecord?.startRecording()
            isRecording.set(true)

            recordingThread = Thread {
                val buffer = ByteArray(1600 * 2) // 100 ms frames at 16kHz
                while (isRecording.get()) {
                    val read = audioRecord?.read(buffer, 0, buffer.size) ?: -1
                    if (read > 0) {
                        if (activeProcessingMode == PreferencesManager.MODE_ON_DEVICE) {
                            onDeviceEngine?.feedPcm16(buffer, read)
                        } else {
                            streamer?.sendAudioChunk(buffer, 0, read)
                        }
                    }
                }
            }.also { it.start() }

            Log.d("AudioCaptureService", "Audio capture successfully active: source=$sourceType mode=$activeProcessingMode")
        } catch (e: Exception) {
            Log.e("AudioCaptureService", "AudioRecord init exception", e)
            stopAudioCapture()
        }
    }

    private fun maybeEnrichOnDeviceSummary(
        targetName: String,
        speaker: String,
        sentence: String,
        score: Double,
        quickReplies: List<String>
    ) {
        val key = prefs.groqApiKey.trim()
        if (key.isEmpty()) return
        Thread {
            for (model in listOf("qwen/qwen3.8-27b", "llama-3.1-8b-instant")) {
                if (!isRecording.get()) return@Thread
                try {
                    val payload = JSONObject().apply {
                        put("model", model)
                        put("max_tokens", 40)
                        put("temperature", 0.2)
                        put("messages", JSONArray().apply {
                            put(JSONObject().apply {
                                put("role", "system")
                                put(
                                    "content",
                                    "The user '$targetName' was addressed in a meeting. Summarize in ONE concise sentence (max 15 words) what was asked. Output ONLY the sentence."
                                )
                            })
                            put(JSONObject().apply {
                                put("role", "user")
                                put("content", "Spoken context: $sentence")
                            })
                        })
                    }
                    val req = Request.Builder()
                        .url("https://api.groq.com/openai/v1/chat/completions")
                        .addHeader("Authorization", "Bearer $key")
                        .addHeader("Content-Type", "application/json")
                        .post(payload.toString().toRequestBody("application/json".toMediaType()))
                        .build()
                    var done = false
                    httpClient.newCall(req).execute().use { resp ->
                        if (!resp.isSuccessful || !isRecording.get()) return@use
                        val bodyStr = resp.body?.string() ?: return@use
                        val summary = JSONObject(bodyStr)
                            .optJSONArray("choices")
                            ?.optJSONObject(0)
                            ?.optJSONObject("message")
                            ?.optString("content", "")
                            ?.trim()
                            ?.removeSurrounding("\"")
                            ?: ""
                        if (summary.isNotBlank() && summary != sentence) {
                            postAlertNotification(speaker, summary, score, quickReplies, isUpdate = true)
                            FloatingWidgetService.instance?.showAlert(speaker, summary, score)
                        }
                        done = true
                    }
                    if (done) break
                } catch (_: Exception) {}
            }
        }.start()
    }

    fun updateNames(canonicalName: String, aliases: List<String>) {
        prefs.targetNames = if (aliases.isNotEmpty()) "$canonicalName, ${aliases.joinToString(", ")}" else canonicalName
        val allNames = listOf(canonicalName) + aliases
        onDeviceEngine?.updateProfile(allNames, prefs.compiledProfilesJson)
        streamer?.updateTargetNames(canonicalName, aliases, prefs.groqApiKey)
    }

    fun updateGroqApiKey(key: String) {
        prefs.groqApiKey = key
        val names = prefs.targetNames.split(",").map { it.trim() }.filter { it.isNotEmpty() }
        if (names.isNotEmpty()) {
            streamer?.updateTargetNames(names[0], names.drop(1), key)
        }
    }

    private fun stopAudioCapture() {
        isRecording.set(false)
        recordingThread?.interrupt()
        recordingThread = null

        try { audioRecord?.stop() } catch (_: Exception) {}
        try { audioRecord?.release() } catch (_: Exception) {}
        audioRecord = null

        try { mediaProjection?.stop() } catch (_: Exception) {}
        mediaProjection = null

        onDeviceEngine?.shutdown()
        onDeviceEngine = null

        streamer?.disconnect()
        streamer = null

        try {
            stopForeground(STOP_FOREGROUND_REMOVE)
        } catch (_: Exception) {}
    }

    override fun onDestroy() {
        stopAudioCapture()
        instance = null
        super.onDestroy()
    }
}
