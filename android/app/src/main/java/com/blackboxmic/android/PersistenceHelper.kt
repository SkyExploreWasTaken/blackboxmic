package com.blackboxmic.android

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.net.Uri
import android.os.IBinder
import android.os.PowerManager
import android.provider.Settings
import rikka.shizuku.Shizuku

enum class PrivilegeMode {
    ROOT,
    SHIZUKU,
    NONE
}

object PersistenceHelper {

    @Volatile
    var detectedMode: PrivilegeMode = PrivilegeMode.NONE
        private set

    fun detectPrivilegeMode(): PrivilegeMode {
        detectedMode = when {
            isRootAvailable() -> PrivilegeMode.ROOT
            isShizukuAvailable() -> PrivilegeMode.SHIZUKU
            else -> PrivilegeMode.NONE
        }
        return detectedMode
    }

    fun isRootAvailable(): Boolean {
        return try {
            val proc = ProcessBuilder("su", "-c", "id")
                .redirectErrorStream(true)
                .start()
            val exit = proc.waitFor()
            val out = proc.inputStream.bufferedReader().readText()
            exit == 0 && out.contains("uid=0")
        } catch (_: Throwable) {
            false
        }
    }

    fun isIgnoringBatteryOptimizations(context: Context): Boolean {
        val pm = context.getSystemService(Context.POWER_SERVICE) as PowerManager
        return pm.isIgnoringBatteryOptimizations(context.packageName)
    }

    fun batteryExemptionIntent(context: Context): Intent =
        Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
            data = Uri.parse("package:${context.packageName}")
        }

    fun isShizukuAvailable(): Boolean = runCatching { Shizuku.pingBinder() }.getOrDefault(false)

    fun hasShizukuPermission(): Boolean =
        isShizukuAvailable() &&
            runCatching {
                Shizuku.checkSelfPermission() == PackageManager.PERMISSION_GRANTED
            }.getOrDefault(false)

    fun requestShizukuPermission(requestCode: Int = 2001) {
        if (isShizukuAvailable() && !hasShizukuPermission()) {
            Shizuku.requestPermission(requestCode)
        }
    }

    private fun hardeningCommand(pkg: String): String = listOf(
        "dumpsys deviceidle whitelist +$pkg",
        "cmd appops set $pkg RUN_IN_BACKGROUND allow",
        "cmd appops set $pkg RUN_ANY_IN_BACKGROUND allow",
        "cmd appops set $pkg RECORD_AUDIO allow"
    ).joinToString(" && ")

    private fun revertHardeningCommand(pkg: String): String = listOf(
        "dumpsys deviceidle whitelist -$pkg",
        "cmd appops set $pkg RUN_IN_BACKGROUND default",
        "cmd appops set $pkg RUN_ANY_IN_BACKGROUND default"
    ).joinToString(" && ")

    fun applyRootHardening(context: Context): String {
        return runRootCommand(hardeningCommand(context.packageName))
    }

    fun revertRootHardening(context: Context): String {
        return runRootCommand(revertHardeningCommand(context.packageName))
    }

    fun setMicPrivacyIndicatorHidden(hide: Boolean): String {
        val enabled = if (hide) "false" else "true"
        return runRootCommand("device_config put privacy camera_mic_icons_enabled $enabled")
    }

    fun runRootCommand(cmd: String): String {
        return try {
            val proc = ProcessBuilder("su", "-c", cmd)
                .redirectErrorStream(true)
                .start()
            val exit = proc.waitFor()
            val out = proc.inputStream.bufferedReader().readText().trim()
            if (exit == 0) {
                "Root OK${if (out.isNotEmpty()) ": $out" else ""}"
            } else {
                "Root failed (exit=$exit): $out"
            }
        } catch (t: Throwable) {
            "Root unavailable: ${t.message}"
        }
    }

    fun applyShizukuHardening(context: Context, onResult: (String) -> Unit) {
        runShizukuCommand(context, hardeningCommand(context.packageName), onResult)
    }

    fun revertShizukuHardening(context: Context, onResult: (String) -> Unit) {
        runShizukuCommand(context, revertHardeningCommand(context.packageName), onResult)
    }

    private fun runShizukuCommand(context: Context, cmd: String, onResult: (String) -> Unit) {
        if (!isShizukuAvailable()) {
            onResult("Shizuku not running")
            return
        }
        if (!hasShizukuPermission()) {
            requestShizukuPermission()
            onResult("Shizuku permission requested — toggle again after granting")
            return
        }
        val args = Shizuku.UserServiceArgs(
            ComponentName(context.packageName, ShellUserService::class.java.name)
        )
            .daemon(false)
            .processNameSuffix("shizuku_shell")
            .debuggable(BuildConfig.DEBUG)
            .version(BuildConfig.VERSION_CODE)

        val conn = object : ServiceConnection {
            override fun onServiceConnected(name: ComponentName?, service: IBinder?) {
                val shell = IShellService.Stub.asInterface(service)
                val res = runCatching { shell.runCommand(cmd) }
                    .getOrElse { "Shizuku error: ${it.message}" }
                runCatching { Shizuku.unbindUserService(args, this, true) }
                onResult("Shizuku: $res")
            }

            override fun onServiceDisconnected(name: ComponentName?) {}
        }
        runCatching {
            Shizuku.bindUserService(args, conn)
        }.onFailure {
            onResult("Shizuku bind failed: ${it.message}")
        }
    }
}
