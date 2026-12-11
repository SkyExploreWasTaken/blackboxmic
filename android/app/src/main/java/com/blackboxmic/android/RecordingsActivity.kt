package com.blackboxmic.android

import android.media.MediaPlayer
import android.os.Bundle
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import com.blackboxmic.android.databinding.ActivityRecordingsBinding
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

    private lateinit var binding: ActivityRecordingsBinding
    private val httpClient = OkHttpClient()
    private var mediaPlayer: MediaPlayer? = null
    private var playingPath: String? = null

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
        if (items.isEmpty()) {
            binding.recordingsStatus.text = getString(R.string.msg_no_recordings)
            return
        }
        binding.recordingsStatus.text = getString(R.string.msg_recordings_count, items.size)

        for (item in items) {
            val relPath = item.getString("rel_path")
            val sizeKb = maxOf(1L, item.optLong("size", 0L) / 1024L)
            val desc = item.optString("description", "")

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

            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
            }

            val playBtn = Button(this).apply {
                text = if (playingPath == relPath) getString(R.string.btn_stop) else getString(R.string.btn_play)
                setOnClickListener {
                    if (playingPath == relPath) {
                        stopPlayback()
                        loadRecordings()
                    } else {
                        playRecording(baseUrl, deviceId, token, relPath)
                    }
                }
            }
            val descBtn = Button(this).apply {
                text = getString(R.string.btn_describe)
                setOnClickListener {
                    promptDescription(baseUrl, deviceId, token, relPath, desc)
                }
            }
            val delBtn = Button(this).apply {
                text = getString(R.string.btn_delete)
                setOnClickListener {
                    confirmDelete(baseUrl, deviceId, token, relPath)
                }
            }

            row.addView(playBtn)
            row.addView(descBtn)
            row.addView(delBtn)
            col.addView(row)
            card.addView(col)
            binding.recordingsContainer.addView(card)
        }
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
                            stopPlayback()
                            loadRecordings()
                        }
                        prepare()
                        start()
                    }
                    loadRecordings()
                }.onFailure { err ->
                    Toast.makeText(this@RecordingsActivity, err.message ?: "Play failed", Toast.LENGTH_SHORT).show()
                }
            }
        }
    }

    private fun stopPlayback() {
        playingPath = null
        mediaPlayer?.let { mp ->
            runCatching { mp.stop() }
            runCatching { mp.release() }
        }
        mediaPlayer = null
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
