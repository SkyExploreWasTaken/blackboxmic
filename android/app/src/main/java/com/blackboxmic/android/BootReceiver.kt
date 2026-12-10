package com.blackboxmic.android

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import androidx.core.content.ContextCompat

class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action ?: return
        if (action == Intent.ACTION_BOOT_COMPLETED || action == Intent.ACTION_MY_PACKAGE_REPLACED) {
            if (Prefs.wasStreaming(context)) {
                val svc = Intent(context, StreamingService::class.java).apply {
                    this.action = StreamingService.ACTION_START
                }
                ContextCompat.startForegroundService(context, svc)
            }
        }
    }
}
