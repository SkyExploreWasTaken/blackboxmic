package com.blackboxmic.android

import android.os.Build
import android.os.Bundle
import android.view.View
import android.widget.ArrayAdapter
import android.widget.EditText
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import com.blackboxmic.android.databinding.ActivitySettingsBinding
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject

class SettingsActivity : AppCompatActivity() {

    private lateinit var binding: ActivitySettingsBinding
    private val httpClient = OkHttpClient()
    private var suppressMicSwitchListener = false
    private var suppressHardeningSwitchListener = false
    private val languageCodes = listOf("auto", "en", "fr", "es", "de", "it", "pt", "ja")
    private val languageLabels = listOf(
        "Auto-detect", "English (en)", "French (fr)", "Spanish (es)",
        "German (de)", "Italian (it)", "Portuguese (pt)", "Japanese (ja)"
    )

    private val batteryLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) {
        refreshPersistenceUi()
    }

    private val qrLauncher = registerForActivityResult(ScanContract()) { result ->
        val raw = result.contents ?: return@registerForActivityResult
        runCatching {
            val json = JSONObject(raw)
            val url = json.getString("url")
            val code = json.getString("code")
            binding.urlInput.setText(url)
            binding.pairCodeInput.setText(code)
            pairWithServer(url, code)
        }.onFailure {
            Toast.makeText(this, R.string.msg_invalid_qr, Toast.LENGTH_SHORT).show()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivitySettingsBinding.inflate(layoutInflater)
        setContentView(binding.root)

        binding.urlInput.setText(Prefs.getServerUrl(this))
        binding.deviceIdInput.setText(Prefs.getDeviceId(this))
        binding.tokenInput.setText(Prefs.getToken(this))

        binding.languageSpinner.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            languageLabels
        )
        val curLangIdx = languageCodes.indexOf(Prefs.getLanguage(this)).coerceAtLeast(0)
        binding.languageSpinner.setSelection(curLangIdx)

        when (Prefs.getOfflineLimitMb(this)) {
            200 -> binding.limit200Mb.isChecked = true
            1024 -> binding.limit1Gb.isChecked = true
            Prefs.OFFLINE_LIMIT_INFINITE -> binding.limitInfinite.isChecked = true
            else -> binding.limit500Mb.isChecked = true
        }

        suppressMicSwitchListener = true
        binding.hideMicIconSwitch.isChecked = Prefs.isHideMicIcon(this)
        suppressMicSwitchListener = false

        binding.scanQrButton.setOnClickListener {
            val opts = ScanOptions().apply {
                setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                setPrompt(getString(R.string.qr_prompt))
                setBeepEnabled(false)
            }
            qrLauncher.launch(opts)
        }

        binding.pairCodeButton.setOnClickListener {
            val url = binding.urlInput.text?.toString().orEmpty().trim()
            val code = binding.pairCodeInput.text?.toString().orEmpty().trim()
            if (url.isEmpty() || code.isEmpty()) {
                Toast.makeText(this, R.string.msg_enter_url_and_code, Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            pairWithServer(url, code)
        }

        binding.saveButton.setOnClickListener {
            val limitMb = when (binding.offlineLimitGroup.checkedRadioButtonId) {
                R.id.limit200Mb -> 200
                R.id.limit1Gb -> 1024
                R.id.limitInfinite -> Prefs.OFFLINE_LIMIT_INFINITE
                else -> 500
            }
            Prefs.saveConfig(
                this,
                binding.urlInput.text?.toString().orEmpty(),
                binding.deviceIdInput.text?.toString().orEmpty(),
                binding.tokenInput.text?.toString().orEmpty(),
                limitMb
            )
            val langIdx = binding.languageSpinner.selectedItemPosition
            if (langIdx in languageCodes.indices) {
                Prefs.setLanguage(this, languageCodes[langIdx])
            }
            Toast.makeText(this, R.string.msg_saved, Toast.LENGTH_SHORT).show()
            finish()
        }

        binding.batteryButton.setOnClickListener {
            if (!PersistenceHelper.isIgnoringBatteryOptimizations(this)) {
                batteryLauncher.launch(PersistenceHelper.batteryExemptionIntent(this))
            }
        }

        binding.rootHardeningSwitch.setOnCheckedChangeListener { _, isChecked ->
            if (suppressHardeningSwitchListener) return@setOnCheckedChangeListener
            if (isChecked) {
                suppressHardeningSwitchListener = true
                binding.shizukuHardeningSwitch.isChecked = false
                suppressHardeningSwitchListener = false
                CoroutineScope(Dispatchers.IO).launch {
                    val res = PersistenceHelper.applyRootHardening(this@SettingsActivity)
                    val ok = res.startsWith("Root OK")
                    withContext(Dispatchers.Main) {
                        if (ok) {
                            Prefs.setHardeningMode(this@SettingsActivity, "root")
                            binding.hideMicIconSwitch.isEnabled = true
                            BlackboxApplication.syncMicPrivacyIndicator(this@SettingsActivity, force = true)
                        } else {
                            Prefs.setHardeningMode(this@SettingsActivity, "none")
                            suppressHardeningSwitchListener = true
                            binding.rootHardeningSwitch.isChecked = false
                            suppressHardeningSwitchListener = false
                            disableHideMicOption()
                        }
                        binding.persistenceText.text = res
                    }
                }
            } else {
                if (Prefs.getHardeningMode(this) == "root") {
                    Prefs.setHardeningMode(this, "none")
                }
                disableHideMicOption()
                CoroutineScope(Dispatchers.IO).launch {
                    val res = PersistenceHelper.revertRootHardening(this@SettingsActivity)
                    withContext(Dispatchers.Main) {
                        binding.persistenceText.text = res
                    }
                }
            }
        }

        binding.shizukuHardeningSwitch.setOnCheckedChangeListener { _, isChecked ->
            if (suppressHardeningSwitchListener) return@setOnCheckedChangeListener
            if (isChecked) {
                suppressHardeningSwitchListener = true
                binding.rootHardeningSwitch.isChecked = false
                suppressHardeningSwitchListener = false
                disableHideMicOption()
                PersistenceHelper.applyShizukuHardening(this) { res ->
                    val failed = res.contains("not running") ||
                        res.contains("permission requested") ||
                        res.contains("error") ||
                        res.contains("failed")
                    runOnUiThread {
                        if (!failed) {
                            Prefs.setHardeningMode(this, "shizuku")
                        } else {
                            Prefs.setHardeningMode(this, "none")
                            suppressHardeningSwitchListener = true
                            binding.shizukuHardeningSwitch.isChecked = false
                            suppressHardeningSwitchListener = false
                        }
                        binding.persistenceText.text = res
                    }
                }
            } else {
                if (Prefs.getHardeningMode(this) == "shizuku") {
                    Prefs.setHardeningMode(this, "none")
                }
                PersistenceHelper.revertShizukuHardening(this) { res ->
                    runOnUiThread {
                        binding.persistenceText.text = res
                    }
                }
            }
        }

        binding.hideMicIconSwitch.setOnCheckedChangeListener { _, isChecked ->
            if (suppressMicSwitchListener) return@setOnCheckedChangeListener
            if (isChecked) {
                AlertDialog.Builder(this)
                    .setTitle(R.string.dialog_hide_mic_title)
                    .setMessage(R.string.dialog_hide_mic_warning)
                    .setCancelable(false)
                    .setPositiveButton(R.string.btn_enable_anyway) { _, _ ->
                        applyHideMicIndicator(true)
                    }
                    .setNegativeButton(android.R.string.cancel) { _, _ ->
                        suppressMicSwitchListener = true
                        binding.hideMicIconSwitch.isChecked = false
                        suppressMicSwitchListener = false
                    }
                    .show()
            } else {
                applyHideMicIndicator(false)
            }
        }

        binding.checkUpdatesButton.setOnClickListener {
            UpdateChecker.checkForUpdate(this, manual = true)
        }

        detectAndRefreshPrivileges()
    }

    override fun onResume() {
        super.onResume()
        refreshPersistenceUi()
    }

    private fun detectAndRefreshPrivileges() {
        CoroutineScope(Dispatchers.IO).launch {
            PersistenceHelper.detectPrivilegeMode()
            withContext(Dispatchers.Main) {
                refreshPersistenceUi()
            }
        }
    }

    private fun refreshPersistenceUi() {
        val batteryOk = PersistenceHelper.isIgnoringBatteryOptimizations(this)
        val mode = PersistenceHelper.detectedMode

        val savedHardening = Prefs.getHardeningMode(this)
        suppressHardeningSwitchListener = true
        binding.rootHardeningSwitch.isChecked = (savedHardening == "root")
        binding.shizukuHardeningSwitch.isChecked = (savedHardening == "shizuku")
        suppressHardeningSwitchListener = false

        binding.batteryButton.isEnabled = !batteryOk
        val rootHardeningEnabled = (savedHardening == "root")
        binding.hideMicIconSwitch.isEnabled = rootHardeningEnabled
        if (!rootHardeningEnabled && binding.hideMicIconSwitch.isChecked) {
            suppressMicSwitchListener = true
            binding.hideMicIconSwitch.isChecked = false
            suppressMicSwitchListener = false
            Prefs.setHideMicIcon(this, false)
        }

        val modeLabel = when (mode) {
            PrivilegeMode.ROOT -> "Root (preferred)"
            PrivilegeMode.SHIZUKU -> "Shizuku"
            PrivilegeMode.NONE -> "None"
        }
        binding.persistenceText.text = getString(
            R.string.persistence_status_fmt,
            if (batteryOk) "Exempt" else "Restricted",
            modeLabel
        )
    }

    private fun disableHideMicOption() {
        val wasEnabled = Prefs.isHideMicIcon(this)
        Prefs.setHideMicIcon(this, false)
        suppressMicSwitchListener = true
        binding.hideMicIconSwitch.isChecked = false
        suppressMicSwitchListener = false
        binding.hideMicIconSwitch.isEnabled = false
        if (wasEnabled) {
            BlackboxApplication.syncMicPrivacyIndicator(this, force = true)
        }
    }

    private fun applyHideMicIndicator(hide: Boolean) {
        if (hide && Prefs.getHardeningMode(this) != "root") {
            disableHideMicOption()
            return
        }
        Prefs.setHideMicIcon(this, hide)
        BlackboxApplication.syncMicPrivacyIndicator(this, force = true)
        CoroutineScope(Dispatchers.IO).launch {
            val res = PersistenceHelper.setMicPrivacyIndicatorHidden(hide)
            withContext(Dispatchers.Main) {
                binding.persistenceText.text = res
            }
        }
    }

    private fun toHttpBaseUrl(wsUrl: String): String {
        val trimmed = wsUrl.trim().trimEnd('/')
        return when {
            trimmed.startsWith("wss://") -> "https://" + trimmed.removePrefix("wss://")
            trimmed.startsWith("ws://") -> "http://" + trimmed.removePrefix("ws://")
            else -> trimmed
        }
    }

    private fun pairWithServer(wsUrl: String, code: String) {
        binding.pairCodeButton.isEnabled = false
        binding.scanQrButton.isEnabled = false

        CoroutineScope(Dispatchers.IO).launch {
            val outcome = runCatching {
                val pubKey = HardwareKeyManager.getOrCreatePublicKeyBase64()
                val bodyJson = JSONObject()
                    .put("code", code.trim().uppercase())
                    .put("public_key", pubKey)
                    .put("compat_key", ProtocolCompat.COMPAT_KEY)
                    .put("model", Build.MODEL)
                    .put("os_version", "Android ${Build.VERSION.RELEASE} (API ${Build.VERSION.SDK_INT})")

                val baseHttp = toHttpBaseUrl(wsUrl)
                val req = Request.Builder()
                    .url("$baseHttp/api/pair")
                    .post(bodyJson.toString().toRequestBody("application/json".toMediaType()))
                    .build()

                httpClient.newCall(req).execute().use { resp ->
                    val text = resp.body?.string().orEmpty()
                    if (!resp.isSuccessful) {
                        error("HTTP ${resp.code}: $text")
                    }
                    val resJson = JSONObject(text)
                    val serverCompat = resJson.optString("compat_key", "")
                    if (serverCompat != ProtocolCompat.COMPAT_KEY) {
                        error("Version mismatch: app=${ProtocolCompat.COMPAT_KEY}, server=$serverCompat")
                    }
                    resJson.getString("device_id") to resJson.getString("api_key")
                }
            }

            withContext(Dispatchers.Main) {
                binding.pairCodeButton.isEnabled = true
                binding.scanQrButton.isEnabled = true
                outcome.onSuccess { (deviceId, apiKey) ->
                    Prefs.savePairedCredentials(this@SettingsActivity, wsUrl, deviceId, apiKey)
                    binding.deviceIdInput.setText(deviceId)
                    binding.tokenInput.setText(apiKey)
                    promptForDeviceName(wsUrl, deviceId, apiKey)
                }.onFailure { err ->
                    Toast.makeText(
                        this@SettingsActivity,
                        getString(R.string.msg_pair_failed, err.message ?: "unknown"),
                        Toast.LENGTH_LONG
                    ).show()
                }
            }
        }
    }

    private fun promptForDeviceName(wsUrl: String, deviceId: String, apiKey: String) {
        val input = EditText(this).apply {
            setText(Build.MODEL)
            setSelection(text.length)
        }
        AlertDialog.Builder(this)
            .setTitle(R.string.dialog_name_title)
            .setMessage(R.string.dialog_name_message)
            .setView(input)
            .setCancelable(false)
            .setPositiveButton(R.string.btn_save) { _, _ ->
                val name = input.text?.toString()?.trim().orEmpty()
                if (name.isNotEmpty()) {
                    sendDeviceName(wsUrl, deviceId, apiKey, name)
                }
            }
            .show()
    }

    private fun sendDeviceName(wsUrl: String, deviceId: String, apiKey: String, customName: String) {
        CoroutineScope(Dispatchers.IO).launch {
            val baseHttp = toHttpBaseUrl(wsUrl)
            val bodyJson = JSONObject()
                .put("device_id", deviceId)
                .put("api_key", apiKey)
                .put("custom_name", customName)
            val req = Request.Builder()
                .url("$baseHttp/api/device/rename")
                .post(bodyJson.toString().toRequestBody("application/json".toMediaType()))
                .build()
            val ok = runCatching { httpClient.newCall(req).execute().use { it.isSuccessful } }
                .getOrDefault(false)
            withContext(Dispatchers.Main) {
                Toast.makeText(
                    this@SettingsActivity,
                    if (ok) R.string.msg_paired_named else R.string.msg_saved,
                    Toast.LENGTH_SHORT
                ).show()
            }
        }
    }
}
