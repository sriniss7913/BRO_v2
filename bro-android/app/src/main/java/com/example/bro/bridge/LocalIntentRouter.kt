package com.example.bro.bridge

import android.Manifest
import android.accessibilityservice.AccessibilityService
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioManager
import android.net.Uri
import android.provider.ContactsContract
import android.provider.Settings
import androidx.core.content.ContextCompat
import com.example.bro.accessibility.BroAccessibilityService

enum class RouteClass {
    PHONE_ONLY,
    HUB_FIRST,
    PC_ONLY
}

data class LocalActionResult(
    val handled: Boolean,
    val reply: String,
    val target: String = "phone_local"
)

/**
 * Deterministic Phone-First intent classifier and local executor.
 * Intercepts call/dial, app launch, and quick device actions before hitting tonypi or jarvis-pc.
 */
object LocalIntentRouter {
    private val explicitPcOnlyRe = Regex(
        """\b(on pc|on my pc|windows pc|in pc|pc worker|run script|python)\b""",
        RegexOption.IGNORE_CASE
    )

    private val explicitAdbRe = Regex(
        """\b(adb|via adb|use adb|wireless debugging)\b|ஏடிபி""",
        RegexOption.IGNORE_CASE
    )

    private val negatedAdbRe = Regex(
        """\b(no|without|don'?t use|do not use|skip|avoid)\s+adb\b|(?:ஏடிபி|adb)\s*(?:வேண்டாம்|தேவையில்லை|இல்லாமல்)""",
        RegexOption.IGNORE_CASE
    )

    private val explicitPhoneAgentRe = Regex(
        """\b(phone agent|phone native agent|native agent|use phone agent|via phone agent|bro phone agent|in phone agent)\b|போன்\s*ஏஜென்ட்|ஃபோன்\s*ஏஜென்ட்|நேட்டிவ்\s*ஏஜென்ட்|போனோட\s*(?:நேட்டிவ்\s*)?ஏஜென்ட்""",
        RegexOption.IGNORE_CASE
    )

    private val phoneAppUiRe = Regex(
        """\b(redbus|zomato|swiggy|uber|ola|rapido|zepto|blinkit|instamart|irctc|makemytrip|goibibo|flipkart|amazon|bookmyshow|paytm|gpay|phonepe)\b|ரெட்பஸ்""",
        RegexOption.IGNORE_CASE
    )

    private val phoneNativeRe = Regex(
        """\b(call|dial|ring|flashlight|wifi|bluetooth|volume|brightness|back|home|on my phone|on phone|in phone|inside phone|phone settings|test .* phone)\b|கால்|அழை|டயல்|ஃபிளாஷ்லைட்|போன்ல|ஃபோன்ல""",
        RegexOption.IGNORE_CASE
    )

    private val hubFirstRe = Regex(
        """\b(file|files|pdf|download|downloaded|whatsapp|messages|spend|spent|earned|income|transaction|transactions|expense|expenses|db|bro_state|sqlite|table|agenda|schedule|plan|remind|reminder|notification|notifications|watch|check after|reboot|memory|search web|tonypi|pi)\b|எக்ஸ்பென்ஸ்|டேபிள்|ட்ரான்ஸாக்ஷன்|ட்ரான்ஸ்ஷாக்ஷன்|ரிமைண்டர்|நினைவூட்டல்|அஜெண்டா|அர்ஜெண்டா|நோட்டிபிகேஷன்""",
        RegexOption.IGNORE_CASE
    )

    private val callEnRe = Regex("""^\s*(?:please\s+)?(?:call|dial|ring)\s+(.+?)\s*$""", RegexOption.IGNORE_CASE)
    private val callTaSuffixRe = Regex("""^\s*(.+?)(?:க்கு|கு)\s*(?:கால்|அழை)\s*(?:பண்ணு|செய்|போடு)?\s*$""", RegexOption.IGNORE_CASE)
    private val callTaPrefixRe = Regex("""^\s*(?:கால்|டயல்|அழை)\s+(.+?)\s*$""", RegexOption.IGNORE_CASE)

    private val openAppRe = Regex("""^\s*(?:please\s+)?(?:open|launch)\s+(.+?)\s*$""", RegexOption.IGNORE_CASE)
    private val openAppTaRe = Regex("""^\s*(.+?)\s*திற\s*$""", RegexOption.IGNORE_CASE)

    fun isExplicitPcIntent(text: String): Boolean {
        if (explicitPcOnlyRe.containsMatchIn(text)) return true
        return explicitAdbRe.containsMatchIn(text) && !negatedAdbRe.containsMatchIn(text)
    }

    fun isPhoneNativeIntent(text: String): Boolean {
        if (isExplicitPcIntent(text)) return false
        return explicitPhoneAgentRe.containsMatchIn(text) ||
            phoneNativeRe.containsMatchIn(text) ||
            phoneAppUiRe.containsMatchIn(text)
    }

    fun classify(
        text: String,
        routeMode: BridgeRouteMode,
        recentPhoneUiActive: Boolean = false
    ): RouteClass {
        if (routeMode == BridgeRouteMode.ROUTE_PC || isExplicitPcIntent(text)) {
            return RouteClass.PC_ONLY
        }
        if (isPhoneNativeIntent(text) && !hubFirstRe.containsMatchIn(text)) {
            return RouteClass.PHONE_ONLY
        }
        if (callEnRe.containsMatchIn(text) || callTaSuffixRe.containsMatchIn(text) || callTaPrefixRe.containsMatchIn(text)) {
            return RouteClass.PHONE_ONLY
        }
        // Let tonypi handle general & follow-up orchestration automatically when online
        return RouteClass.HUB_FIRST
    }

    fun tryHandleDeterministic(context: Context, text: String): LocalActionResult? {
        val trimmed = text.trim()
        if (trimmed.isEmpty() || isExplicitPcIntent(trimmed)) return null

        // 1. Call / Dial
        val callTarget = callEnRe.find(trimmed)?.groupValues?.getOrNull(1)
            ?: callTaSuffixRe.find(trimmed)?.groupValues?.getOrNull(1)
            ?: callTaPrefixRe.find(trimmed)?.groupValues?.getOrNull(1)
        if (!callTarget.isNullOrBlank()) {
            val cleanedTarget = callTarget
                .replace(Regex("""\b(on my phone|on phone|please|now)\b""", RegexOption.IGNORE_CASE), "")
                .trim()
            if (cleanedTarget.isNotEmpty()) {
                val digitsOnly = cleanedTarget.filter { it.isDigit() || it == '+' }
                if (digitsOnly.count { it.isDigit() } >= 3 && cleanedTarget.all { it.isDigit() || it in "+- ()" }) {
                    launchCallOrDial(context, digitsOnly)
                    return LocalActionResult(true, "Dialing $digitsOnly on your phone.")
                }
                val contact = resolveContactNumber(context, cleanedTarget)
                if (contact != null) {
                    launchCallOrDial(context, contact.second)
                    return LocalActionResult(true, "Calling ${contact.first} (${contact.second}) on your phone.")
                }
                // Not found in local ContactsContract -> return null so tonypi memory / phone agent can try
                return null
            }
        }

        // 2. Navigation / Quick system controls
        val lower = trimmed.lowercase()
        if (lower in setOf("go home", "home", "home screen")) {
            val svc = BroAccessibilityService.instance
            if (svc != null) {
                svc.performGlobalAction(AccessibilityService.GLOBAL_ACTION_HOME)
                return LocalActionResult(true, "Navigated to Home screen.")
            }
        }
        if (lower in setOf("go back", "back")) {
            val svc = BroAccessibilityService.instance
            if (svc != null) {
                svc.performGlobalAction(AccessibilityService.GLOBAL_ACTION_BACK)
                return LocalActionResult(true, "Navigated Back.")
            }
        }
        if (lower.contains("volume up") || lower.contains("increase volume")) {
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
            am?.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_RAISE, AudioManager.FLAG_SHOW_UI)
            return LocalActionResult(true, "Increased media volume.")
        }
        if (lower.contains("volume down") || lower.contains("decrease volume")) {
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
            am?.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_LOWER, AudioManager.FLAG_SHOW_UI)
            return LocalActionResult(true, "Decreased media volume.")
        }
        if (lower in setOf("open wifi", "wifi settings", "open wifi settings")) {
            context.startActivity(Intent(Settings.ACTION_WIFI_SETTINGS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            return LocalActionResult(true, "Opened Wi-Fi settings.")
        }
        if (lower in setOf("open bluetooth", "bluetooth settings", "open bluetooth settings")) {
            context.startActivity(Intent(Settings.ACTION_BLUETOOTH_SETTINGS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            return LocalActionResult(true, "Opened Bluetooth settings.")
        }

        // 3. Deterministic App Launch ("open <app>" / "launch <app>")
        val appQuery = openAppRe.find(trimmed)?.groupValues?.getOrNull(1)
            ?: openAppTaRe.find(trimmed)?.groupValues?.getOrNull(1)
        if (!appQuery.isNullOrBlank()) {
            val cleanedApp = appQuery
                .replace(Regex("""\b(app|on my phone|on phone|in phone)\b""", RegexOption.IGNORE_CASE), "")
                .trim()
            if (cleanedApp.isNotEmpty() && !cleanedApp.contains("file", ignoreCase = true) && !cleanedApp.contains("link", ignoreCase = true)) {
                val resolved = findLauncherPackage(context, cleanedApp)
                if (resolved != null) {
                    val (pkg, label) = resolved
                    if (AccessibilityWatchdog.isPaymentPackage(pkg)) {
                        AccessibilityWatchdog.pauseForPayment(context, pkg)
                    }
                    val launchIntent = context.packageManager.getLaunchIntentForPackage(pkg)
                    if (launchIntent != null) {
                        launchIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        context.startActivity(launchIntent)
                        return LocalActionResult(true, "Opened $label on your phone.")
                    }
                }
            }
        }

        return null
    }

    private fun launchCallOrDial(context: Context, number: String) {
        val hasCallPerm = ContextCompat.checkSelfPermission(context, Manifest.permission.CALL_PHONE) == PackageManager.PERMISSION_GRANTED
        val action = if (hasCallPerm) Intent.ACTION_CALL else Intent.ACTION_DIAL
        val intent = Intent(action, Uri.parse("tel:${Uri.encode(number)}")).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(intent)
    }

    private fun resolveContactNumber(context: Context, nameQuery: String): Pair<String, String>? {
        val hasContactsPerm = ContextCompat.checkSelfPermission(context, Manifest.permission.READ_CONTACTS) == PackageManager.PERMISSION_GRANTED
        if (!hasContactsPerm) return null
        return runCatching {
            val uri = ContactsContract.CommonDataKinds.Phone.CONTENT_URI
            val proj = arrayOf(
                ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME,
                ContactsContract.CommonDataKinds.Phone.NUMBER
            )
            context.contentResolver.query(
                uri,
                proj,
                "${ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME} LIKE ?",
                arrayOf("%$nameQuery%"),
                null
            )?.use { cursor ->
                if (cursor.moveToFirst()) {
                    val name = cursor.getString(0) ?: nameQuery
                    val num = cursor.getString(1) ?: ""
                    if (num.isNotBlank()) name to num else null
                } else null
            }
        }.getOrNull()
    }

    private fun findLauncherPackage(context: Context, query: String): Pair<String, String>? {
        val pm = context.packageManager
        val mainIntent = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        val apps = runCatching { pm.queryIntentActivities(mainIntent, 0) }.getOrNull() ?: return null
        val qLower = query.lowercase()
        var bestPartial: Pair<String, String>? = null
        for (ri in apps) {
            val pkg = ri.activityInfo?.packageName ?: continue
            val label = ri.loadLabel(pm)?.toString()?.trim() ?: continue
            val lLower = label.lowercase()
            if (lLower == qLower) return pkg to label
            if (bestPartial == null && (lLower.contains(qLower) || qLower.contains(lLower))) {
                bestPartial = pkg to label
            }
        }
        return bestPartial
    }
}
