package com.example.bro.bridge

import android.app.KeyguardManager
import android.app.usage.UsageStatsManager
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.Log
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import java.util.concurrent.TimeUnit

/**
 * Self-healing Accessibility Watchdog + GPay/Banking Auto-Pause using WRITE_SECURE_SETTINGS.
 */
object AccessibilityWatchdog {
    private const val TAG = "BRO_WATCHDOG"
    private const val PREFS = "bro_watchdog_prefs"
    private const val KEY_PAUSED_UNTIL = "paused_until_ms"
    private const val SERVICE_COMPONENT = "com.example.bro/com.example.bro.accessibility.BroAccessibilityService"
    private const val PAUSE_WINDOW_MS = 90_000L

    val PAYMENT_PACKAGE_BLOCKLIST = setOf(
        "com.google.android.apps.nbu.paisa.user", // Google Pay
        "com.phonepe.app",
        "net.one97.paytm",
        "com.dreamplug.androidapp", // CRED
        "in.org.npci.upiapp", // BHIM
        "com.csam.icici.bank.imobile",
        "com.snapwork.hdfc",
        "com.sbi.lotusintouch",
        "com.axis.mobile",
        "com.msf.kbank.mobile",
        "com.infrasofttech.CentralBank",
        "com.fss.pnbpsp",
        "com.amazon.mShop.android.shopping"
    )

    private val handler = Handler(Looper.getMainLooper())
    private var pendingRunnable: Runnable? = null

    fun isPaymentPackage(packageName: String?): Boolean =
        !packageName.isNullOrBlank() && packageName in PAYMENT_PACKAGE_BLOCKLIST

    fun getPausedUntilEpochMs(context: Context): Long =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getLong(KEY_PAUSED_UNTIL, 0L)

    fun isPausedForPayment(context: Context): Boolean =
        System.currentTimeMillis() < getPausedUntilEpochMs(context)

    fun isAccessibilityEnabled(context: Context): Boolean {
        val raw = runCatching {
            Settings.Secure.getString(context.contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES)
        }.getOrNull().orEmpty()
        return raw.split(':').any { it.equals(SERVICE_COMPONENT, ignoreCase = true) }
    }

    fun pauseForPayment(context: Context, packageName: String) {
        val appCtx = context.applicationContext
        val pausedUntil = System.currentTimeMillis() + PAUSE_WINDOW_MS
        appCtx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putLong(KEY_PAUSED_UNTIL, pausedUntil)
            .apply()

        removeServiceFromSecureSettings(appCtx)
        Log.i(TAG, "Paused BroAccessibilityService for payment app=$packageName until=$pausedUntil")
        scheduleRestoreCheck(appCtx, 15_000L)
    }

    fun ensureAccessibilityEnabled(context: Context): Boolean {
        val appCtx = context.applicationContext
        if (isPausedForPayment(appCtx)) {
            Log.d(TAG, "Skipping restore; paused for payment until ${getPausedUntilEpochMs(appCtx)}")
            return false
        }
        if (isPaymentAppInForeground(appCtx)) {
            pauseForPayment(appCtx, "foreground_payment_app")
            return false
        }
        return addServiceToSecureSettings(appCtx)
    }

    fun tryRestoreIfLeftPayment(context: Context) {
        val appCtx = context.applicationContext
        val now = System.currentTimeMillis()
        val pausedUntil = getPausedUntilEpochMs(appCtx)
        if (pausedUntil <= 0L) return

        val inPayment = isPaymentAppInForeground(appCtx)
        if (inPayment) {
            // Extend pause while user is still inside payment app
            appCtx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .edit()
                .putLong(KEY_PAUSED_UNTIL, now + 30_000L)
                .apply()
            scheduleRestoreCheck(appCtx, 15_000L)
            return
        }

        val km = appCtx.getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
        val locked = km?.isKeyguardLocked == true
        // Restore once user left payment app (or after window expires) and screen isn't locked
        if (!locked && (hasUsageStatsAccess(appCtx) || now >= pausedUntil)) {
            appCtx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .edit()
                .putLong(KEY_PAUSED_UNTIL, 0L)
                .apply()
            addServiceToSecureSettings(appCtx)
            Log.i(TAG, "Restored BroAccessibilityService after payment")
        } else if (now < pausedUntil + 60_000L) {
            scheduleRestoreCheck(appCtx, 15_000L)
        }
    }

    private fun scheduleRestoreCheck(context: Context, delayMs: Long) {
        pendingRunnable?.let { handler.removeCallbacks(it) }
        val r = Runnable { tryRestoreIfLeftPayment(context) }
        pendingRunnable = r
        handler.postDelayed(r, delayMs)

        runCatching {
            val req = OneTimeWorkRequestBuilder<RestoreCheckWorker>()
                .setInitialDelay(delayMs.coerceAtLeast(15_000L), TimeUnit.MILLISECONDS)
                .build()
            WorkManager.getInstance(context).enqueueUniqueWork(
                "bro_accessibility_restore",
                ExistingWorkPolicy.REPLACE,
                req
            )
        }
    }

    private fun hasUsageStatsAccess(context: Context): Boolean {
        val usm = context.getSystemService(Context.USAGE_STATS_SERVICE) as? UsageStatsManager ?: return false
        val end = System.currentTimeMillis()
        val stats = runCatching { usm.queryUsageStats(UsageStatsManager.INTERVAL_DAILY, end - 60_000L, end) }.getOrNull()
        return !stats.isNullOrEmpty()
    }

    private fun isPaymentAppInForeground(context: Context): Boolean {
        val usm = context.getSystemService(Context.USAGE_STATS_SERVICE) as? UsageStatsManager ?: return false
        val end = System.currentTimeMillis()
        val stats = runCatching {
            usm.queryUsageStats(UsageStatsManager.INTERVAL_DAILY, end - 30_000L, end)
        }.getOrNull().orEmpty()
        val recent = stats.maxByOrNull { it.lastTimeUsed } ?: return false
        return isPaymentPackage(recent.packageName) && (end - recent.lastTimeUsed) < 12_000L
    }

    private fun removeServiceFromSecureSettings(context: Context): Boolean {
        return runCatching {
            val cr = context.contentResolver
            val raw = Settings.Secure.getString(cr, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES).orEmpty()
            val remaining = raw.split(':')
                .map { it.trim() }
                .filter { it.isNotEmpty() && !it.equals(SERVICE_COMPONENT, ignoreCase = true) }
            Settings.Secure.putString(cr, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES, remaining.joinToString(":"))
            Settings.Secure.putInt(cr, Settings.Secure.ACCESSIBILITY_ENABLED, if (remaining.isNotEmpty()) 1 else 0)
            true
        }.onFailure { e ->
            Log.w(TAG, "removeServiceFromSecureSettings failed: ${e.message}")
        }.getOrDefault(false)
    }

    private fun addServiceToSecureSettings(context: Context): Boolean {
        return runCatching {
            val cr = context.contentResolver
            val raw = Settings.Secure.getString(cr, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES).orEmpty()
            val list = raw.split(':').map { it.trim() }.filter { it.isNotEmpty() }.toMutableList()
            if (list.none { it.equals(SERVICE_COMPONENT, ignoreCase = true) }) {
                list.add(SERVICE_COMPONENT)
            }
            Settings.Secure.putString(cr, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES, list.joinToString(":"))
            Settings.Secure.putInt(cr, Settings.Secure.ACCESSIBILITY_ENABLED, 1)
            true
        }.onFailure { e ->
            Log.w(TAG, "addServiceToSecureSettings failed: ${e.message}")
        }.getOrDefault(false)
    }

    class RestoreCheckWorker(appContext: Context, params: WorkerParameters) : Worker(appContext, params) {
        override fun doWork(): Result {
            tryRestoreIfLeftPayment(applicationContext)
            return Result.success()
        }
    }
}
