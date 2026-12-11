package com.blackboxmic.android

import android.content.Intent
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.FileProvider
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest

object UpdateChecker {
    private val httpClient = OkHttpClient()

    private fun toHttpBaseUrl(wsUrl: String): String {
        val trimmed = wsUrl.trim().trimEnd('/')
        return when {
            trimmed.startsWith("wss://") -> "https://" + trimmed.removePrefix("wss://")
            trimmed.startsWith("ws://") -> "http://" + trimmed.removePrefix("ws://")
            else -> trimmed
        }
    }

    fun checkForUpdate(activity: AppCompatActivity, manual: Boolean) {
        val wsUrl = Prefs.getServerUrl(activity)
        if (wsUrl.isBlank()) return
        val baseHttp = toHttpBaseUrl(wsUrl)

        CoroutineScope(Dispatchers.IO).launch {
            val info = runCatching {
                val req = Request.Builder().url("$baseHttp/api/update/latest").build()
                httpClient.newCall(req).execute().use { resp ->
                    if (!resp.isSuccessful) return@use null
                    val body = resp.body?.string().orEmpty()
                    JSONObject(body)
                }
            }.getOrNull()

            withContext(Dispatchers.Main) {
                if (activity.isFinishing || activity.isDestroyed) return@withContext
                if (info == null) {
                    if (manual) {
                        Toast.makeText(activity, R.string.msg_update_check_failed, Toast.LENGTH_SHORT).show()
                    }
                    return@withContext
                }
                val remoteCode = info.optInt("version_code", 0)
                val remoteName = info.optString("version_name", "unknown")
                val apkPath = info.optString("apk_url", "/api/update/apk")
                val expectedSha = info.optString("sha256", "")

                if (remoteCode > BuildConfig.VERSION_CODE) {
                    val fullApkUrl = if (apkPath.startsWith("http")) apkPath else "$baseHttp$apkPath"
                    AlertDialog.Builder(activity)
                        .setTitle(R.string.dialog_update_title)
                        .setMessage(activity.getString(R.string.dialog_update_msg, remoteName, BuildConfig.VERSION_NAME))
                        .setPositiveButton(R.string.btn_install_update) { _, _ ->
                            downloadAndInstall(activity, fullApkUrl, expectedSha)
                        }
                        .setNegativeButton(android.R.string.cancel, null)
                        .show()
                } else if (manual) {
                    Toast.makeText(
                        activity,
                        activity.getString(R.string.msg_up_to_date, BuildConfig.VERSION_NAME),
                        Toast.LENGTH_SHORT
                    ).show()
                }
            }
        }
    }

    private fun downloadAndInstall(
        activity: AppCompatActivity,
        apkUrl: String,
        expectedSha256: String
    ) {
        Toast.makeText(activity, R.string.msg_downloading_update, Toast.LENGTH_SHORT).show()
        CoroutineScope(Dispatchers.IO).launch {
            val result = runCatching {
                val dir = File(activity.cacheDir, "updates").apply { mkdirs() }
                val apkFile = File(dir, "blackboxmic.apk")
                val req = Request.Builder().url(apkUrl).build()
                httpClient.newCall(req).execute().use { resp ->
                    if (!resp.isSuccessful) error("HTTP ${resp.code}")
                    val body = resp.body ?: error("Empty body")
                    apkFile.outputStream().use { out -> body.byteStream().copyTo(out) }
                }
                if (expectedSha256.isNotBlank()) {
                    val digest = MessageDigest.getInstance("SHA-256")
                    apkFile.inputStream().use { inp ->
                        val buf = ByteArray(8192)
                        while (true) {
                            val n = inp.read(buf)
                            if (n <= 0) break
                            digest.update(buf, 0, n)
                        }
                    }
                    val actual = digest.digest().joinToString("") { "%02x".format(it) }
                    if (!actual.equals(expectedSha256, ignoreCase = true)) {
                        apkFile.delete()
                        error("SHA-256 mismatch")
                    }
                }
                apkFile
            }

            withContext(Dispatchers.Main) {
                if (activity.isFinishing || activity.isDestroyed) return@withContext
                result.onSuccess { apkFile ->
                    val uri = FileProvider.getUriForFile(
                        activity,
                        "${activity.packageName}.fileprovider",
                        apkFile
                    )
                    val intent = Intent(Intent.ACTION_VIEW).apply {
                        setDataAndType(uri, "application/vnd.android.package-archive")
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    }
                    activity.startActivity(intent)
                }.onFailure { err ->
                    Toast.makeText(
                        activity,
                        activity.getString(R.string.msg_update_failed, err.message ?: "error"),
                        Toast.LENGTH_LONG
                    ).show()
                }
            }
        }
    }
}
