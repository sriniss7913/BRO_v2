package com.example.bro.bridge

import android.content.Context
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.TimeUnit

/**
 * Silent offline queue (`filesDir/pending_chat_notifs.json`, capped at 500 items)
 * for passive WhatsApp notification capture. Zero UI popups or LLM calls.
 */
object PendingChatQueue {
    private val lock = Any()
    private val jsonMedia = "application/json; charset=utf-8".toMediaType()
    private val client = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(6, TimeUnit.SECONDS)
        .build()

    private fun queueFile(context: Context): File = File(context.filesDir, "pending_chat_notifs.json")

    fun enqueue(context: Context, item: JSONObject) {
        synchronized(lock) {
            val file = queueFile(context)
            val arr = runCatching {
                if (file.exists()) JSONArray(file.readText()) else JSONArray()
            }.getOrElse { JSONArray() }
            arr.put(item)
            val trimmed = if (arr.length() > 500) {
                JSONArray().apply {
                    for (i in (arr.length() - 500) until arr.length()) put(arr.get(i))
                }
            } else arr
            runCatching { file.writeText(trimmed.toString()) }
        }
    }

    fun sendOrEnqueue(context: Context, item: JSONObject) {
        val cfg = BridgeConfig(context)
        val baseUrl = cfg.piUrl.trimEnd('/')
        val token = cfg.pcAgentToken
        if (baseUrl.isBlank() || token.isBlank()) {
            enqueue(context, item)
            return
        }
        val ok = postBatch(baseUrl, token, JSONArray().apply { put(item) })
        if (!ok) enqueue(context, item)
    }

    fun flush(context: Context): Int {
        val cfg = BridgeConfig(context)
        val baseUrl = cfg.piUrl.trimEnd('/')
        val token = cfg.pcAgentToken
        if (baseUrl.isBlank() || token.isBlank()) return 0

        val arr = synchronized(lock) {
            val file = queueFile(context)
            if (!file.exists()) return 0
            runCatching { JSONArray(file.readText()) }.getOrElse { JSONArray() }
        }
        if (arr.length() == 0) return 0

        val ok = postBatch(baseUrl, token, arr)
        if (ok) {
            synchronized(lock) { runCatching { queueFile(context).delete() } }
            return arr.length()
        }
        return 0
    }

    private fun postBatch(baseUrl: String, token: String, items: JSONArray): Boolean {
        val body = JSONObject().put("items", items).toString()
        val req = Request.Builder()
            .url("$baseUrl/chats/ingest")
            .header("Authorization", "Bearer $token")
            .post(body.toRequestBody(jsonMedia))
            .build()
        return runCatching {
            client.newCall(req).execute().use { it.isSuccessful }
        }.getOrDefault(false)
    }
}
