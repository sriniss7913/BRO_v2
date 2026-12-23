package com.example.bro.bridge

import android.Manifest
import android.app.Activity
import android.content.pm.PackageManager
import android.os.Bundle
import androidx.core.content.ContextCompat

/**
 * Invisible trampoline activity for Samsung Modes & Routines / Bluetooth headset triggers.
 * Starts the DeepSeek-only "BRO" voice conversation service (LiveConvService) directly
 * in the background with MediaSession double-tap barge-in, without opening the chat UI.
 */
class BroLiveLauncherActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val hasMic = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        if (hasMic) {
            if (LiveConvService.isRunning.value) {
                LiveConvService.stop(applicationContext)
            } else {
                LiveConvService.start(applicationContext)
            }
        }
        finish()
    }
}
