package com.example.bro.bridge

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

class BroReminderReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context?, intent: Intent?) {
        if (context == null || intent == null) return
        val rid = intent.getStringExtra("reminder_id").orEmpty()
        if (intent.action == ReminderAlarmScheduler.ACTION_DISMISS_REMINDER) {
            val notifId = intent.getIntExtra("notification_id", ReminderAlarmScheduler.notificationIdFor(rid))
            ReminderAlarmScheduler.dismiss(context, rid, notifId)
            return
        }
        val title = intent.getStringExtra("title").orEmpty().ifBlank { "B.R.O. Reminder" }
        val sid = intent.getStringExtra("session_id").orEmpty().ifBlank { "default" }
        ReminderAlarmScheduler.fireOnce(context, rid, title, sid)
    }
}
