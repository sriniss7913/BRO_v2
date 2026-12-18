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
 * Offline queue persisted in `filesDir/pending_tx.json` so UPI/SMS transactions
 * captured while `tonypi` is unreachable flush automatically on WS reconnect.
 */
object PendingTxQueue {
    private val lock = Any()
    private val jsonMedia = "application/json; charset=utf-8".toMediaType()
    private val client = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(6, TimeUnit.SECONDS)
        .build()

    private fun queueFile(context: Context): File = File(context.filesDir, "pending_tx.json")

    fun enqueue(context: Context, tx: JSONObject) {
        synchronized(lock) {
            val file = queueFile(context)
            val arr = runCatching {
                if (file.exists()) JSONArray(file.readText()) else JSONArray()
            }.getOrElse { JSONArray() }
            arr.put(tx)
            val trimmed = if (arr.length() > 200) {
                JSONArray().apply {
                    for (i in (arr.length() - 200) until arr.length()) put(arr.get(i))
                }
            } else arr
            runCatching { file.writeText(trimmed.toString()) }
        }
    }

    fun sendOrEnqueue(context: Context, tx: JSONObject): Boolean {
        val cfg = BridgeConfig(context)
        val baseUrl = cfg.piUrl.trimEnd('/')
        val token = cfg.pcAgentToken
        if (baseUrl.isBlank() || token.isBlank()) {
            enqueue(context, tx)
            return false
        }
        val sent = postSingle(baseUrl, token, tx)
        if (!sent) enqueue(context, tx)
        return sent
    }

    fun flush(context: Context): Int {
        val cfg = BridgeConfig(context)
        val baseUrl = cfg.piUrl.trimEnd('/')
        val token = cfg.pcAgentToken
        if (baseUrl.isBlank() || token.isBlank()) return 0

        val items = synchronized(lock) {
            val file = queueFile(context)
            if (!file.exists()) return 0
            val arr = runCatching { JSONArray(file.readText()) }.getOrElse { JSONArray() }
            val list = mutableListOf<JSONObject>()
            for (i in 0 until arr.length()) {
                arr.optJSONObject(i)?.let { list.add(it) }
            }
            list
        }
        if (items.isEmpty()) return 0

        var flushed = 0
        val remaining = mutableListOf<JSONObject>()
        var hitNetworkError = false
        for (item in items) {
            if (hitNetworkError) {
                remaining.add(item)
                continue
            }
            if (postSingle(baseUrl, token, item)) {
                flushed++
            } else {
                hitNetworkError = true
                remaining.add(item)
            }
        }

        synchronized(lock) {
            val file = queueFile(context)
            if (remaining.isEmpty()) {
                runCatching { file.delete() }
            } else {
                val out = JSONArray().apply { remaining.forEach { put(it) } }
                runCatching { file.writeText(out.toString()) }
            }
        }
        return flushed
    }

    private fun postSingle(baseUrl: String, token: String, tx: JSONObject): Boolean {
        val req = Request.Builder()
            .url("$baseUrl/finance/transaction")
            .header("Authorization", "Bearer $token")
            .post(tx.toString().toRequestBody(jsonMedia))
            .build()
        return runCatching {
            client.newCall(req).execute().use { resp ->
                resp.isSuccessful || (resp.code in 400..499 && resp.code != 401 && resp.code != 403)
            }
        }.getOrDefault(false)
    }
}
