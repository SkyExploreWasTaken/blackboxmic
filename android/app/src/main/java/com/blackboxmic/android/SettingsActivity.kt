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

        binding.saveButton.setOnClickListener {
            Prefs.saveConfig(
                this,
                binding.urlInput.text?.toString().orEmpty(),
                binding.deviceIdInput.text?.toString().orEmpty(),
                binding.tokenInput.text?.toString().orEmpty()
            )
            Toast.makeText(this, R.string.msg_saved, Toast.LENGTH_SHORT).show()
            finish()
        }
    }
}
