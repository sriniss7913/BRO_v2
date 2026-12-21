package com.example.bro.bridge

import android.content.Context
import android.content.SharedPreferences
import java.util.UUID

class BridgeConfig(context: Context) {

    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    var piUrl: String
        get() = (prefs.getString(KEY_PI_URL, DEFAULT_PI_URL) ?: DEFAULT_PI_URL).trim().trimEnd('/')
        set(value) = prefs.edit().putString(KEY_PI_URL, value.trim().trimEnd('/')).apply()

    var pcUrl: String
        get() = (prefs.getString(KEY_PC_URL, DEFAULT_PC_URL) ?: DEFAULT_PC_URL).trim().trimEnd('/')
        set(value) = prefs.edit().putString(KEY_PC_URL, value.trim().trimEnd('/')).apply()

    var pcAgentToken: String
        get() = (prefs.getString(KEY_PC_TOKEN, "") ?: "").trim()
        set(value) = prefs.edit().putString(KEY_PC_TOKEN, value.trim()).apply()

    var sessionId: String
        get() {
            val existing = prefs.getString(KEY_SESSION_ID, null)?.trim()
            if (!existing.isNullOrEmpty()) return existing
            val created = "s24-${UUID.randomUUID().toString().take(8)}"
            prefs.edit().putString(KEY_SESSION_ID, created).apply()
            return created
        }
        set(value) = prefs.edit().putString(KEY_SESSION_ID, value.trim()).apply()

    var ttsLocale: String
        get() = prefs.getString(KEY_TTS_LOCALE, DEFAULT_LOCALE) ?: DEFAULT_LOCALE
        set(value) = prefs.edit().putString(KEY_TTS_LOCALE, value).apply()

    var autoSwitchToPcAfterWake: Boolean
        get() = prefs.getBoolean(KEY_AUTO_SWITCH_PC, true)
        set(value) = prefs.edit().putBoolean(KEY_AUTO_SWITCH_PC, value).apply()

    var liveConversationLoop: Boolean
        get() = prefs.getBoolean(KEY_LIVE_CONV_LOOP, true)
        set(value) = prefs.edit().putBoolean(KEY_LIVE_CONV_LOOP, value).apply()

    var vadTestMode: Boolean
        get() = prefs.getBoolean(KEY_VAD_TEST_MODE, false)
        set(value) = prefs.edit().putBoolean(KEY_VAD_TEST_MODE, value).apply()

    var whisperMode: Boolean
        get() = prefs.getBoolean(KEY_WHISPER_MODE, true)
        set(value) = prefs.edit().putBoolean(KEY_WHISPER_MODE, value).apply()

    var llmProvider: String
        get() = prefs.getString(KEY_LLM_PROVIDER, "gemini") ?: "gemini"
        set(value) = prefs.edit().putString(KEY_LLM_PROVIDER, value.trim().lowercase().ifBlank { "gemini" }).apply()

    var deepSeekApiKey: String
        get() = (prefs.getString(KEY_DEEPSEEK_API_KEY, "") ?: "").ifBlank { com.example.bro.BuildConfig.DEEPSEEK_API_KEY }
        set(value) = prefs.edit().putString(KEY_DEEPSEEK_API_KEY, value.trim()).apply()

    var nvidiaApiKey: String
        get() = (prefs.getString(KEY_NVIDIA_API_KEY, "") ?: "").trim()
        set(value) = prefs.edit().putString(KEY_NVIDIA_API_KEY, value.trim()).apply()

    var nvidiaModel: String
        get() = (prefs.getString(KEY_NVIDIA_MODEL, DEFAULT_NVIDIA_MODEL) ?: DEFAULT_NVIDIA_MODEL).trim().ifBlank { DEFAULT_NVIDIA_MODEL }
        set(value) = prefs.edit().putString(KEY_NVIDIA_MODEL, value.trim().ifBlank { DEFAULT_NVIDIA_MODEL }).apply()

    var routeMode: BridgeRouteMode
        get() = when (prefs.getString(KEY_ROUTE_MODE, "ROUTE_PI")) {
            "ROUTE_PC" -> BridgeRouteMode.ROUTE_PC
            "ROUTE_MULTI" -> BridgeRouteMode.ROUTE_MULTI
            else -> BridgeRouteMode.ROUTE_PI
        }
        set(value) = prefs.edit().putString(KEY_ROUTE_MODE, value.name).apply()

    var piSshHost: String
        get() = prefs.getString(KEY_PI_SSH_HOST, DEFAULT_PI_SSH_HOST) ?: DEFAULT_PI_SSH_HOST
        set(value) = prefs.edit().putString(KEY_PI_SSH_HOST, value.trim().ifBlank { DEFAULT_PI_SSH_HOST }).apply()

    var piSshUser: String
        get() = prefs.getString(KEY_PI_SSH_USER, DEFAULT_PI_SSH_USER) ?: DEFAULT_PI_SSH_USER
        set(value) = prefs.edit().putString(KEY_PI_SSH_USER, value.trim().ifBlank { DEFAULT_PI_SSH_USER }).apply()

    var piSshPassword: String
        get() = prefs.getString(KEY_PI_SSH_PASSWORD, DEFAULT_PI_SSH_PASSWORD) ?: DEFAULT_PI_SSH_PASSWORD
        set(value) = prefs.edit().putString(KEY_PI_SSH_PASSWORD, value).apply()

    var vadSensitivityFactor: Float
        get() = prefs.getFloat(KEY_VAD_SENSITIVITY, 2.0f).coerceIn(1.2f, 4.0f)
        set(value) = prefs.edit().putFloat(KEY_VAD_SENSITIVITY, value.coerceIn(1.2f, 4.0f)).apply()

    var vadManualFloorEnabled: Boolean
        get() = prefs.getBoolean(KEY_VAD_MANUAL_FLOOR_ENABLED, false)
        set(value) = prefs.edit().putBoolean(KEY_VAD_MANUAL_FLOOR_ENABLED, value).apply()

    var vadManualFloorRms: Float
        get() = prefs.getFloat(KEY_VAD_MANUAL_FLOOR_RMS, 260f).coerceIn(80f, 1500f)
        set(value) = prefs.edit().putFloat(KEY_VAD_MANUAL_FLOOR_RMS, value.coerceIn(80f, 1500f)).apply()

    var speechSilenceCutoffMs: Int
        get() = prefs.getInt(KEY_SPEECH_SILENCE_MS, 1800).coerceIn(800, 3500)
        set(value) = prefs.edit().putInt(KEY_SPEECH_SILENCE_MS, value.coerceIn(800, 3500)).apply()

    var bargeInSensitivityFactor: Float
        get() = prefs.getFloat(KEY_BARGE_IN_FACTOR, 2.4f).coerceIn(1.5f, 4.0f)
        set(value) = prefs.edit().putFloat(KEY_BARGE_IN_FACTOR, value.coerceIn(1.5f, 4.0f)).apply()

    var wakeWordEnabled: Boolean
        get() = prefs.getBoolean(KEY_WAKE_WORD_ENABLED, false)
        set(value) = prefs.edit().putBoolean(KEY_WAKE_WORD_ENABLED, value).apply()

    var wakeWordPhrase: String
        get() = (prefs.getString(KEY_WAKE_WORD_PHRASE, "HEY BRO") ?: "HEY BRO").trim().ifBlank { "HEY BRO" }
        set(value) = prefs.edit().putString(KEY_WAKE_WORD_PHRASE, value.trim().ifBlank { "HEY BRO" }).apply()

    var wakeWordVoiceMatchEnabled: Boolean
        get() = prefs.getBoolean(KEY_WAKE_WORD_VOICE_MATCH, false)
        set(value) = prefs.edit().putBoolean(KEY_WAKE_WORD_VOICE_MATCH, value).apply()

    var wakeWordVoiceprint: String
        get() = prefs.getString(KEY_WAKE_WORD_VOICEPRINT, "") ?: ""
        set(value) = prefs.edit().putString(KEY_WAKE_WORD_VOICEPRINT, value).apply()

    companion object {
        const val PREFS_NAME = "bro_prefs"
        const val DEFAULT_PI_URL = "http://100.79.87.60:8768"
        const val DEFAULT_PC_URL = "http://100.79.188.19:8766"
        const val DEFAULT_LOCALE = "ta-IN"
        const val DEFAULT_NVIDIA_MODEL = "moonshotai/kimi-k3.1-pro"
        const val DEFAULT_PI_SSH_HOST = "100.79.87.60"
        const val DEFAULT_PI_SSH_USER = "tony"
        const val DEFAULT_PI_SSH_PASSWORD = "tony"

        private const val KEY_PI_URL = "bridge_pi_url"
        private const val KEY_PC_URL = "bridge_pc_url"
        private const val KEY_PC_TOKEN = "bridge_pc_agent_token"
        private const val KEY_SESSION_ID = "bridge_session_id"
        private const val KEY_TTS_LOCALE = "bridge_tts_locale"
        private const val KEY_AUTO_SWITCH_PC = "bridge_auto_switch_pc"
        private const val KEY_LIVE_CONV_LOOP = "bridge_live_conv_loop"
        private const val KEY_VAD_TEST_MODE = "bridge_vad_test_mode"
        private const val KEY_WHISPER_MODE = "bridge_whisper_mode"
        private const val KEY_LLM_PROVIDER = "bridge_llm_provider"
        private const val KEY_DEEPSEEK_API_KEY = "bridge_deepseek_api_key"
        private const val KEY_NVIDIA_API_KEY = "bridge_nvidia_api_key"
        private const val KEY_NVIDIA_MODEL = "bridge_nvidia_model"
        private const val KEY_ROUTE_MODE = "bridge_route_mode"
        private const val KEY_PI_SSH_HOST = "bridge_pi_ssh_host"
        private const val KEY_PI_SSH_USER = "bridge_pi_ssh_user"
        private const val KEY_PI_SSH_PASSWORD = "bridge_pi_ssh_password"
        private const val KEY_VAD_SENSITIVITY = "bridge_vad_sensitivity"
        private const val KEY_VAD_MANUAL_FLOOR_ENABLED = "bridge_vad_manual_floor_enabled"
        private const val KEY_VAD_MANUAL_FLOOR_RMS = "bridge_vad_manual_floor_rms"
        private const val KEY_SPEECH_SILENCE_MS = "bridge_speech_silence_ms"
        private const val KEY_BARGE_IN_FACTOR = "bridge_barge_in_factor"
        private const val KEY_WAKE_WORD_ENABLED = "bridge_wake_word_enabled"
        private const val KEY_WAKE_WORD_PHRASE = "bridge_wake_word_phrase"
        private const val KEY_WAKE_WORD_VOICE_MATCH = "bridge_wake_word_voice_match"
        private const val KEY_WAKE_WORD_VOICEPRINT = "bridge_wake_word_voiceprint"
    }
}
