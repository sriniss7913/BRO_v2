package com.example.bro.bridge

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.Context
import android.content.Intent
import android.graphics.Path
import android.os.Bundle
import android.view.accessibility.AccessibilityNodeInfo
import com.example.bro.BuildConfig
import com.example.bro.accessibility.BroAccessibilityService
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.withContext
import okhttp3.Call
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

object PendingDeltaQueue {
    private val lock = Any()
    private val jsonMedia = "application/json; charset=utf-8".toMediaType()
    private val client = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(8, TimeUnit.SECONDS)
        .build()

    private fun deltaFile(context: Context): File = File(context.filesDir, "pending_delta.json")

    fun enqueueMemory(context: Context, fact: String, category: String = "general") {
        if (fact.isBlank()) return
        synchronized(lock) {
            val file = deltaFile(context)
            val root = runCatching {
                if (file.exists()) JSONObject(file.readText()) else JSONObject()
            }.getOrElse { JSONObject() }
            val mems = root.optJSONArray("memories") ?: JSONArray()
            mems.put(JSONObject().apply {
                put("fact", fact.take(400))
                put("source", "phone_offline_gemini")
                put("category", category)
            })
            root.put("memories", mems)
            runCatching { file.writeText(root.toString()) }
        }
    }

    fun flush(context: Context): Boolean {
        val cfg = BridgeConfig(context)
        val baseUrl = cfg.piUrl.trimEnd('/')
        val token = cfg.pcAgentToken
        if (baseUrl.isBlank() || token.isBlank()) return false

        val payload = synchronized(lock) {
            val file = deltaFile(context)
            if (!file.exists()) return true
            runCatching { JSONObject(file.readText()) }.getOrNull()
        } ?: return true

        val req = Request.Builder()
            .url("$baseUrl/brain/sync-delta")
            .header("Authorization", "Bearer $token")
            .post(payload.toString().toRequestBody(jsonMedia))
            .build()
        val ok = runCatching {
            client.newCall(req).execute().use { it.isSuccessful }
        }.getOrDefault(false)
        if (ok) {
            synchronized(lock) { runCatching { deltaFile(context).delete() } }
        }
        return ok
    }
}

/**
 * Gemini-only Step-3 fallback agent when both `tonypi` and `jarvis-pc` are unreachable.
 * Uses cached `filesDir/brain/user.md` + `state_snapshot.json` and executes phone actions
 * via `BroAccessibilityService` function calling.
 */
class PhoneDirectGeminiAgent(
    private val context: Context,
    private val brainSync: BrainSyncManager,
    private val speech: LocalSpeechController? = null
) {
    companion object {
        val cancelled = AtomicBoolean(false)
        @Volatile
        var activeCall: Call? = null

        fun cancelActive() {
            cancelled.set(true)
            runCatching { activeCall?.cancel() }
            activeCall = null
        }
    }

    private val jsonMedia = "application/json; charset=utf-8".toMediaType()
    private val client = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(45, TimeUnit.SECONDS)
        .build()

    suspend fun runDeepSeekOffline(
        prompt: String,
        sessionId: String = "default",
        apiKey: String,
        imageBytes: ByteArray? = null,
        imageMime: String = "image/jpeg"
    ): RouteChatResult = withContext(Dispatchers.IO) {
        val key = apiKey.trim()
        if (key.isBlank()) {
            return@withContext RouteChatResult(ok = false, reply = "", targetAgent = "phone_deepseek", error = "DeepSeek API key is blank.")
        }
        val userMd = brainSync.getUserProfile().take(1200)
        val snap = brainSync.getStateSnapshot().take(2500)
        val sysText = buildString {
            append("You are B.R.O. running directly on Srini's Galaxy S24 while tonypi is unreachable.\n")
            append("Answer concisely in natural Tanglish/English using the cached brain state below.\n")
            if (userMd.isNotBlank()) append("\n[USER_MD]\n").append(userMd)
            if (snap.isNotBlank()) append("\n[STATE_SNAPSHOT]\n").append(snap)
        }
        val msgs = JSONArray().apply {
            put(JSONObject().put("role", "system").put("content", sysText))
        }
        val recentTurns = runCatching {
            BridgeDatabase.get(context).turnDao().getRecentTurns(sessionId, 10)
        }.getOrDefault(emptyList())
        for (t in recentTurns) {
            val txt = t.text.trim()
            if (txt.isBlank()) continue
            if (txt == prompt.trim() && t.role == "user" && t == recentTurns.lastOrNull()) continue
            msgs.put(JSONObject().put("role", if (t.role == "assistant") "assistant" else "user").put("content", txt))
        }
        if (imageBytes != null && imageBytes.isNotEmpty()) {
            val b64 = android.util.Base64.encodeToString(imageBytes, android.util.Base64.NO_WRAP)
            val contentArr = JSONArray().apply {
                put(JSONObject().put("type", "text").put("text", prompt.ifBlank { "Analyze this image." }))
                put(JSONObject().put("type", "image_url").put("image_url", JSONObject().put("url", "data:$imageMime;base64,$b64")))
            }
            msgs.put(JSONObject().put("role", "user").put("content", contentArr))
        } else {
            msgs.put(JSONObject().put("role", "user").put("content", prompt))
        }

        val body = JSONObject().apply {
            put("model", "deepseek-4-1-flash-1214")
            put("messages", msgs)
            put("temperature", 0.3)
            put("max_tokens", 2048)
        }
        val req = Request.Builder()
            .url("https://inference.verda.com/v1/chat/completions")
            .header("Authorization", "Bearer $key")
            .post(body.toString().toRequestBody(jsonMedia))
            .build()
        val reply = runCatching {
            client.newCall(req).execute().use { r ->
                if (!r.isSuccessful) return@use ""
                val j = JSONObject(r.body?.string().orEmpty())
                j.optJSONArray("choices")?.optJSONObject(0)?.optJSONObject("message")?.optString("content", "").orEmpty().trim()
            }
        }.getOrDefault("")
        if (reply.isNotBlank()) {
            RouteChatResult(ok = true, reply = reply, targetAgent = "phone_deepseek")
        } else {
            RouteChatResult(ok = false, reply = "", targetAgent = "phone_deepseek", error = "DeepSeek offline call failed.")
        }
    }

    /**
     * Standalone local Phone Agent (`phone_s24` Accessibility UI step planning) using DeepSeek V4.1 Flash
     * with `reasoning_effort = "low"` and `max_tokens = 4096`.
     */
    data class UiAgentTelemetry(
        val completed: Boolean = false,
        val lastPackage: String = "",
        val lastNodeCount: Int = 0,
        val needsVisionFallback: Boolean = false,
        val failedAction: String = ""
    )

    @Volatile
    var lastUiTelemetry: UiAgentTelemetry = UiAgentTelemetry()

    suspend fun runDeepSeekUiAgent(
        prompt: String,
        sessionId: String = "default",
        apiKey: String,
        priorContext: String = ""
    ): RouteChatResult = withContext(Dispatchers.IO) {
        val key = apiKey.trim()
        if (key.isBlank()) {
            return@withContext RouteChatResult(ok = false, reply = "", targetAgent = "phone_s24", error = "DeepSeek API key is blank.")
        }
        val userMd = brainSync.getUserProfile().take(1200)
        val snap = brainSync.getStateSnapshot().take(2500)
        val sysText = buildString {
            append("You are B.R.O.'s Tier-2 Native Android Accessibility Agent (`phone_s24`).\n")
            append("Execute multi-step app tasks end-to-end inside this loop (e.g., open app -> tap tab -> type From/To -> select dropdown -> tap Search -> read results) before returning your final observation.\n")
            append("ONLY pause to ask the user for confirmation on irreversible or financial actions (payment, booking checkout, deleting data, sending money). NEVER pause or ask permission for read-only navigation, typing search fields, or reading results.\n")
            append("Report ONLY observed results concisely.\n")
            if (priorContext.isNotBlank()) append("\n[PRIOR_TIER_CONTEXT]\n").append(priorContext.take(1000))
            if (userMd.isNotBlank()) append("\n[USER_MD]\n").append(userMd)
            if (snap.isNotBlank()) append("\n[STATE_SNAPSHOT]\n").append(snap)
        }
        val messages = JSONArray().apply {
            put(JSONObject().put("role", "system").put("content", sysText))
            put(JSONObject().put("role", "user").put("content", prompt))
        }
        val tools = buildOpenAiToolDeclarations()
        var finalReply = ""
        var lastToolSummary = ""
        var lastReasoning = ""
        var lastFinishReason = "unknown"
        var lastFailedAction = ""
        var loopCompleted = false

        cancelled.set(false)
        for (step in 0 until 12) {
            if (cancelled.get() || !kotlin.coroutines.coroutineContext.isActive) {
                return@withContext RouteChatResult(
                    ok = false,
                    reply = "",
                    cancelled = true,
                    targetAgent = "phone_s24",
                    error = "Phone automation cancelled."
                )
            }
            android.util.Log.i("BRO_PHONE_AGENT", "runDeepSeekUiAgent url=https://inference.verda.com/v1/chat/completions model=deepseek-4-1-flash-1214 step=$step")
            val body = JSONObject().apply {
                put("model", "deepseek-4-1-flash-1214")
                put("messages", messages)
                put("tools", tools)
                put("reasoning_effort", "low")
                put("max_tokens", 4096)
                put("temperature", 0.2)
                put("thinking", JSONObject().put("type", "enabled"))
            }
            val req = Request.Builder()
                .url("https://inference.verda.com/v1/chat/completions")
                .header("Authorization", "Bearer $key")
                .post(body.toString().toRequestBody(jsonMedia))
                .build()
            val call = client.newCall(req)
            activeCall = call
            val respJson = runCatching {
                call.execute().use { r ->
                    if (!r.isSuccessful) return@use null
                    JSONObject(r.body?.string().orEmpty())
                }
            }.getOrNull()
            activeCall = null
            if (cancelled.get() || !kotlin.coroutines.coroutineContext.isActive) {
                return@withContext RouteChatResult(
                    ok = false,
                    reply = "",
                    cancelled = true,
                    targetAgent = "phone_s24",
                    error = "Phone automation cancelled."
                )
            }
            if (respJson == null) break

            val choice0 = respJson.optJSONArray("choices")?.optJSONObject(0)
            lastFinishReason = choice0?.optString("finish_reason", "unknown").orEmpty().ifBlank { "unknown" }
            val msgObj = choice0?.optJSONObject("message") ?: break
            val rcText = msgObj.optString("reasoning_content", "").trim()
            if (rcText.isNotBlank()) lastReasoning = rcText
            val toolCalls = msgObj.optJSONArray("tool_calls")
            if (toolCalls == null || toolCalls.length() == 0) {
                finalReply = msgObj.optString("content", "").trim()
                loopCompleted = finalReply.isNotBlank()
                break
            }

            val assistantMsg = JSONObject().apply {
                put("role", "assistant")
                put("content", msgObj.optString("content", ""))
                put("tool_calls", toolCalls)
                if (msgObj.has("reasoning_content") && !msgObj.isNull("reasoning_content")) {
                    put("reasoning_content", msgObj.optString("reasoning_content", ""))
                }
            }
            messages.put(assistantMsg)

            var mutatedUi = false
            for (i in 0 until toolCalls.length()) {
                val tc = toolCalls.optJSONObject(i) ?: continue
                val tcId = tc.optString("id", "call_$i")
                val fnObj = tc.optJSONObject("function") ?: JSONObject()
                val fnName = fnObj.optString("name", "")
                val args = runCatching { JSONObject(fnObj.optString("arguments", "{}")) }.getOrDefault(JSONObject())
                val toolOut = executeTool(fnName, args)
                if (!toolOut.optBoolean("ok", true) && fnName == "type_text") {
                    lastFailedAction = "type_text"
                } else if (toolOut.optBoolean("ok", true) && fnName == "type_text") {
                    lastFailedAction = ""
                }
                if (fnName in setOf("open_app", "click_node_or_xy", "type_text", "scroll", "global_action")) {
                    mutatedUi = true
                }
                lastToolSummary = "$fnName -> ${toolOut.toString().take(300)}"
                val contentObj = if (mutatedUi && i == toolCalls.length() - 1) {
                    delay(450)
                    val freshNodes = BroAccessibilityService.instance?.serializePrunedSemanticTree()?.take(3500).orEmpty()
                    if (freshNodes.isNotBlank()) toolOut.put("fresh_screen_nodes", freshNodes)
                    toolOut.toString()
                } else {
                    toolOut.toString()
                }
                messages.put(JSONObject().apply {
                    put("role", "tool")
                    put("tool_call_id", tcId)
                    put("content", contentObj)
                })
            }
        }

        if (finalReply.isBlank()) {
            android.util.Log.i("BRO_PHONE_AGENT", "runDeepSeekUiAgent max steps reached (lastFinishReason=$lastFinishReason); running final tool-less summary")
            messages.put(JSONObject().put("role", "user").put("content", "Summarize clearly what you observed and accomplished on screen so far."))
            val sumBody = JSONObject().apply {
                put("model", "deepseek-4-1-flash-1214")
                put("messages", messages)
                put("max_tokens", 1024)
                put("temperature", 0.2)
            }
            val sumReq = Request.Builder()
                .url("https://inference.verda.com/v1/chat/completions")
                .header("Authorization", "Bearer $key")
                .post(sumBody.toString().toRequestBody(jsonMedia))
                .build()
            finalReply = runCatching {
                client.newCall(sumReq).execute().use { r ->
                    if (!r.isSuccessful) return@use ""
                    JSONObject(r.body?.string().orEmpty())
                        .optJSONArray("choices")?.optJSONObject(0)?.optJSONObject("message")?.optString("content", "")?.trim().orEmpty()
                }
            }.getOrDefault("")
            if (finalReply.isBlank()) {
                val fallback = when {
                    lastToolSummary.isNotBlank() -> "Phone UI step completed ($lastToolSummary)"
                    lastReasoning.isNotBlank() -> lastReasoning.take(350)
                    else -> "Phone UI step finished (finishReason=$lastFinishReason)."
                }
                return@withContext RouteChatResult(ok = true, reply = fallback, targetAgent = "phone_s24")
            }
        }
        val svcNow = BroAccessibilityService.instance
        val lastPkg = svcNow?.rootInActiveWindow?.packageName?.toString().orEmpty()
        val treeTxt = svcNow?.serializePrunedSemanticTree().orEmpty()
        val nodeCnt = if (treeTxt.isBlank()) 0 else treeTxt.lines().count { it.isNotBlank() }
        val needsVision = !loopCompleted || nodeCnt <= 2 || lastFailedAction.isNotBlank()
        lastUiTelemetry = UiAgentTelemetry(
            completed = loopCompleted,
            lastPackage = lastPkg,
            lastNodeCount = nodeCnt,
            needsVisionFallback = needsVision,
            failedAction = lastFailedAction
        )
        speech?.speak(finalReply)
        RouteChatResult(ok = true, reply = finalReply, targetAgent = "phone_s24")
    }

    suspend fun run(prompt: String, sessionId: String = "default"): RouteChatResult = withContext(Dispatchers.IO) {
        val apiKey = resolveApiKey()
        if (apiKey.isBlank()) {
            return@withContext RouteChatResult(
                ok = false,
                reply = "",
                targetAgent = "phone_gemini",
                error = "Both Pi and PC are unreachable, and GEMINI_API_KEY is not configured on phone."
            )
        }

        val userMd = brainSync.getUserProfile().take(1200)
        val snap = brainSync.getStateSnapshot().take(2500)
        val sysText = buildString {
            append("You are B.R.O. running directly on Srini's Galaxy S24 while tonypi and Windows PC are offline.\n")
            append("Answer concisely in natural Tanglish/English using the cached brain state below, ")
            append("and use the Android accessibility tools if the user wants an on-device phone action.\n")
            if (userMd.isNotBlank()) append("\n[USER_MD]\n").append(userMd)
            if (snap.isNotBlank()) append("\n[STATE_SNAPSHOT]\n").append(snap)
        }

        val contents = JSONArray()
        val recentTurns = runCatching {
            BridgeDatabase.get(context).turnDao().getRecentTurns(sessionId, 10)
        }.getOrDefault(emptyList())
        for (t in recentTurns) {
            val txt = t.text.trim()
            if (txt.isBlank()) continue
            if (txt == prompt.trim() && t.role == "user" && t == recentTurns.lastOrNull()) continue
            val role = if (t.role == "assistant") "model" else "user"
            contents.put(JSONObject().apply {
                put("role", role)
                put("parts", JSONArray().apply { put(JSONObject().apply { put("text", txt) }) })
            })
        }
        contents.put(JSONObject().apply {
            put("role", "user")
            put("parts", JSONArray().apply { put(JSONObject().apply { put("text", prompt) }) })
        })

        var finalReply = ""
        for (step in 0 until 4) {
            val body = JSONObject().apply {
                put("systemInstruction", JSONObject().apply {
                    put("parts", JSONArray().apply { put(JSONObject().apply { put("text", sysText) }) })
                })
                put("contents", contents)
                put("tools", JSONArray().apply {
                    put(JSONObject().apply { put("functionDeclarations", buildToolDeclarations()) })
                })
                put("generationConfig", JSONObject().apply {
                    put("temperature", 0.3)
                    put("maxOutputTokens", 512)
                })
            }

            val req = Request.Builder()
                .url("https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent?key=$apiKey")
                .post(body.toString().toRequestBody(jsonMedia))
                .build()

            val respJson = runCatching {
                client.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) return@use null
                    JSONObject(r.body?.string().orEmpty())
                }
            }.getOrNull() ?: break

            val candidate = respJson.optJSONArray("candidates")?.optJSONObject(0) ?: break
            val contentObj = candidate.optJSONObject("content") ?: break
            val parts = contentObj.optJSONArray("parts") ?: break

            val fnCalls = mutableListOf<JSONObject>()
            val textParts = mutableListOf<String>()
            for (i in 0 until parts.length()) {
                val p = parts.optJSONObject(i) ?: continue
                p.optJSONObject("functionCall")?.let { fnCalls.add(it) }
                val txt = p.optString("text", "").trim()
                if (txt.isNotBlank()) textParts.add(txt)
            }

            if (fnCalls.isEmpty()) {
                finalReply = textParts.joinToString("\n").trim()
                break
            }

            contents.put(contentObj)
            val respParts = JSONArray()
            for (fc in fnCalls) {
                val name = fc.optString("name", "")
                val args = fc.optJSONObject("args") ?: JSONObject()
                val toolOut = executeTool(name, args)
                respParts.put(JSONObject().apply {
                    put("functionResponse", JSONObject().apply {
                        put("name", name)
                        put("response", JSONObject().apply { put("result", toolOut) })
                    })
                })
            }
            contents.put(JSONObject().apply {
                put("role", "user")
                put("parts", respParts)
            })
        }

        if (finalReply.isBlank()) {
            return@withContext RouteChatResult(
                ok = false,
                reply = "",
                targetAgent = "phone_gemini",
                error = "Both tonypi and Windows PC are unreachable; phone Gemini fallback did not return a reply."
            )
        }

        PendingDeltaQueue.enqueueMemory(context, "Offline Q: ${prompt.take(100)} -> ${finalReply.take(120)}")
        speech?.speak(finalReply)
        RouteChatResult(ok = true, reply = finalReply, targetAgent = "phone_gemini")
    }

    private fun resolveApiKey(): String {
        val bc = runCatching { BuildConfig.GEMINI_API_KEY }.getOrDefault("").trim()
        if (bc.isNotBlank()) return bc
        val prefs = context.getSharedPreferences("bro_prefs", Context.MODE_PRIVATE)
        return prefs.getString("gemini_api_key", "")?.trim().orEmpty()
    }

    private suspend fun executeTool(name: String, args: JSONObject): JSONObject {
        if (name != "open_app") {
            AccessibilityWatchdog.ensureAccessibilityEnabled(context)
        }
        val svc = BroAccessibilityService.instance
        return when (name) {
            "get_screen_nodes" -> {
                if (svc == null) JSONObject().put("error", "AccessibilityService not connected")
                else JSONObject().put("nodes", svc.serializePrunedSemanticTree())
            }
            "open_app" -> {
                val pkg = args.optString("package_name", "").trim()
                val launch = context.packageManager.getLaunchIntentForPackage(pkg)
                if (launch == null) {
                    JSONObject().put("ok", false).put("error", "App not found: $pkg")
                } else {
                    launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    context.startActivity(launch)
                    delay(800)
                    JSONObject().put("ok", true).put("opened", pkg)
                }
            }
            "click_node_or_xy" -> {
                if (svc == null) return JSONObject().put("ok", false).put("error", "AccessibilityService not connected")
                val x = args.optDouble("x", -1.0).toFloat()
                val y = args.optDouble("y", -1.0).toFloat()
                val query = args.optString("text", "").trim()
                if (query.isNotBlank()) {
                    val root = svc.rootInActiveWindow
                    val target = findNodeByText(root, query)
                    if (target != null) {
                        val ok = svc.clickNodeWithSelfHealing(target)
                        return JSONObject().put("ok", ok).put("clicked", query)
                    }
                }
                if (x >= 0f && y >= 0f) {
                    val path = Path().apply { moveTo(x, y) }
                    val g = GestureDescription.Builder()
                        .addStroke(GestureDescription.StrokeDescription(path, 0L, 60L))
                        .build()
                    val ok = svc.dispatchGesture(g, null, null)
                    JSONObject().put("ok", ok).put("xy", "$x,$y")
                } else {
                    JSONObject().put("ok", false).put("error", "Node or coordinates not provided")
                }
            }
            "type_text" -> {
                if (svc == null) return JSONObject().put("ok", false).put("error", "AccessibilityService not connected")
                val txt = args.optString("text", "")
                val root = svc.rootInActiveWindow
                // Tier 1: FOCUS_INPUT -> ACTION_SET_TEXT
                val focused = root?.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
                val b1 = Bundle().apply { putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, txt) }
                if (focused != null && focused.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, b1)) {
                    return JSONObject().put("ok", true).put("tier", "focus_set_text")
                }
                // Tier 2: Recursive editable node -> CLICK + FOCUS -> wait 200ms -> ACTION_SET_TEXT
                val editable = focused ?: findEditableNode(root)
                if (editable != null) {
                    editable.performAction(AccessibilityNodeInfo.ACTION_CLICK)
                    editable.performAction(AccessibilityNodeInfo.ACTION_FOCUS)
                    delay(200)
                    val b2 = Bundle().apply { putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, txt) }
                    if (editable.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, b2)) {
                        return JSONObject().put("ok", true).put("tier", "editable_set_text")
                    }
                    // Tier 3: ClipboardManager -> ACTION_PASTE
                    val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as? android.content.ClipboardManager
                    if (cm != null) {
                        withContext(Dispatchers.Main) {
                            cm.setPrimaryClip(android.content.ClipData.newPlainText("bro_input", txt))
                        }
                        delay(80)
                        if (editable.performAction(AccessibilityNodeInfo.ACTION_PASTE)) {
                            delay(150)
                            editable.refresh()
                            val curTxt = editable.text?.toString().orEmpty()
                            if (curTxt.contains(txt.take(6), ignoreCase = true) || txt.isEmpty()) {
                                return JSONObject().put("ok", true).put("tier", "clipboard_paste")
                            }
                        }
                    }
                }
                JSONObject().put("ok", false).put("error", "3-tier type_text failed").put("needs_adb_fallback", true)
            }
            "scroll" -> {
                if (svc == null) return JSONObject().put("ok", false).put("error", "AccessibilityService not connected")
                val dir = args.optString("direction", "down").lowercase()
                val p = Path().apply {
                    if (dir == "up") { moveTo(540f, 700f); lineTo(540f, 1500f) }
                    else { moveTo(540f, 1500f); lineTo(540f, 700f) }
                }
                val g = GestureDescription.Builder()
                    .addStroke(GestureDescription.StrokeDescription(p, 0L, 250L))
                    .build()
                JSONObject().put("ok", svc.dispatchGesture(g, null, null))
            }
            "global_action" -> {
                if (svc == null) return JSONObject().put("ok", false).put("error", "AccessibilityService not connected")
                val action = when (args.optString("action", "back").lowercase()) {
                    "home" -> AccessibilityService.GLOBAL_ACTION_HOME
                    "recents" -> AccessibilityService.GLOBAL_ACTION_RECENTS
                    else -> AccessibilityService.GLOBAL_ACTION_BACK
                }
                JSONObject().put("ok", svc.performGlobalAction(action))
            }
            else -> JSONObject().put("ok", false).put("error", "Unknown tool: $name")
        }
    }

    private fun findEditableNode(node: AccessibilityNodeInfo?): AccessibilityNodeInfo? {
        if (node == null) return null
        val cls = node.className?.toString().orEmpty()
        if (node.isVisibleToUser && (node.isEditable || cls.contains("EditText") || cls.contains("AutoCompleteTextView"))) {
            return node
        }
        for (i in 0 until node.childCount) {
            findEditableNode(node.getChild(i))?.let { return it }
        }
        return null
    }

    private fun findNodeByText(node: AccessibilityNodeInfo?, query: String): AccessibilityNodeInfo? {
        if (node == null) return null
        val t = node.text?.toString().orEmpty()
        val d = node.contentDescription?.toString().orEmpty()
        if (t.contains(query, ignoreCase = true) || d.contains(query, ignoreCase = true)) return node
        for (i in 0 until node.childCount) {
            findNodeByText(node.getChild(i), query)?.let { return it }
        }
        return null
    }

    private fun buildOpenAiToolDeclarations(): JSONArray {
        val decls = buildToolDeclarations()
        val out = JSONArray()
        for (i in 0 until decls.length()) {
            val d = decls.optJSONObject(i) ?: continue
            out.put(JSONObject().apply {
                put("type", "function")
                put("function", d)
            })
        }
        return out
    }

    private fun buildToolDeclarations(): JSONArray = JSONArray().apply {
        put(JSONObject().apply {
            put("name", "get_screen_nodes")
            put("description", "Get visible UI elements with numbers and coordinates from the phone screen.")
            put("parameters", JSONObject().put("type", "object").put("properties", JSONObject()))
        })
        put(JSONObject().apply {
            put("name", "open_app")
            put("description", "Launch an Android app by package_name.")
            put("parameters", JSONObject().put("type", "object").put("properties", JSONObject().put("package_name", JSONObject().put("type", "string"))))
        })
        put(JSONObject().apply {
            put("name", "click_node_or_xy")
            put("description", "Tap a UI element by text or (x, y) screen coordinates.")
            put("parameters", JSONObject().put("type", "object").put("properties", JSONObject().apply {
                put("text", JSONObject().put("type", "string"))
                put("x", JSONObject().put("type", "number"))
                put("y", JSONObject().put("type", "number"))
            }))
        })
        put(JSONObject().apply {
            put("name", "type_text")
            put("description", "Type text into the currently focused input field.")
            put("parameters", JSONObject().put("type", "object").put("properties", JSONObject().put("text", JSONObject().put("type", "string"))))
        })
        put(JSONObject().apply {
            put("name", "scroll")
            put("description", "Scroll up or down on the current screen.")
            put("parameters", JSONObject().put("type", "object").put("properties", JSONObject().put("direction", JSONObject().put("type", "string"))))
        })
        put(JSONObject().apply {
            put("name", "global_action")
            put("description", "Perform Android global action: back, home, or recents.")
            put("parameters", JSONObject().put("type", "object").put("properties", JSONObject().put("action", JSONObject().put("type", "string"))))
        })
    }
}
