package com.blackboxmic.android

import android.os.Bundle
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import com.blackboxmic.android.databinding.ActivitySettingsBinding

class SettingsActivity : AppCompatActivity() {

    private lateinit var binding: ActivitySettingsBinding

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivitySettingsBinding.inflate(layoutInflater)
        setContentView(binding.root)

        binding.urlInput.setText(Prefs.getServerUrl(this))
        binding.deviceIdInput.setText(Prefs.getDeviceId(this))
        binding.tokenInput.setText(Prefs.getToken(this))

        when (Prefs.getOfflineLimitMb(this)) {
            200 -> binding.limit200Mb.isChecked = true
            1024 -> binding.limit1Gb.isChecked = true
            Prefs.OFFLINE_LIMIT_INFINITE -> binding.limitInfinite.isChecked = true
            else -> binding.limit500Mb.isChecked = true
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
            Toast.makeText(this, R.string.msg_saved, Toast.LENGTH_SHORT).show()
            finish()
        }
    }
}
