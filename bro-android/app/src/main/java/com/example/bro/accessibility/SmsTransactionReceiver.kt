package com.example.bro.accessibility

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.provider.Telephony
import com.example.bro.bridge.PendingTxQueue
import java.util.concurrent.Executors

/**
 * Optional SMS transaction receiver (`RECEIVE_SMS`) that feeds bank/UPI SMS alerts
 * into the same deduplicated `POST /finance/transaction` pipeline.
 */
class SmsTransactionReceiver : BroadcastReceiver() {
    private val executor = Executors.newSingleThreadExecutor()

    override fun onReceive(context: Context?, intent: Intent?) {
        if (context == null || intent?.action != Telephony.Sms.Intents.SMS_RECEIVED_ACTION) return
        val msgs = runCatching { Telephony.Sms.Intents.getMessagesFromIntent(intent) }.getOrNull() ?: return
        if (msgs.isEmpty()) return

        val sender = msgs.firstOrNull()?.originatingAddress.orEmpty()
        val body = msgs.joinToString("") { it.messageBody.orEmpty() }.trim()
        val ts = msgs.firstOrNull()?.timestampMillis ?: System.currentTimeMillis()
        val tx = TransactionParser.parseIndianTransaction(
            title = sender,
            text = body,
            packageName = "sms:$sender",
            timestampMs = ts
        ) ?: return

        val pending = goAsync()
        val appCtx = context.applicationContext
        executor.execute {
            try {
                PendingTxQueue.sendOrEnqueue(appCtx, tx)
            } finally {
                pending.finish()
            }
        }
    }
}
