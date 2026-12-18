package com.example.bro.accessibility

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.AccessibilityService.ScreenshotResult
import android.accessibilityservice.AccessibilityService.TakeScreenshotCallback
import android.graphics.Bitmap
import android.util.Log
import android.view.Display
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import com.example.bro.executor.ActionExecutor
import com.example.bro.accessibility.ScreenReader
import java.io.ByteArrayOutputStream
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import kotlin.coroutines.resume
import kotlinx.coroutines.suspendCancellableCoroutine

class BroAccessibilityService : AccessibilityService() {

    companion object {
        var instance: BroAccessibilityService? = null
            private set
        @Volatile
        var screenshotOnlyModeEnabled: Boolean = false

        fun isAccessibilityEnabled(context: android.content.Context): Boolean {
            val enabledServices = android.provider.Settings.Secure.getString(
                context.contentResolver,
                android.provider.Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES
            ) ?: return false
            return enabledServices.contains(context.packageName)
        }
    }

    private lateinit var actionExecutor: ActionExecutor
    private val screenReader = ScreenReader()
    private val screenshotExecutor: ExecutorService = Executors.newSingleThreadExecutor()

    override fun onServiceConnected() {
        super.onServiceConnected()

        instance = this

        actionExecutor = ActionExecutor(this)

        Log.d("BRO", "Accessibility Service Connected")
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        if (event == null) return

        val eventPkg = event.packageName?.toString().orEmpty()
        if (eventPkg == packageName || eventPkg == "com.android.systemui") return

        val isRecording = com.example.bro.agent.BroTrainingManager.isRecordingDemonstration
        // Ignore high-frequency content-change events unless recording a demonstration;
        // payment-app watchdog still triggers on TYPE_WINDOW_STATE_CHANGED, and getRoot() reads on-demand.
        if (!isRecording && event.eventType == AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED) return

        val root = rootInActiveWindow ?: return
        val fgPkg = root.packageName?.toString().orEmpty()

        // Ignore our own app and SystemUI
        if (fgPkg == packageName || fgPkg == "com.android.systemui") return

        if (com.example.bro.bridge.AccessibilityWatchdog.isPaymentPackage(fgPkg)) {
            com.example.bro.bridge.AccessibilityWatchdog.pauseForPayment(applicationContext, fgPkg)
            return
        }

        // Record user manual actions during Demonstration Mode
        if (isRecording) {
            val node = event.source
            val nodeText = (
                node?.text?.toString() ?:
                node?.contentDescription?.toString() ?:
                event.text?.joinToString(" ") ?:
                event.contentDescription?.toString() ?: ""
            ).trim()

            if (nodeText.isNotBlank()) {
                when (event.eventType) {
                    AccessibilityEvent.TYPE_VIEW_CLICKED,
                    AccessibilityEvent.TYPE_VIEW_SELECTED,
                    AccessibilityEvent.TYPE_VIEW_FOCUSED,
                    AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED -> {
                        com.example.bro.agent.BroTrainingManager.recordManualAction("CLICK", nodeText)
                    }
                    AccessibilityEvent.TYPE_VIEW_TEXT_CHANGED -> {
                        com.example.bro.agent.BroTrainingManager.recordManualAction("TYPE", "Input Field", nodeText)
                    }
                }
            }
        }
    }

    override fun onInterrupt() {
        Log.d("BRO", "Accessibility Interrupted")
    }

    override fun onDestroy() {
        super.onDestroy()

        screenshotExecutor.shutdown()
        instance = null
    }

    /**
     * Returns the current root node.
     */
    fun getRoot(): AccessibilityNodeInfo? {
        return rootInActiveWindow
    }

    suspend fun captureScreenshotJpeg(): ByteArray? {
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.R) return null

        return suspendCancellableCoroutine { continuation ->
            try {
                takeScreenshot(
                    Display.DEFAULT_DISPLAY,
                    screenshotExecutor,
                    object : TakeScreenshotCallback {
                        override fun onSuccess(screenshot: ScreenshotResult) {
                            val buffer = screenshot.hardwareBuffer
                            try {
                                val bitmap = Bitmap.wrapHardwareBuffer(buffer, screenshot.colorSpace)
                                if (bitmap == null) {
                                    Log.w("BRO_VISION", "Screenshot could not be converted to a bitmap")
                                    if (continuation.isActive) continuation.resume(null)
                                    return
                                }

                                val jpeg = ByteArrayOutputStream()
                                val encoded = bitmap.compress(Bitmap.CompressFormat.JPEG, 75, jpeg)
                                bitmap.recycle()
                                if (continuation.isActive) {
                                    continuation.resume(if (encoded) jpeg.toByteArray() else null)
                                }
                            } catch (e: Exception) {
                                Log.e("BRO_VISION", "Screenshot encoding failed: ${e.message}", e)
                                if (continuation.isActive) continuation.resume(null)
                            } finally {
                                buffer.close()
                            }
                        }

                        override fun onFailure(errorCode: Int) {
                            Log.w("BRO_VISION", "Screenshot capture failed with code=$errorCode")
                            if (continuation.isActive) continuation.resume(null)
                        }
                    }
                )
            } catch (e: Exception) {
                Log.e("BRO_VISION", "Could not request screenshot: ${e.message}", e)
                if (continuation.isActive) continuation.resume(null)
            }
        }
    }

    /**
     * Returns the current screen formatted for the AI planner.
     */
    fun getCurrentScreenText(): String {

        val root = rootInActiveWindow
            ?: return "No active screen"

        val screen = screenReader.read(root)

        return screenReader.toPrompt(screen)
    }

    suspend fun executeAction(action: com.example.bro.model.Action): Boolean {

        if (!::actionExecutor.isInitialized) {
            Log.d(
                "BRO_EXECUTOR",
                "ActionExecutor not initialized"
            )
            return false
        }

        Log.d(
            "BRO_EXECUTOR",
            "Executing ${action.type} targetId=${action.targetId}"
        )

        val ok = actionExecutor.execute(action)
        if (!ok) {
            forwardErrorToPi("Action failed: type=${action.type} targetId=${action.targetId}")
        }
        return ok
    }

    /**
     * Pruned semantic node serialization: strips empty containers and numbers actionable nodes.
     */
    fun serializePrunedSemanticTree(root: android.view.accessibility.AccessibilityNodeInfo? = rootInActiveWindow): String {
        if (root == null) return "[]"
        val lines = mutableListOf<String>()
        var idx = 1
        fun walk(node: android.view.accessibility.AccessibilityNodeInfo?) {
            if (node == null || !node.isVisibleToUser) return
            val label = node.text?.toString()?.trim().orEmpty()
                .ifBlank { node.contentDescription?.toString()?.trim().orEmpty() }
            val actionable = node.isClickable || node.isEditable || node.isCheckable || node.isScrollable
            if (actionable || label.isNotBlank()) {
                val rect = android.graphics.Rect()
                node.getBoundsInScreen(rect)
                val cls = node.className?.toString()?.substringAfterLast('.') ?: "View"
                if (actionable) {
                    lines.add("[$idx] <$cls> \"${label.take(60)}\" (${rect.centerX()},${rect.centerY()})")
                    idx++
                } else {
                    lines.add("[-] <$cls> \"${label.take(60)}\"")
                }
            }
            for (i in 0 until node.childCount) {
                walk(node.getChild(i))
            }
        }
        walk(root)
        return lines.take(80).joinToString("\n")
    }

    fun computeTreeHash(root: android.view.accessibility.AccessibilityNodeInfo? = rootInActiveWindow): Int {
        if (root == null) return 0
        return (root.packageName?.toString().orEmpty() + "|" + serializePrunedSemanticTree(root)).hashCode()
    }

    /**
     * Self-healing click: performs ACTION_CLICK, waits ~500ms to verify UI tree hash changed,
     * and falls back to `dispatchGesture` coordinate tap if unchanged.
     */
    suspend fun clickNodeWithSelfHealing(node: android.view.accessibility.AccessibilityNodeInfo): Boolean {
        val beforeHash = computeTreeHash(rootInActiveWindow)
        val clicked = node.performAction(android.view.accessibility.AccessibilityNodeInfo.ACTION_CLICK)
        kotlinx.coroutines.delay(500)
        val afterHash = computeTreeHash(rootInActiveWindow)
        if (clicked && afterHash != beforeHash) return true

        val rect = android.graphics.Rect()
        node.getBoundsInScreen(rect)
        if (rect.width() <= 0 || rect.height() <= 0) return clicked
        val path = android.graphics.Path().apply {
            moveTo(rect.centerX().toFloat(), rect.centerY().toFloat())
        }
        val gesture = android.accessibilityservice.GestureDescription.Builder()
            .addStroke(android.accessibilityservice.GestureDescription.StrokeDescription(path, 0L, 60L))
            .build()
        val dispatched = dispatchGesture(gesture, null, null)
        if (!dispatched) {
            forwardErrorToPi("Self-healing gesture fallback failed at (${rect.centerX()},${rect.centerY()})")
        }
        return dispatched
    }

    private fun forwardErrorToPi(message: String) {
        val cfg = com.example.bro.bridge.BridgeConfig(applicationContext)
        val baseUrl = cfg.piUrl.trimEnd('/')
        val token = cfg.pcAgentToken
        if (baseUrl.isBlank() || token.isBlank()) return
        screenshotExecutor.execute {
            runCatching {
                val client = okhttp3.OkHttpClient()
                val media = okhttp3.MediaType.Companion.run { "application/json; charset=utf-8".toMediaType() }
                val json = org.json.JSONObject().apply {
                    put("device", "phone")
                    put("level", "ERROR")
                    put("component", "accessibility")
                    put("message", message.take(500))
                }
                val body = okhttp3.RequestBody.Companion.run { json.toString().toRequestBody(media) }
                val req = okhttp3.Request.Builder()
                    .url("$baseUrl/logs")
                    .header("Authorization", "Bearer $token")
                    .post(body)
                    .build()
                client.newCall(req).execute().close()
            }
        }
    }

} // <-- BroAccessibilityService ends HERE
