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
    private const val GITHUB_LATEST_RELEASE_URL =
        "https://api.github.com/repos/SkyExploreWasTaken/blackboxmic/releases/latest"
    private val httpClient = OkHttpClient()

    private fun parseVersionTuple(raw: String): List<Int> {
        val clean = raw.trim().removePrefix("v").substringBefore('-')
        return clean.split('.').map { it.toIntOrNull() ?: 0 }
    }

    private fun isNewerVersion(remote: String, current: String): Boolean {
        val r = parseVersionTuple(remote)
        val c = parseVersionTuple(current)
        val n = maxOf(r.size, c.size)
        for (i in 0 until n) {
            val rv = r.getOrElse(i) { 0 }
            val cv = c.getOrElse(i) { 0 }
            if (rv != cv) return rv > cv
        }
        return false
    }

    fun checkForUpdate(activity: AppCompatActivity, manual: Boolean) {
        CoroutineScope(Dispatchers.IO).launch {
            val release = runCatching {
                val req = Request.Builder()
                    .url(GITHUB_LATEST_RELEASE_URL)
                    .header("Accept", "application/vnd.github+json")
                    .build()
                httpClient.newCall(req).execute().use { resp ->
                    if (!resp.isSuccessful) return@use null
                    val body = resp.body?.string().orEmpty()
                    JSONObject(body)
                }
            }.getOrNull()

            withContext(Dispatchers.Main) {
                if (activity.isFinishing || activity.isDestroyed) return@withContext
                if (release == null) {
                    if (manual) {
                        Toast.makeText(activity, R.string.msg_update_check_failed, Toast.LENGTH_SHORT).show()
                    }
                    return@withContext
                }
                val tagName = release.optString("tag_name", "")
                val remoteName = tagName.removePrefix("v").ifBlank { "unknown" }
                val assets = release.optJSONArray("assets")
                var apkUrl = ""
                var expectedSha = ""
                if (assets != null) {
                    for (i in 0 until assets.length()) {
                        val asset = assets.optJSONObject(i) ?: continue
                        val name = asset.optString("name", "")
                        if (name.endsWith(".apk", ignoreCase = true)) {
                            apkUrl = asset.optString("browser_download_url", "")
                            val digest = asset.optString("digest", "")
                            if (digest.startsWith("sha256:", ignoreCase = true)) {
                                expectedSha = digest.substringAfter(':').trim()
                            }
                            break
                        }
                    }
                }

                if (apkUrl.isNotBlank() && isNewerVersion(remoteName, BuildConfig.VERSION_NAME)) {
                    AlertDialog.Builder(activity)
                        .setTitle(R.string.dialog_update_title)
                        .setMessage(activity.getString(R.string.dialog_update_msg, remoteName, BuildConfig.VERSION_NAME))
                        .setPositiveButton(R.string.btn_install_update) { _, _ ->
                            downloadAndInstall(activity, apkUrl, expectedSha)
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
