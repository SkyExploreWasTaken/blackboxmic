package com.blackboxmic.android

import android.content.Context
import android.os.Build

object Prefs {
    private const val FILE = "blackboxmic_prefs"
    private const val KEY_URL = "server_url"
    private const val KEY_DEVICE_ID = "device_id"
    private const val KEY_TOKEN = "token"
    private const val KEY_WAS_STREAMING = "was_streaming"

    private fun prefs(context: Context) =
        context.getSharedPreferences(FILE, Context.MODE_PRIVATE)

    fun getServerUrl(context: Context): String =
        prefs(context).getString(KEY_URL, "ws://192.168.1.100:8765") ?: "ws://192.168.1.100:8765"

    fun getDeviceId(context: Context): String =
        prefs(context).getString(
            KEY_DEVICE_ID,
            Build.MODEL.lowercase().replace(Regex("[^a-z0-9._-]"), "-")
        ) ?: "galaxy-s22"

    fun getToken(context: Context): String =
        prefs(context).getString(KEY_TOKEN, "") ?: ""

    fun saveConfig(context: Context, url: String, deviceId: String, token: String) {
        prefs(context).edit()
            .putString(KEY_URL, url.trim())
            .putString(KEY_DEVICE_ID, deviceId.trim())
            .putString(KEY_TOKEN, token.trim())
            .apply()
    }

    fun wasStreaming(context: Context): Boolean =
        prefs(context).getBoolean(KEY_WAS_STREAMING, false)

    fun setWasStreaming(context: Context, active: Boolean) {
        prefs(context).edit().putBoolean(KEY_WAS_STREAMING, active).apply()
    }
}
