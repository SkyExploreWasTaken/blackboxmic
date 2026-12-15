package com.blackboxmic.android

import android.media.MediaPlayer
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.SeekBar
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import com.blackboxmic.android.databinding.ActivityRecordingsBinding
import com.google.android.material.button.MaterialButton
import com.google.android.material.card.MaterialCardView
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.io.File
import java.net.URLEncoder

class RecordingsActivity : AppCompatActivity() {

    private data class CardPlayerViews(
        val playBtn: MaterialButton,
        val playerBar: LinearLayout,
        val seekBar: SeekBar,
        val timeText: TextView,
    )

    private lateinit var binding: ActivityRecordingsBinding
    private val httpClient = OkHttpClient()
    private var mediaPlayer: MediaPlayer? = null
    private var playingPath: String? = null
    private var isUserSeeking = false
    private val cardPlayers = mutableMapOf<String, CardPlayerViews>()
    private val progressHandler = Handler(Looper.getMainLooper())
    private val progressRunnable = object : Runnable {
        override fun run() {
            val mp = mediaPlayer ?: return
            val path = playingPath ?: return
            val views = cardPlayers[path] ?: return
            if (!isUserSeeking) {
                val pos = runCatching { mp.currentPosition }.getOrDefault(0)
                val dur = runCatching { mp.duration }.getOrDefault(0).coerceAtLeast(1)
                views.seekBar.max = dur
                views.seekBar.progress = pos.coerceIn(0, dur)
                views.timeText.text = "${formatMs(pos)} / ${formatMs(dur)}"
            }
            if (runCatching { mp.isPlaying }.getOrDefault(false)) {
                progressHandler.postDelayed(this, 250L)
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityRecordingsBinding.inflate(layoutInflater)
        setContentView(binding.root)

        binding.refreshButton.setOnClickListener { loadRecordings() }
        loadRecordings()
    }

    override fun onDestroy() {
        stopPlayback()
        super.onDestroy()
    }

    private fun toHttpBaseUrl(wsUrl: String): String {
        val trimmed = wsUrl.trim().trimEnd('/')
        return when {
            trimmed.startsWith("wss://") -> "https://" + trimmed.removePrefix("wss://")
            trimmed.startsWith("ws://") -> "http://" + trimmed.removePrefix("ws://")
            else -> trimmed
        }
    }

    private fun loadRecordings() {
        val baseUrl = toHttpBaseUrl(Prefs.getServerUrl(this))
        val deviceId = Prefs.getDeviceId(this)
        val token = Prefs.getToken(this)
        if (baseUrl.isBlank() || deviceId.isBlank() || token.isBlank()) {
            binding.recordingsStatus.text = getString(R.string.msg_missing_token)
            return
        }

        binding.recordingsStatus.text = getString(R.string.msg_loading_recordings)
        CoroutineScope(Dispatchers.IO).launch {
            val result = runCatching {
                val req = Request.Builder()
                    .url("$baseUrl/api/device/recordings")
                    .header("X-Device-Id", deviceId)
                    .header("Authorization", "Bearer $token")
                    .build()
                httpClient.newCall(req).execute().use { resp ->
                    val text = resp.body?.string().orEmpty()
                    if (!resp.isSuccessful) error("HTTP ${resp.code}: $text")
                    val arr = JSONObject(text).getJSONArray("recordings")
                    List(arr.length()) { idx -> arr.getJSONObject(idx) }
                }
            }

            withContext(Dispatchers.Main) {
                result.onSuccess { items ->
                    renderRecordings(baseUrl, deviceId, token, items)
                }.onFailure { err ->
                    binding.recordingsStatus.text = err.message ?: "Error"
                }
            }
        }
    }

    private fun renderRecordings(
        baseUrl: String,
        deviceId: String,
        token: String,
        items: List<JSONObject>
    ) {
        binding.recordingsContainer.removeAllViews()
        cardPlayers.clear()
        if (items.isEmpty()) {
            binding.recordingsStatus.text = getString(R.string.msg_no_recordings)
            return
        }
        binding.recordingsStatus.text = getString(R.string.msg_recordings_count, items.size)

        for (item in items) {
            val relPath = item.getString("rel_path")
            val sizeKb = maxOf(1L, item.optLong("size", 0L) / 1024L)
            val desc = item.optString("description", "")
            val trStatus = item.optString("transcript_status", "")
            val trLang = item.optString("transcript_language", "")
            val trText = item.optString("transcript_text", "")
            val trErr = item.optString("transcript_error", "")

            val card = MaterialCardView(this).apply {
                val lp = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT
                )
                lp.bottomMargin = 24
                layoutParams = lp
                setContentPadding(32, 24, 32, 24)
            }

            val col = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
            }

            col.addView(TextView(this).apply {
                text = relPath
                textSize = 14f
            })
            col.addView(TextView(this).apply {
                text = if (desc.isNotBlank()) "$sizeKb KB — $desc" else "$sizeKb KB"
                setPadding(0, 6, 0, 12)
            })

            val timeText = TextView(this).apply {
                text = "00:00 / 00:00"
                textSize = 12f
                setPadding(16, 0, 0, 0)
            }
            val seekBar = SeekBar(this).apply {
                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                    override fun onProgressChanged(sb: SeekBar?, progress: Int, fromUser: Boolean) {
                        if (fromUser && playingPath == relPath) {
                            val dur = mediaPlayer?.duration ?: sb?.max ?: 0
                            timeText.text = "${formatMs(progress)} / ${formatMs(dur)}"
                        }
                    }

                    override fun onStartTrackingTouch(sb: SeekBar?) {
                        isUserSeeking = true
                    }

                    override fun onStopTrackingTouch(sb: SeekBar?) {
                        isUserSeeking = false
                        if (playingPath == relPath && sb != null) {
                            runCatching { mediaPlayer?.seekTo(sb.progress) }
                        }
                    }
                })
            }
            val playerBar = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, 4, 0, 12)
                visibility = if (playingPath == relPath && mediaPlayer != null) View.VISIBLE else View.GONE
                addView(seekBar)
                addView(timeText)
            }

            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
            }

            val playBtn = makeIconButton(R.drawable.ic_play_arrow, getString(R.string.btn_play)) {
                if (playingPath == relPath && mediaPlayer != null) {
                    togglePlayPause(relPath)
                } else {
                    playRecording(baseUrl, deviceId, token, relPath)
                }
            }
            val transcriptBtn = makeIconButton(R.drawable.ic_description, "Transcription") {
                showTranscriptDialog(relPath, trStatus, trLang, trText, trErr)
            }
            val descBtn = makeIconButton(R.drawable.ic_edit, getString(R.string.btn_describe)) {
                promptDescription(baseUrl, deviceId, token, relPath, desc)
            }
            val delBtn = makeIconButton(R.drawable.ic_delete, getString(R.string.btn_delete)) {
                confirmDelete(baseUrl, deviceId, token, relPath)
            }

            val playerViews = CardPlayerViews(playBtn, playerBar, seekBar, timeText)
            cardPlayers[relPath] = playerViews
            syncPlayerViews(relPath)

            row.addView(playBtn)
            row.addView(transcriptBtn)
            row.addView(descBtn)
            row.addView(delBtn)
            col.addView(playerBar)
            col.addView(row)
            card.addView(col)
            binding.recordingsContainer.addView(card)
        }
    }

    private fun makeIconButton(
        iconRes: Int,
        desc: String,
        onClick: () -> Unit,
    ): MaterialButton {
        return MaterialButton(this, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = ""
            setIconResource(iconRes)
            iconGravity = MaterialButton.ICON_GRAVITY_TEXT_START
            iconPadding = 0
            insetTop = 0
            insetBottom = 0
            minWidth = 0
            minimumWidth = 0
            setPadding(24, 14, 24, 14)
            contentDescription = desc
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply {
                marginEnd = 16
            }
            setOnClickListener { onClick() }
        }
    }

    private fun showTranscriptDialog(
        relPath: String,
        status: String,
        language: String,
        text: String,
        error: String,
    ) {
        val header = buildString {
            append(relPath)
            if (status.isNotBlank()) append("\nStatus: $status")
            if (language.isNotBlank()) append(" [$language]")
        }
        val body = when {
            text.isNotBlank() -> text
            error.isNotBlank() -> "Error: $error"
            status.isNotBlank() -> "Transcription is $status."
            else -> "No transcription available yet."
        }
        val tv = TextView(this).apply {
            this.text = "$header\n\n$body"
            setTextIsSelectable(true)
            setPadding(48, 24, 48, 12)
        }
        AlertDialog.Builder(this)
            .setTitle("Transcription")
            .setView(tv)
            .setPositiveButton(android.R.string.ok, null)
            .show()
    }

    private fun formatMs(ms: Int): String {
        val totalSec = (ms / 1000).coerceAtLeast(0)
        val min = totalSec / 60
        val sec = totalSec % 60
        return "%02d:%02d".format(min, sec)
    }

    private fun syncPlayerViews(relPath: String) {
        val views = cardPlayers[relPath] ?: return
        val isActive = (playingPath == relPath && mediaPlayer != null)
        val isPlaying = isActive && runCatching { mediaPlayer?.isPlaying == true }.getOrDefault(false)
        views.playerBar.visibility = if (isActive) View.VISIBLE else View.GONE
        views.playBtn.setIconResource(if (isPlaying) R.drawable.ic_pause else R.drawable.ic_play_arrow)
        views.playBtn.contentDescription = getString(if (isPlaying) R.string.btn_pause else R.string.btn_play)
        if (isActive) {
            val mp = mediaPlayer!!
            val pos = runCatching { mp.currentPosition }.getOrDefault(0)
            val dur = runCatching { mp.duration }.getOrDefault(0).coerceAtLeast(1)
            views.seekBar.max = dur
            views.seekBar.progress = pos.coerceIn(0, dur)
            views.timeText.text = "${formatMs(pos)} / ${formatMs(dur)}"
        }
    }

    private fun togglePlayPause(relPath: String) {
        val mp = mediaPlayer ?: return
        if (runCatching { mp.isPlaying }.getOrDefault(false)) {
            runCatching { mp.pause() }
            progressHandler.removeCallbacks(progressRunnable)
        } else {
            runCatching { mp.start() }
            progressHandler.removeCallbacks(progressRunnable)
            progressHandler.post(progressRunnable)
        }
        syncPlayerViews(relPath)
    }

    private fun playRecording(baseUrl: String, deviceId: String, token: String, relPath: String) {
        stopPlayback()
        Toast.makeText(this, R.string.msg_loading_audio, Toast.LENGTH_SHORT).show()
        CoroutineScope(Dispatchers.IO).launch {
            val encodedPath = relPath.split("/").joinToString("/") { URLEncoder.encode(it, "UTF-8") }
            val result = runCatching {
                val outFile = File(cacheDir, "preview.opus")
                val req = Request.Builder()
                    .url("$baseUrl/api/device/recordings/$encodedPath")
                    .header("X-Device-Id", deviceId)
                    .header("Authorization", "Bearer $token")
                    .build()
                httpClient.newCall(req).execute().use { resp ->
                    if (!resp.isSuccessful) error("HTTP ${resp.code}")
                    val body = resp.body ?: error("Empty")
                    outFile.outputStream().use { out -> body.byteStream().copyTo(out) }
                }
                outFile
            }
            withContext(Dispatchers.Main) {
                result.onSuccess { file ->
                    playingPath = relPath
                    mediaPlayer = MediaPlayer().apply {
                        setDataSource(file.absolutePath)
                        setOnCompletionListener {
                            progressHandler.removeCallbacks(progressRunnable)
                            runCatching { seekTo(0) }
                            syncPlayerViews(relPath)
                        }
                        prepare()
                        start()
                    }
                    syncPlayerViews(relPath)
                    progressHandler.removeCallbacks(progressRunnable)
                    progressHandler.post(progressRunnable)
                }.onFailure { err ->
                    Toast.makeText(this@RecordingsActivity, err.message ?: "Play failed", Toast.LENGTH_SHORT).show()
                }
            }
        }
    }

    private fun stopPlayback() {
        val prevPath = playingPath
        playingPath = null
        progressHandler.removeCallbacks(progressRunnable)
        mediaPlayer?.let { mp ->
            runCatching { mp.stop() }
            runCatching { mp.release() }
        }
        mediaPlayer = null
        if (prevPath != null) {
            syncPlayerViews(prevPath)
        }
    }

    private fun promptDescription(
        baseUrl: String,
        deviceId: String,
        token: String,
        relPath: String,
        currentDesc: String
    ) {
        val input = EditText(this).apply {
            setText(currentDesc)
            setSelection(text.length)
        }
        AlertDialog.Builder(this)
            .setTitle(R.string.btn_describe)
            .setView(input)
            .setPositiveButton(R.string.btn_save) { _, _ ->
                val newDesc = input.text?.toString().orEmpty()
                CoroutineScope(Dispatchers.IO).launch {
                    val body = JSONObject()
                        .put("device_id", deviceId)
                        .put("api_key", token)
                        .put("rel_path", relPath)
                        .put("description", newDesc)
                    val req = Request.Builder()
                        .url("$baseUrl/api/device/recordings/describe")
                        .post(body.toString().toRequestBody("application/json".toMediaType()))
                        .build()
                    runCatching { httpClient.newCall(req).execute().close() }
                    withContext(Dispatchers.Main) { loadRecordings() }
                }
            }
            .setNegativeButton(android.R.string.cancel, null)
            .show()
    }

    private fun confirmDelete(baseUrl: String, deviceId: String, token: String, relPath: String) {
        AlertDialog.Builder(this)
            .setTitle(R.string.btn_delete)
            .setMessage(relPath)
            .setPositiveButton(R.string.btn_delete) { _, _ ->
                CoroutineScope(Dispatchers.IO).launch {
                    val body = JSONObject()
                        .put("device_id", deviceId)
                        .put("api_key", token)
                        .put("rel_path", relPath)
                    val req = Request.Builder()
                        .url("$baseUrl/api/device/recordings/delete")
                        .post(body.toString().toRequestBody("application/json".toMediaType()))
                        .build()
                    runCatching { httpClient.newCall(req).execute().close() }
                    withContext(Dispatchers.Main) { loadRecordings() }
                }
            }
            .setNegativeButton(android.R.string.cancel, null)
            .show()
    }
}
