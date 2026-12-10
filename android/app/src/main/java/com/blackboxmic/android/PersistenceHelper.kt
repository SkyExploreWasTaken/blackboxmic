package com.blackboxmic.android

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.PowerManager
import android.provider.Settings
import rikka.shizuku.Shizuku

object PersistenceHelper {

    fun isIgnoringBatteryOptimizations(context: Context): Boolean {
        val pm = context.getSystemService(Context.POWER_SERVICE) as PowerManager
        return pm.isIgnoringBatteryOptimizations(context.packageName)
    }

    fun requestBatteryOptimizationExemption(context: Context) {
        if (isIgnoringBatteryOptimizations(context)) return
        val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
            data = Uri.parse("package:${context.packageName}")
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(intent)
    }

    fun isShizukuAvailable(): Boolean = runCatching { Shizuku.pingBinder() }.getOrDefault(false)

    fun hasShizukuPermission(): Boolean =
        isShizukuAvailable() &&
            runCatching { Shizuku.checkSelfPermission() == 0 }.getOrDefault(false)

    fun requestShizukuPermission(requestCode: Int = 2001) {
        if (isShizukuAvailable() && !hasShizukuPermission()) {
            Shizuku.requestPermission(requestCode)
        }
    }

    /**
     * Apply Doze whitelist and background mic appops via root (`su`).
     * Returns a human-readable result message.
     */
    fun applyRootHardening(context: Context): String {
        val pkg = context.packageName
        val commands = listOf(
            "dumpsys deviceidle whitelist +$pkg",
            "cmd appops set $pkg RUN_IN_BACKGROUND allow",
            "cmd appops set $pkg RUN_ANY_IN_BACKGROUND allow",
            "cmd appops set $pkg RECORD_AUDIO allow"
        ).joinToString(" && ")

        return try {
            val proc = ProcessBuilder("su", "-c", commands)
                .redirectErrorStream(true)
                .start()
            val exit = proc.waitFor()
            val out = proc.inputStream.bufferedReader().readText().trim()
            if (exit == 0) {
                "Root hardening applied ($pkg)"
            } else {
                "Root command failed (exit=$exit): $out"
            }
        } catch (t: Throwable) {
            "Root unavailable: ${t.message}"
        }
    }
}
