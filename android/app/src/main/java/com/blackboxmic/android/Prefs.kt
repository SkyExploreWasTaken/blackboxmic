package com.blackboxmic.android

import android.content.Context
import android.content.SharedPreferences
import android.os.Build
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

object Prefs {
    private const val FILE = "blackboxmic_prefs"
    private const val SECRET_FILE = "blackboxmic_secrets"
    private const val KEY_URL = "server_url"
    private const val KEY_DEVICE_ID = "device_id"
    private const val KEY_TOKEN = "token"
    private const val KEY_WAS_STREAMING = "was_streaming"
    private const val KEY_OFFLINE_LIMIT_MB = "offline_limit_mb"
    private const val KEY_HIDE_MIC_ICON = "hide_mic_icon"
    private const val KEY_LANGUAGE = "recording_language"
    private const val KEY_HARDENING_MODE = "hardening_mode"

    const val OFFLINE_LIMIT_INFINITE = -1

    private fun prefs(context: Context): SharedPreferences =
        context.getSharedPreferences(FILE, Context.MODE_PRIVATE)

    private fun secretPrefs(context: Context): SharedPreferences {
        return runCatching {
            val masterKey = MasterKey.Builder(context)
                .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
                .build()
            EncryptedSharedPreferences.create(
                context,
                SECRET_FILE,
                masterKey,
                EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
            )
        }.getOrElse {
            prefs(context)
        }
    }

    fun getServerUrl(context: Context): String =
        prefs(context).getString(KEY_URL, "wss://bbm.skyexplorewt.net") ?: "wss://bbm.skyexplorewt.net"

    fun getDeviceId(context: Context): String =
        prefs(context).getString(
            KEY_DEVICE_ID,
            Build.MODEL.lowercase().replace(Regex("[^a-z0-9._-]"), "-")
        ) ?: "galaxy-s22"

    fun getToken(context: Context): String =
        secretPrefs(context).getString(KEY_TOKEN, "") ?: ""

    fun saveConfig(
        context: Context,
        url: String,
        deviceId: String,
        token: String,
        offlineLimitMb: Int
    ) {
        prefs(context).edit()
            .putString(KEY_URL, url.trim())
            .putString(KEY_DEVICE_ID, deviceId.trim())
            .putInt(KEY_OFFLINE_LIMIT_MB, offlineLimitMb)
            .apply()
        secretPrefs(context).edit()
            .putString(KEY_TOKEN, token.trim())
            .apply()
    }

    fun savePairedCredentials(
        context: Context,
        url: String,
        deviceId: String,
        apiKey: String
    ) {
        prefs(context).edit()
            .putString(KEY_URL, url.trim())
            .putString(KEY_DEVICE_ID, deviceId.trim())
            .apply()
        secretPrefs(context).edit()
            .putString(KEY_TOKEN, apiKey.trim())
            .apply()
    }

    fun getOfflineLimitMb(context: Context): Int =
        prefs(context).getInt(KEY_OFFLINE_LIMIT_MB, 500)

    fun getOfflineLimitBytes(context: Context): Long {
        val mb = getOfflineLimitMb(context)
        return if (mb <= 0) -1L else mb.toLong() * 1024L * 1024L
    }

    fun wasStreaming(context: Context): Boolean =
        prefs(context).getBoolean(KEY_WAS_STREAMING, false)

    fun setWasStreaming(context: Context, active: Boolean) {
        prefs(context).edit().putBoolean(KEY_WAS_STREAMING, active).apply()
    }

    fun isHideMicIcon(context: Context): Boolean =
        prefs(context).getBoolean(KEY_HIDE_MIC_ICON, false)

    fun setHideMicIcon(context: Context, hide: Boolean) {
        prefs(context).edit().putBoolean(KEY_HIDE_MIC_ICON, hide).apply()
    }

    fun getLanguage(context: Context): String =
        prefs(context).getString(KEY_LANGUAGE, "auto") ?: "auto"

    fun setLanguage(context: Context, language: String) {
        prefs(context).edit().putString(KEY_LANGUAGE, language).apply()
    }

    fun getHardeningMode(context: Context): String =
        prefs(context).getString(KEY_HARDENING_MODE, "none") ?: "none"

    fun setHardeningMode(context: Context, mode: String) {
        prefs(context).edit().putString(KEY_HARDENING_MODE, mode).apply()
    }
}
