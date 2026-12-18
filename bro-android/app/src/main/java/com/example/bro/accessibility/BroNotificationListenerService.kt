package com.example.bro.accessibility

import android.app.Notification
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import com.example.bro.bridge.BridgeConfig
import com.example.bro.bridge.PendingChatQueue
import com.example.bro.bridge.PendingTxQueue
import java.security.MessageDigest
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * Filters travel, booking, delivery, and meeting notifications locally and forwards
 * structured plan candidates to `tonypi` (`POST /plans/from-notification`).
 */
class BroNotificationListenerService : NotificationListenerService() {

    private val executor = Executors.newSingleThreadExecutor()
    private val http = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(6, TimeUnit.SECONDS)
        .build()
    private val jsonMedia = "application/json; charset=utf-8".toMediaType()

    private val candidateRe = Regex(
        """\b(flight|train|pnr|boarding|booking|confirmed|reservation|delivery|arriving|out for delivery|meeting|calendar|zoom|meet\.google|teams|appointment|reminder)\b""",
        RegexOption.IGNORE_CASE
    )

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        val n = sbn?.notification ?: return
        val extras = n.extras ?: return
        val title = extras.getCharSequence(Notification.EXTRA_TITLE)?.toString()?.trim().orEmpty()
        val text = extras.getCharSequence(Notification.EXTRA_TEXT)?.toString()?.trim().orEmpty()
        val combined = "$title $text".trim()
        if (combined.length < 6) return
        val pkg = sbn.packageName.orEmpty()

        // Silent passive WhatsApp notification capture (zero wake-ups, zero LLM calls)
        if (pkg == "com.whatsapp" || pkg == "com.whatsapp.w4b") {
            val isSummary = (n.flags and Notification.FLAG_GROUP_SUMMARY) != 0
            val bigText = extras.getCharSequence(Notification.EXTRA_BIG_TEXT)?.toString()?.trim().orEmpty()
            val body = bigText.ifBlank { text }
            val convTitle = extras.getCharSequence(Notification.EXTRA_CONVERSATION_TITLE)?.toString()?.trim().orEmpty()
            val lowBody = body.lowercase()
            val isGenericPlaceholder = body.isBlank() ||
                lowBody.contains("checking for new messages") ||
                Regex("""^\d+\s+new\s+messages?$""").matches(lowBody)

            if (!isSummary && !isGenericPlaceholder) {
                val appLabel = if (pkg == "com.whatsapp.w4b") "whatsapp_business" else "whatsapp"
                val bucketMin = sbn.postTime / 60_000L
                val rawKey = "$appLabel|$convTitle|$title|$body|$bucketMin"
                val digest = MessageDigest.getInstance("SHA-256").digest(rawKey.toByteArray(Charsets.UTF_8))
                val dedupeHash = digest.joinToString("") { "%02x".format(it) }.take(32)
                val istTime = runCatching {
                    Instant.ofEpochMilli(sbn.postTime).atZone(ZoneId.of("Asia/Kolkata")).format(DateTimeFormatter.ISO_OFFSET_DATE_TIME)
                }.getOrDefault("")
                val chatItem = JSONObject().apply {
                    put("dedupe_hash", dedupeHash)
                    put("app", appLabel)
                    put("sender", title.take(120))
                    put("conversation_title", convTitle.take(120))
                    put("is_group", if (convTitle.isNotBlank() && convTitle != title) 1 else 0)
                    put("message_preview", body.take(600))
                    put("received_epoch", sbn.postTime / 1000.0)
                    put("received_at_ist", istTime)
                    put("source", "notif_listener")
                }
                executor.execute { PendingChatQueue.sendOrEnqueue(applicationContext, chatItem) }
            }
            return
        }

        val txPayload = TransactionParser.parseIndianTransaction(title, text, pkg, sbn.postTime)
        if (txPayload != null) {
            executor.execute {
                PendingTxQueue.sendOrEnqueue(applicationContext, txPayload)
            }
        }

        if (!candidateRe.containsMatchIn(combined)) return

        executor.execute {
            val cfg = BridgeConfig(applicationContext)
            val baseUrl = cfg.piUrl.trimEnd('/')
            val token = cfg.pcAgentToken
            if (baseUrl.isBlank() || token.isBlank()) return@execute
            val body = JSONObject().apply {
                put("title", title.ifBlank { combined.take(80) })
                put("text", text)
                put("package_name", pkg)
                put("posted_at_ms", sbn.postTime)
            }
            val req = Request.Builder()
                .url("$baseUrl/plans/from-notification")
                .header("Authorization", "Bearer $token")
                .post(body.toString().toRequestBody(jsonMedia))
                .build()
            runCatching { http.newCall(req).execute().close() }
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        executor.shutdown()
    }
}
