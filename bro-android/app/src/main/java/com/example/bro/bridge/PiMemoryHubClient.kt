package com.example.bro.bridge

import android.content.Context
import android.net.Uri
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.TimeUnit

object PiMemoryHubClient {
    private val http = OkHttpClient.Builder()
        .connectTimeout(1500, TimeUnit.MILLISECONDS)
        .readTimeout(2500, TimeUnit.MILLISECONDS)
        .build()

    private val jsonMedia = "application/json; charset=utf-8".toMediaType()

    suspend fun fetchContextBlock(context: Context, query: String): String = withContext(Dispatchers.IO) {
        val cfg = BridgeConfig(context)
        val token = cfg.pcAgentToken
        if (token.isBlank()) return@withContext ""
        val url = "${cfg.piUrl.trimEnd('/')}/memory/context?device=phone&query=${Uri.encode(query.take(300))}&limit=12"
        val req = Request.Builder()
            .url(url)
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        runCatching {
            http.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@use ""
                val raw = resp.body?.string().orEmpty()
                val obj = JSONObject(raw)
                val sb = StringBuilder()
                val memMd = obj.optString("memory_md", "").trim()
                if (memMd.isNotBlank()) {
                    sb.appendLine("### Shared Pi SSD Memory (MEMORY.md)")
                    sb.appendLine(memMd.takeLast(1500))
                }
                val skills = obj.optJSONArray("matched_skills")
                if (skills != null && skills.length() > 0) {
                    sb.appendLine("### Matched Skills")
                    for (i in 0 until minOf(skills.length(), 4)) {
                        val s = skills.optJSONObject(i) ?: continue
                        sb.appendLine("- ${s.optString("name")}: ${s.optString("description")} (cmd: ${s.optString("command")})")
                    }
                }
                val turns = obj.optJSONArray("recent_turns")
                if (turns != null && turns.length() > 0) {
                    sb.appendLine("### Recent Cross-Device History")
                    for (i in 0 until turns.length()) {
                        val t = turns.optJSONObject(i) ?: continue
                        sb.appendLine("[${t.optString("device")}] User: ${t.optString("user_text").take(180)}")
                        sb.appendLine("[${t.optString("device")}] Bro: ${t.optString("assistant_text").take(180)}")
                    }
                }
                sb.toString().trim()
            }
        }.getOrDefault("")
    }

    suspend fun recordTurn(context: Context, userText: String, assistantText: String) = withContext(Dispatchers.IO) {
        val cfg = BridgeConfig(context)
        val token = cfg.pcAgentToken
        if (token.isBlank() || (userText.isBlank() && assistantText.isBlank())) return@withContext
        val payload = JSONObject().apply {
            put("device", "phone")
            put("user_text", userText)
            put("assistant_text", assistantText)
        }
        val req = Request.Builder()
            .url("${cfg.piUrl.trimEnd('/')}/memory/turn")
            .header("Authorization", "Bearer $token")
            .post(payload.toString().toRequestBody(jsonMedia))
            .build()
        runCatching { http.newCall(req).execute().close() }
    }
}
