package com.blackboxmic.android

import android.Manifest
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.widget.Toast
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

    private val batteryLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) {
        refreshPersistenceStatus()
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

        updateToggleButtons(Prefs.wasStreaming(this))
        refreshPersistenceStatus()
        UpdateChecker.checkForUpdate(this, manual = false)

        binding.settingsButton.setOnClickListener {
            startActivity(Intent(this, SettingsActivity::class.java))
        }

        binding.startButton.setOnClickListener {
            if (Prefs.getToken(this).isBlank()) {
                Toast.makeText(this, R.string.msg_missing_token, Toast.LENGTH_SHORT).show()
                startActivity(Intent(this, SettingsActivity::class.java))
                return@setOnClickListener
            }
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
            if (PersistenceHelper.isIgnoringBatteryOptimizations(this)) {
                refreshPersistenceStatus()
            } else {
                val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
                    data = Uri.parse("package:$packageName")
                }
                batteryLauncher.launch(intent)
            }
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
    }

    override fun onResume() {
        super.onResume()
        refreshPersistenceStatus()
    }

    override fun onStop() {
        unregisterReceiver(statusReceiver)
        super.onStop()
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
        binding.batteryButton.isEnabled = !batteryOk
        binding.persistenceText.text = getString(
            R.string.persistence_status_fmt,
            if (batteryOk) "Exempt" else "Restricted",
            if (shizuku) "Detected" else "Not running"
        )
    }
}
