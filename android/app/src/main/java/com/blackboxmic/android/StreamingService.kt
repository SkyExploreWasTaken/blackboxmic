package com.blackboxmic.android

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaCodec
import android.media.MediaFormat
import android.media.MediaRecorder
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.io.File
import java.time.OffsetDateTime
import java.util.concurrent.LinkedBlockingDeque
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

class StreamingService : Service() {

    companion object {
        const val ACTION_START = "com.blackboxmic.android.START"
        const val ACTION_STOP = "com.blackboxmic.android.STOP"
        const val ACTION_STATUS = "com.blackboxmic.android.STATUS"
        const val EXTRA_STATUS_TEXT = "status_text"
        const val EXTRA_IS_RUNNING = "is_running"

        private const val TAG = "BlackboxMicService"
        private const val CHANNEL_ID = "blackboxmic_stream"
        private const val NOTIFICATION_ID = 1001
        private const val SAMPLE_RATE = 48000
        private const val CHANNELS = 1
        private const val FRAME_SAMPLES = 960 // 20 ms at 48 kHz
        private const val INITIAL_BITRATE = 24000
        private const val MAX_BUFFERED_FRAMES = 1500 // ~30 s ring buffer
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val running = AtomicBoolean(false)
    private val paused = AtomicBoolean(false)
    private val wsConnected = AtomicBoolean(false)
    private val activeWs = AtomicReference<WebSocket?>(null)
    private val packetQueue = LinkedBlockingDeque<ByteArray>(MAX_BUFFERED_FRAMES)
    private val lastPingSentMs = AtomicLong(0L)

    private lateinit var offlineBuffer: OfflineBuffer
    private var wakeLock: PowerManager.WakeLock? = null
    private var captureJob: Job? = null
    private var senderJob: Job? = null
    private var codecRef: MediaCodec? = null

    private val httpClient = OkHttpClient.Builder()
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        offlineBuffer = OfflineBuffer(
            File(filesDir, "offline_queue"),
            { Prefs.getOfflineLimitBytes(this) }
        )
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                Prefs.setWasStreaming(this, false)
                stopStreaming()
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_START, null -> {
                if (!hasMicPermission()) {
                    broadcastStatus("Missing RECORD_AUDIO permission", false)
                    stopSelf()
                    return START_NOT_STICKY
                }
                if (running.compareAndSet(false, true)) {
                    Prefs.setWasStreaming(this, true)
                    BlackboxApplication.setServiceActive(this, true)
                    startForegroundCompat()
                    acquireWakeLock()
                    startCaptureAndStreaming()
                }
                return START_STICKY
            }
            else -> return START_STICKY
        }
    }

    override fun onDestroy() {
        stopStreaming()
        BlackboxApplication.setServiceActive(this, false)
        scope.cancel()
        super.onDestroy()
    }

    private fun hasMicPermission(): Boolean =
        ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED

    private fun startForegroundCompat() {
        val mgr = getSystemService(NotificationManager::class.java)
        if (mgr.getNotificationChannel(CHANNEL_ID) == null) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "BlackboxMic Audio Stream",
                NotificationManager.IMPORTANCE_LOW
            )
            mgr.createNotificationChannel(channel)
        }
        val notification = buildNotification("Streaming active")
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun buildNotification(text: String): Notification {
        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE
        )
        val stopIntent = PendingIntent.getService(
            this,
            1,
            Intent(this, StreamingService::class.java).apply { action = ACTION_STOP },
            PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("BlackboxMic")
            .setContentText(text)
            .setSmallIcon(R.drawable.ic_mic)
            .setOngoing(true)
            .setContentIntent(openIntent)
            .addAction(0, "Stop", stopIntent)
            .build()
    }

    private fun updateNotification(text: String) {
        val mgr = getSystemService(NotificationManager::class.java)
        mgr.notify(NOTIFICATION_ID, buildNotification(text))
        broadcastStatus(text, running.get())
    }

    private fun broadcastStatus(text: String, isRunning: Boolean) {
        sendBroadcast(
            Intent(ACTION_STATUS).apply {
                setPackage(packageName)
                putExtra(EXTRA_STATUS_TEXT, text)
                putExtra(EXTRA_IS_RUNNING, isRunning)
            }
        )
    }

    private fun acquireWakeLock() {
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "BlackboxMic::StreamLock").apply {
            acquire()
        }
    }

    private fun startCaptureAndStreaming() {
        captureJob = scope.launch { runAudioCaptureLoop() }
        senderJob = scope.launch { runWebSocketLoop() }
    }

    private fun runAudioCaptureLoop() {
        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        )
        val pcmFrameBytes = FRAME_SAMPLES * CHANNELS * 2
        val recordBufSize = maxOf(minBuf, pcmFrameBytes * 4)

        val audioRecord = try {
            AudioRecord(
                MediaRecorder.AudioSource.MIC,
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                recordBufSize
            )
        } catch (se: SecurityException) {
            Log.e(TAG, "AudioRecord permission denied", se)
            updateNotification("Microphone permission denied")
            return
        }

        val format = MediaFormat.createAudioFormat(
            MediaFormat.MIMETYPE_AUDIO_OPUS,
            SAMPLE_RATE,
            CHANNELS
        ).apply {
            setInteger(MediaFormat.KEY_BIT_RATE, INITIAL_BITRATE)
            setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, pcmFrameBytes * 2)
        }

        val codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_OPUS)
        codecRef = codec
        codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        codec.start()
        audioRecord.startRecording()

        val pcmBuf = ByteArray(pcmFrameBytes)
        val bufferInfo = MediaCodec.BufferInfo()
        var ptsUs = 0L

        try {
            while (running.get() && scope.isActive) {
                val read = audioRecord.read(pcmBuf, 0, pcmBuf.size, AudioRecord.READ_BLOCKING)
                if (read > 0 && !paused.get()) {
                    val inIdx = codec.dequeueInputBuffer(10_000)
                    if (inIdx >= 0) {
                        val inBuf = codec.getInputBuffer(inIdx)
                        inBuf?.clear()
                        inBuf?.put(pcmBuf, 0, read)
                        codec.queueInputBuffer(inIdx, 0, read, ptsUs, 0)
                        ptsUs += (read / 2L) * 1_000_000L / SAMPLE_RATE
                    }
                }

                var outIdx = codec.dequeueOutputBuffer(bufferInfo, 0)
                while (outIdx >= 0) {
                    val isConfig = (bufferInfo.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0
                    val outBuf = codec.getOutputBuffer(outIdx)
                    if (!isConfig && outBuf != null && bufferInfo.size > 0) {
                        val opusPacket = ByteArray(bufferInfo.size)
                        outBuf.position(bufferInfo.offset)
                        outBuf.get(opusPacket)
                        if (!wsConnected.get() || !packetQueue.offer(opusPacket)) {
                            offlineBuffer.enqueue(opusPacket)
                        }
                    }
                    codec.releaseOutputBuffer(outIdx, false)
                    outIdx = codec.dequeueOutputBuffer(bufferInfo, 0)
                }
            }
        } catch (t: Throwable) {
            Log.e(TAG, "Audio capture error", t)
        } finally {
            runCatching { audioRecord.stop() }
            runCatching { audioRecord.release() }
            runCatching { codec.stop() }
            runCatching { codec.release() }
            codecRef = null
        }
    }

    private suspend fun runWebSocketLoop() {
        var backoffMs = 1000L
        while (running.get() && scope.isActive) {
            val url = Prefs.getServerUrl(this)
            val deviceId = Prefs.getDeviceId(this)
            val token = Prefs.getToken(this)

            updateNotification("Connecting to $url...")
            val sessionClosed = AtomicBoolean(false)

            val request = Request.Builder().url(url).build()
            val listener = object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    val startMsg = JSONObject()
                        .put("type", "start")
                        .put("device_id", deviceId)
                        .put("token", token)
                        .put("compat_key", ProtocolCompat.COMPAT_KEY)
                        .put("client_version", BuildConfig.VERSION_NAME)
                        .put("language", Prefs.getLanguage(this@StreamingService))
                        .put("channels", CHANNELS)
                        .put("sample_rate", SAMPLE_RATE)
                        .put("started_at", OffsetDateTime.now().toString())
                    webSocket.send(startMsg.toString())
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    runCatching {
                        val json = JSONObject(text)
                        when (json.optString("type")) {
                            "challenge" -> {
                                val nonce = json.optString("nonce", "")
                                if (nonce.isNotEmpty()) {
                                    val signature = HardwareKeyManager.signChallenge(nonce)
                                    val resp = JSONObject()
                                        .put("type", "challenge_response")
                                        .put("signature", signature)
                                    webSocket.send(resp.toString())
                                }
                            }
                            "error" -> {
                                val msg = json.optString("message", "Server rejected connection")
                                updateNotification(msg)
                                Prefs.setWasStreaming(this@StreamingService, false)
                                stopStreaming()
                                stopSelf()
                            }
                            "started" -> {
                                val serverCompat = json.optString("compat_key", "")
                                if (serverCompat != ProtocolCompat.COMPAT_KEY) {
                                    val serverVer = json.optString("server_version", "unknown")
                                    updateNotification(
                                        "Version mismatch: app=${BuildConfig.VERSION_NAME} (${ProtocolCompat.COMPAT_KEY}), server=$serverVer ($serverCompat)"
                                    )
                                    Prefs.setWasStreaming(this@StreamingService, false)
                                    stopStreaming()
                                    stopSelf()
                                    return
                                }
                                wsConnected.set(true)
                                backoffMs = 1000L
                                updateNotification("Streaming -> ${json.optString("path")}")
                            }
                            "pong" -> {
                                val sentAt = lastPingSentMs.getAndSet(0L)
                                if (sentAt > 0L) {
                                    val rttMs = System.currentTimeMillis() - sentAt
                                    val qualityMsg = JSONObject()
                                        .put("type", "quality")
                                        .put("rtt_ms", rttMs)
                                        .put("dropped_frames", offlineBuffer.evictedSegments)
                                    webSocket.send(qualityMsg.toString())
                                }
                            }
                            "bitrate_hint" -> {
                                val bps = json.optInt("bitrate_bps", 0)
                                if (bps > 0) applyBitrateHint(bps)
                            }
                            "control" -> {
                                when (json.optString("action")) {
                                    "pause" -> {
                                        paused.set(true)
                                        updateNotification("Paused by server")
                                    }
                                    "resume" -> {
                                        paused.set(false)
                                        updateNotification("Streaming resumed")
                                    }
                                    "force_stop" -> {
                                        Prefs.setWasStreaming(this@StreamingService, false)
                                        stopStreaming()
                                        stopSelf()
                                    }
                                }
                            }
                        }
                    }
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    wsConnected.set(false)
                    sessionClosed.set(true)
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    Log.w(TAG, "WebSocket failure: ${t.message}")
                    wsConnected.set(false)
                    sessionClosed.set(true)
                }
            }

            val ws = httpClient.newWebSocket(request, listener)
            activeWs.set(ws)

            var lastQualityProbeAt = 0L
            while (running.get() && !sessionClosed.get()) {
                if (wsConnected.get()) {
                    val now = System.currentTimeMillis()
                    if (now - lastQualityProbeAt >= 5000L && lastPingSentMs.get() == 0L) {
                        lastQualityProbeAt = now
                        lastPingSentMs.set(now)
                        ws.send(JSONObject().put("type", "ping").toString())
                    }

                    val offlineSeg = offlineBuffer.peekOldestSegment()
                    if (offlineSeg != null) {
                        val (segFile, segPackets) = offlineSeg
                        var sentAll = true
                        for (pkt in segPackets) {
                            if (!wsConnected.get() || !ws.send(pkt.toByteString())) {
                                sentAll = false
                                break
                            }
                        }
                        if (sentAll) {
                            offlineBuffer.deleteSegment(segFile)
                        }
                    } else {
                        val pkt = packetQueue.poll(50, TimeUnit.MILLISECONDS)
                        if (pkt != null && !ws.send(pkt.toByteString())) {
                            offlineBuffer.enqueue(pkt)
                        }
                    }
                } else {
                    delay(100)
                }
            }

            wsConnected.set(false)
            activeWs.set(null)
            runCatching { ws.close(1000, "reconnecting") }

            if (running.get()) {
                updateNotification("Reconnecting in ${backoffMs / 1000}s...")
                delay(backoffMs)
                backoffMs = minOf(backoffMs * 2, 15_000L)
            }
        }
    }

    private fun applyBitrateHint(bps: Int) {
        val codec = codecRef ?: return
        runCatching {
            val params = Bundle().apply {
                putInt(MediaCodec.PARAMETER_KEY_VIDEO_BITRATE, bps)
            }
            codec.setParameters(params)
        }
    }

    private fun stopStreaming() {
        if (!running.getAndSet(false)) return
        wsConnected.set(false)
        activeWs.getAndSet(null)?.let { ws ->
            runCatching { ws.send(JSONObject().put("type", "stop").toString()) }
            runCatching { ws.close(1000, "stopped") }
        }
        captureJob?.cancel()
        senderJob?.cancel()
        if (::offlineBuffer.isInitialized) {
            offlineBuffer.close()
        }
        wakeLock?.let {
            if (it.isHeld) runCatching { it.release() }
        }
        wakeLock = null
        broadcastStatus("Stopped", false)
    }
}
