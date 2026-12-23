package com.example.bro.bridge

import android.Manifest
import android.app.Activity
import android.content.pm.PackageManager
import android.os.Bundle
import androidx.core.content.ContextCompat

/**
 * Invisible trampoline activity for Samsung Modes & Routines / Bluetooth headset triggers.
 * Launches B.R.O. Live (AEC hands-free voice) directly in the background and finishes immediately
 * without opening the main chat app UI.
 */
class BroLiveLauncherActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val hasMic = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        if (hasMic) {
            val cfg = BridgeConfig(applicationContext)
            val baseHttp = if (cfg.routeMode == BridgeRouteMode.ROUTE_PC) cfg.pcUrl else cfg.piUrl
            val targetAg = if (cfg.routeMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro"
            if (BroLiveService.isRunning.value) {
                BroLiveService.stop(applicationContext)
            } else {
                BroLiveService.start(
                    context = applicationContext,
                    baseHttpUrl = baseHttp,
                    token = cfg.pcAgentToken,
                    sessionId = cfg.sessionId,
                    targetAgent = targetAg
                )
            }
        }
        finish()
    }
}
