package com.blackboxmic.android

import android.Manifest
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.blackboxmic.android.databinding.ActivityMainBinding

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { grants ->
        val micGranted = grants[Manifest.permission.RECORD_AUDIO] == true
        if (micGranted) {
            startStreamService()
        } else {
            binding.statusText.text = getString(R.string.status_mic_denied)
        }
    }

    private val statusReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            val text = intent.getStringExtra(StreamingService.EXTRA_STATUS_TEXT) ?: return
            val running = intent.getBooleanExtra(StreamingService.EXTRA_IS_RUNNING, false)
            binding.statusText.text = text
            updateToggleButtons(running)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        binding.urlInput.setText(Prefs.getServerUrl(this))
        binding.deviceIdInput.setText(Prefs.getDeviceId(this))
        binding.tokenInput.setText(Prefs.getToken(this))

        updateToggleButtons(Prefs.wasStreaming(this))
        refreshPersistenceStatus()

        binding.startButton.setOnClickListener {
            saveFields()
            ensurePermissionsAndStart()
        }

        binding.stopButton.setOnClickListener {
            val svc = Intent(this, StreamingService::class.java).apply {
                action = StreamingService.ACTION_STOP
            }
            startService(svc)
            updateToggleButtons(false)
        }

        binding.batteryButton.setOnClickListener {
            PersistenceHelper.requestBatteryOptimizationExemption(this)
        }

        binding.hardeningButton.setOnClickListener {
            if (PersistenceHelper.isShizukuAvailable() && !PersistenceHelper.hasShizukuPermission()) {
                PersistenceHelper.requestShizukuPermission()
            } else {
                val result = PersistenceHelper.applyRootHardening(this)
                binding.persistenceText.text = result
            }
        }
    }

    override fun onStart() {
        super.onStart()
        val filter = IntentFilter(StreamingService.ACTION_STATUS)
        ContextCompat.registerReceiver(
            this,
            statusReceiver,
            filter,
            ContextCompat.RECEIVER_NOT_EXPORTED
        )
        refreshPersistenceStatus()
    }

    override fun onStop() {
        unregisterReceiver(statusReceiver)
        super.onStop()
    }

    private fun saveFields() {
        Prefs.saveConfig(
            this,
            binding.urlInput.text?.toString().orEmpty(),
            binding.deviceIdInput.text?.toString().orEmpty(),
            binding.tokenInput.text?.toString().orEmpty()
        )
    }

    private fun ensurePermissionsAndStart() {
        val needed = mutableListOf<String>()
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            needed += Manifest.permission.RECORD_AUDIO
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            needed += Manifest.permission.POST_NOTIFICATIONS
        }

        if (needed.isEmpty()) {
            startStreamService()
        } else {
            permissionLauncher.launch(needed.toTypedArray())
        }
    }

    private fun startStreamService() {
        val svc = Intent(this, StreamingService::class.java).apply {
            action = StreamingService.ACTION_START
        }
        ContextCompat.startForegroundService(this, svc)
        updateToggleButtons(true)
    }

    private fun updateToggleButtons(running: Boolean) {
        binding.startButton.isEnabled = !running
        binding.stopButton.isEnabled = running
    }

    private fun refreshPersistenceStatus() {
        val batteryOk = PersistenceHelper.isIgnoringBatteryOptimizations(this)
        val shizuku = PersistenceHelper.isShizukuAvailable()
        binding.persistenceText.text = getString(
            R.string.persistence_status_fmt,
            if (batteryOk) "Exempt" else "Restricted",
            if (shizuku) "Detected" else "Not running"
        )
    }
}
