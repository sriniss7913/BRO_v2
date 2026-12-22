package com.example.bro.bridge

import android.content.Context
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit

data class LiveStepEvent(
    val jobId: String,
    val sessionId: String,
    val device: String,
    val status: String,
    val title: String,
    val detail: String,
    val elapsedMs: Long
)

data class CrossDeviceLogEntry(
    val timestamp: String,
    val device: String,
    val level: String,
    val component: String,
    val message: String,
    val sessionId: String = "",
    val jobId: String = ""
)

data class SessionSummary(
    val sessionId: String,
    val title: String = "",
    val rollingSummary: String,
    val updatedAt: String,
    val category: String = ""
)

/**
 * Persistent WebSocket client to `tonypi` `/ws/phone` + `/logs` & `/sessions` HTTP helpers.
 */
class PiHubWsClient(
    private val config: BridgeConfig,
    private val appContext: Context? = null,
    private val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(150, TimeUnit.SECONDS)
        .pingInterval(120, TimeUnit.SECONDS)
        .build()
) {
    private val jsonMedia = "application/json; charset=utf-8".toMediaType()
    private val wsScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var ws: WebSocket? = null
    private var pcFallbackWs: WebSocket? = null
    @Volatile
    private var manualDisconnect = false
    @Volatile
    private var phoneUiCancelSuppressUntilMs = 0L
    private var reconnectJob: kotlinx.coroutines.Job? = null
    private var reconnectAttempts = 0

    private data class DeferredLogItem(
        val level: String,
        val component: String,
        val message: String,
        val sessionId: String,
        val jobId: String
    )
    private val deferredLogs = CopyOnWriteArrayList<DeferredLogItem>()

    private val _connected = MutableStateFlow(false)
    val connected: StateFlow<Boolean> = _connected.asStateFlow()

    private val _liveSteps = MutableStateFlow<List<LiveStepEvent>>(emptyList())
    val liveSteps: StateFlow<List<LiveStepEvent>> = _liveSteps.asStateFlow()

    private val _brainUpdatedTick = MutableStateFlow(0)
    val brainUpdatedTick: StateFlow<Int> = _brainUpdatedTick.asStateFlow()

    private val _planEvent = MutableStateFlow<JSONObject?>(null)
    val planEvent: StateFlow<JSONObject?> = _planEvent.asStateFlow()

    private val _chatCompletedEvent = MutableStateFlow<JSONObject?>(null)
    val chatCompletedEvent: StateFlow<JSONObject?> = _chatCompletedEvent.asStateFlow()

    private val _agyJobEvent = MutableStateFlow<JSONObject?>(null)
    val agyJobEvent: StateFlow<JSONObject?> = _agyJobEvent.asStateFlow()

    private val _statusSpeakEvent = MutableStateFlow<Pair<Long, String>?>(null)
    val statusSpeakEvent: StateFlow<Pair<Long, String>?> = _statusSpeakEvent.asStateFlow()

    fun connect() {
        manualDisconnect = false
        val token = config.pcAgentToken
        val piHttp = config.piUrl.trimEnd('/')
        if (token.isBlank() || piHttp.isBlank() || ws != null) return
        val wsBase = piHttp
            .replaceFirst("https://", "wss://")
            .replaceFirst("http://", "ws://")
        val req = Request.Builder()
            .url("$wsBase/ws/phone?token=$token")
            .build()

        ws = client.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                reconnectAttempts = 0
                _connected.value = true
                disconnectPcFallback()
                wsScope.launch {
                    flushDeferredLogs()
                    appContext?.let { ctx ->
                        PendingTxQueue.flush(ctx)
                        PendingDeltaQueue.flush(ctx)
                        PendingChatQueue.flush(ctx)
                        AccessibilityWatchdog.ensureAccessibilityEnabled(ctx)
                    }
                    sendSetModel(config.llmProvider)
                }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                runCatching {
                    val obj = JSONObject(text)
                    when (obj.optString("type")) {
                        "ping" -> webSocket.send("""{"type":"pong"}""")
                        "brain_updated", "sync_bundle_updated" -> _brainUpdatedTick.value += 1
                        "plan_reminder", "plan_conflict" -> _planEvent.value = obj
                        "chat_turn_completed" -> _chatCompletedEvent.value = obj
                        "agy_job_update" -> _agyJobEvent.value = obj
                        "status_speak" -> {
                            val msg = obj.optString("message", "").trim()
                            if (msg.isNotBlank()) {
                                _statusSpeakEvent.value = System.currentTimeMillis() to msg
                            }
                        }
                        "phone_action" -> {
                            val ctx = appContext
                            val action = obj.optString("action", "").trim()
                            val target = obj.optString("target", "").trim()
                            val cmd = listOf(action, target).filter { it.isNotBlank() }.joinToString(" ")
                            if (ctx != null && cmd.isNotBlank()) {
                                wsScope.launch {
                                    EdgeGlowOverlay.setActive(ctx, true, EdgeGlowOverlay.Mode.GOLD_RED)
                                    try {
                                        runCatching { LocalIntentRouter.tryHandleDeterministic(ctx, cmd) }
                                    } finally {
                                        EdgeGlowOverlay.setActive(ctx, false)
                                    }
                                }
                            }
                        }
                        "scan_files" -> {
                            val reqId = obj.optString("request_id", "")
                            val scope = obj.optString("scope", "full")
                            val bucket = obj.optString("bucket", "")
                            if (reqId.isNotBlank()) {
                                wsScope.launch {
                                    val files = runCatching { PhoneFileIndexer.scan(scope, bucket) }.getOrElse { JSONArray() }
                                    sendScanFilesResult(reqId, files)
                                }
                            }
                        }
                        "get_network_info" -> {
                            val reqId = obj.optString("request_id", "")
                            val ctx = appContext
                            if (ctx != null && reqId.isNotBlank()) {
                                wsScope.launch {
                                    val info = runCatching { PhoneNetworkInspector.inspect(ctx) }.getOrElse { JSONObject() }
                                    val reply = JSONObject().apply {
                                        put("type", "network_info_result")
                                        put("request_id", reqId)
                                        put("data", info)
                                    }
                                    webSocket.send(reply.toString())
                                }
                            }
                        }
                        "reminder_scheduled" -> {
                            val ctx = appContext
                            if (ctx != null) {
                                ReminderAlarmScheduler.scheduleExact(
                                    context = ctx,
                                    reminderId = obj.optString("reminder_id", ""),
                                    title = obj.optString("title", "B.R.O. Reminder"),
                                    triggerEpochMs = obj.optLong("trigger_epoch_ms", 0L),
                                    sessionId = obj.optString("session_id", config.sessionId)
                                )
                            }
                        }
                        "reminder_alert", "watch_job_alert" -> {
                            val ctx = appContext
                            if (ctx != null) {
                                val title = obj.optString("title", "B.R.O. Alert")
                                val msg = obj.optString("message", "")
                                val display = if (msg.isNotBlank()) "$title: $msg" else title
                                ReminderAlarmScheduler.fireOnce(
                                    context = ctx,
                                    reminderId = obj.optString("reminder_id", obj.optString("job_id", "alert-${System.currentTimeMillis()}")),
                                    title = display,
                                    sessionId = obj.optString("session_id", config.sessionId)
                                )
                            }
                        }
                        "phone_step" -> {
                            val ctx = appContext
                            val reqId = obj.optString("request_id", "")
                            val action = obj.optString("action", "")
                            val params = obj.optJSONObject("params") ?: JSONObject()
                            val sid = obj.optString("session_id", config.sessionId)
                            if (ctx != null && reqId.isNotBlank()) {
                                wsScope.launch {
                                    val ack = JSONObject().apply {
                                        put("type", "phone_step_ack")
                                        put("request_id", reqId)
                                    }
                                    runCatching {
                                        val cmd = listOf(action, params.optString("contact", params.optString("target", params.optString("query", ""))))
                                            .filter { it.isNotBlank() }
                                            .joinToString(" ")
                                        val det = LocalIntentRouter.tryHandleDeterministic(ctx, cmd)
                                        if (det != null && det.handled) {
                                            ack.put("status", "ok")
                                            ack.put("data", det.reply)
                                        } else {
                                            val bSync = BrainSyncManager(ctx, config)
                                            val agent = PhoneDirectGeminiAgent(ctx, bSync, null)
                                            val priorCtx = params.optString("prior_context", "")
                                            val prompt = "Execute this phone_s24 task end-to-end: action=$action params=$params"
                                            val res = if (config.llmProvider == "deepseek" && config.deepSeekApiKey.isNotBlank()) {
                                                agent.runDeepSeekUiAgent(prompt, sid, config.deepSeekApiKey, priorContext = priorCtx)
                                            } else {
                                                agent.run(prompt, sid)
                                            }
                                            val tel = agent.lastUiTelemetry
                                            ack.put("status", if (res.ok) "ok" else "error")
                                            ack.put("completed", tel.completed)
                                            ack.put("last_package", tel.lastPackage)
                                            ack.put("last_node_count", tel.lastNodeCount)
                                            ack.put("needs_vision_fallback", tel.needsVisionFallback)
                                            ack.put("failed_action", tel.failedAction)
                                            ack.put("data", res.reply.ifBlank { res.error ?: "" })
                                            if (!res.ok) ack.put("error_code", "phone_step_failed")
                                        }
                                    }.onFailure { exc ->
                                        ack.put("status", "error")
                                        ack.put("error_code", "phone_step_exception")
                                        ack.put("data", exc.message ?: "error")
                                    }
                                    webSocket.send(ack.toString())
                                }
                            }
                        }
                        "step_event" -> {
                            val label = obj.optString("label", "").ifBlank { obj.optString("title", "") }
                            val ev = LiveStepEvent(
                                jobId = obj.optString("job_id", ""),
                                sessionId = obj.optString("session_id", ""),
                                device = obj.optString("device", "PI").uppercase(),
                                status = obj.optString("status", "running"),
                                title = label,
                                detail = obj.optString("detail", ""),
                                elapsedMs = obj.optLong("elapsed_ms", 0L)
                            )
                            val updated = (_liveSteps.value + ev).takeLast(30)
                            _liveSteps.value = updated
                            appContext?.let { ctx ->
                                if (ev.device.contains("PHONE") || ev.title.contains("S24", ignoreCase = true) || ev.title.contains("screen", ignoreCase = true)) {
                                    val isRunning = ev.status.equals("running", ignoreCase = true)
                                    val suppressed = isRunning && System.currentTimeMillis() < phoneUiCancelSuppressUntilMs
                                    if (!suppressed) {
                                        EdgeGlowOverlay.setActive(ctx, isRunning, EdgeGlowOverlay.Mode.BLUE)
                                    }
                                }
                            }
                        }
                    }
                }
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                _connected.value = false
                ws = null
                scheduleReconnect()
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                _connected.value = false
                ws = null
                scheduleReconnect()
            }
        })
    }

    private fun scheduleReconnect() {
        if (manualDisconnect || reconnectJob?.isActive == true) return
        val delayMs = (5_000L shl reconnectAttempts.coerceAtMost(5)).coerceAtMost(120_000L)
        reconnectAttempts++
        reconnectJob = wsScope.launch {
            kotlinx.coroutines.delay(delayMs)
            if (!manualDisconnect && ws == null) {
                connect()
            }
        }
    }

    fun disconnect() {
        manualDisconnect = true
        reconnectAttempts = 0
        reconnectJob?.cancel()
        reconnectJob = null
        runCatching { ws?.close(1000, "closed") }
        ws = null
        _connected.value = false
        disconnectPcFallback()
    }

    fun emitStep(ev: LiveStepEvent) {
        val current = _liveSteps.value.toMutableList()
        val existingIdx = current.indexOfFirst {
            it.jobId == ev.jobId && it.title == ev.title && it.device == ev.device
        }
        if (existingIdx >= 0) {
            current[existingIdx] = ev
        } else {
            current.add(ev)
        }
        _liveSteps.value = current.takeLast(30)
    }

    fun sendScanFilesResult(requestId: String, files: JSONArray) {
        val payload = JSONObject().apply {
            put("type", "scan_files_result")
            put("request_id", requestId)
            put("files", files)
        }
        ws?.send(payload.toString())
    }

    fun sendSetModel(provider: String) {
        val norm = provider.trim().lowercase().ifBlank { "gemini" }
        val payload = JSONObject().apply {
            put("type", "set_model")
            put("llm_provider", norm)
            if (config.nvidiaApiKey.isNotBlank()) put("nvidia_api_key", config.nvidiaApiKey)
            if (config.nvidiaModel.isNotBlank()) put("nvidia_model", config.nvidiaModel)
        }
        ws?.send(payload.toString())
        wsScope.launch {
            val piHttp = config.piUrl.trimEnd('/')
            val tok = config.pcAgentToken
            if (piHttp.isNotBlank() && tok.isNotBlank()) {
                val body = JSONObject().apply {
                    put("llm_provider", norm)
                    if (config.nvidiaApiKey.isNotBlank()) put("nvidia_api_key", config.nvidiaApiKey)
                    if (config.nvidiaModel.isNotBlank()) put("nvidia_model", config.nvidiaModel)
                }
                val req = Request.Builder()
                    .url("$piHttp/config/model")
                    .header("Authorization", "Bearer $tok")
                    .post(body.toString().toRequestBody(jsonMedia))
                    .build()
                runCatching { client.newCall(req).execute().close() }
            }
        }
    }

    fun connectPcFallback() {
        val token = config.pcAgentToken
        val pcHttp = config.pcUrl.trimEnd('/')
        if (token.isBlank() || pcHttp.isBlank() || _connected.value || pcFallbackWs != null) return
        val wsBase = pcHttp
            .replaceFirst("https://", "wss://")
            .replaceFirst("http://", "ws://")
        val req = Request.Builder()
            .url("$wsBase/live/ws")
            .header("Authorization", "Bearer $token")
            .build()
        pcFallbackWs = client.newWebSocket(req, object : WebSocketListener() {
            override fun onMessage(webSocket: WebSocket, text: String) {
                runCatching {
                    val obj = JSONObject(text)
                    val type = obj.optString("type", "")
                    if (type == "step_event" || type == "progress") {
                        emitStep(
                            LiveStepEvent(
                                jobId = obj.optString("job_id", obj.optString("turn_id", "pc-direct")),
                                sessionId = obj.optString("session_id", config.sessionId),
                                device = "PC",
                                status = obj.optString("status", "running"),
                                title = obj.optString("title", obj.optString("progress", "Executing on PC")),
                                detail = obj.optString("detail", ""),
                                elapsedMs = obj.optLong("elapsed_ms", 0L)
                            )
                        )
                    }
                }
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                pcFallbackWs = null
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                pcFallbackWs = null
            }
        })
    }

    fun disconnectPcFallback() {
        runCatching { pcFallbackWs?.close(1000, "closed") }
        pcFallbackWs = null
    }

    fun queueDeferredLog(
        level: String,
        component: String,
        message: String,
        sessionId: String = "",
        jobId: String = ""
    ) {
        if (deferredLogs.size >= 50) deferredLogs.removeAt(0)
        deferredLogs.add(DeferredLogItem(level, component, message, sessionId, jobId))
    }

    suspend fun flushDeferredLogs() {
        if (deferredLogs.isEmpty()) return
        val pending = deferredLogs.toList()
        for (item in pending) {
            val ok = runCatching {
                postLog(item.level, item.component, item.message, item.sessionId, item.jobId)
            }.getOrDefault(false)
            if (ok) deferredLogs.remove(item) else break
        }
    }

    fun clearSteps() {
        _liveSteps.value = emptyList()
        appContext?.let { EdgeGlowOverlay.setActive(it, false) }
    }

    fun cancelPhoneUiAutomation(sessionId: String = config.sessionId) {
        phoneUiCancelSuppressUntilMs = System.currentTimeMillis() + 8_000L
        appContext?.let { EdgeGlowOverlay.setActive(it, false) }
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return
        wsScope.launch {
            runCatching {
                val body = JSONObject()
                    .put("session_id", sessionId)
                    .put("scope", "phone_ui")
                val req = Request.Builder()
                    .url("$baseUrl/chat/cancel")
                    .header("Authorization", "Bearer $token")
                    .post(body.toString().toRequestBody(jsonMedia))
                    .build()
                client.newCall(req).execute().use { }
            }
        }
    }

    fun clearPlanEvent() {
        _planEvent.value = null
    }

    fun sendApproval(jobId: String, approved: Boolean) {
        val payload = JSONObject().apply {
            put("type", "approval_response")
            put("job_id", jobId)
            put("approved", approved)
        }
        ws?.send(payload.toString())
    }

    suspend fun postLog(
        level: String,
        component: String,
        message: String,
        sessionId: String = "",
        jobId: String = ""
    ): Boolean = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return@withContext false
        val body = JSONObject().apply {
            put("device", "phone")
            put("level", level)
            put("component", component)
            put("message", message.take(1000))
            put("session_id", sessionId)
            put("job_id", jobId)
        }
        val req = Request.Builder()
            .url("$baseUrl/logs")
            .header("Authorization", "Bearer $token")
            .post(body.toString().toRequestBody(jsonMedia))
            .build()
        runCatching {
            client.newCall(req).execute().use { it.isSuccessful }
        }.getOrDefault(false)
    }

    suspend fun fetchLogs(
        device: String = "",
        level: String = "",
        limit: Int = 80
    ): List<CrossDeviceLogEntry> = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return@withContext emptyList()
        val devParam = if (device == "All") "" else device.lowercase()
        val lvlParam = if (level == "ALL") "" else level.uppercase()
        val req = Request.Builder()
            .url("$baseUrl/logs?device=$devParam&level=$lvlParam&limit=$limit")
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@withContext emptyList()
                val arr = JSONObject(resp.body?.string().orEmpty()).optJSONArray("logs") ?: JSONArray()
                buildList {
                    for (i in 0 until arr.length()) {
                        val o = arr.optJSONObject(i) ?: continue
                        add(
                            CrossDeviceLogEntry(
                                timestamp = o.optString("timestamp", ""),
                                device = o.optString("device", ""),
                                level = o.optString("level", "INFO"),
                                component = o.optString("component", ""),
                                message = o.optString("message", ""),
                                sessionId = o.optString("session_id", ""),
                                jobId = o.optString("job_id", "")
                            )
                        )
                    }
                }
            }
        }.getOrDefault(emptyList())
    }

    suspend fun fetchSessions(): List<SessionSummary> = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return@withContext emptyList()
        val req = Request.Builder()
            .url("$baseUrl/sessions")
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@withContext emptyList()
                val arr = JSONObject(resp.body?.string().orEmpty()).optJSONArray("sessions") ?: JSONArray()
                buildList {
                    for (i in 0 until arr.length()) {
                        val o = arr.optJSONObject(i) ?: continue
                        add(
                            SessionSummary(
                                sessionId = o.optString("session_id", ""),
                                title = o.optString("title", ""),
                                rollingSummary = o.optString("rolling_summary", ""),
                                updatedAt = o.optString("updated_at", ""),
                                category = o.optString("category", "")
                            )
                        )
                    }
                }
            }
        }.getOrDefault(emptyList())
    }

    suspend fun deleteSession(sessionId: String): Boolean = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank() || sessionId.isBlank()) return@withContext false
        val req = Request.Builder()
            .url("$baseUrl/sessions/${android.net.Uri.encode(sessionId)}")
            .header("Authorization", "Bearer $token")
            .delete()
            .build()
        runCatching {
            client.newCall(req).execute().use { it.isSuccessful }
        }.getOrDefault(false)
    }

    suspend fun renameSession(sessionId: String, title: String, category: String = ""): Boolean = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank() || sessionId.isBlank() || title.isBlank()) return@withContext false
        val body = JSONObject().put("title", title.trim())
        if (category.isNotBlank()) body.put("category", category.trim())
        val req = Request.Builder()
            .url("$baseUrl/sessions/${android.net.Uri.encode(sessionId)}/rename")
            .header("Authorization", "Bearer $token")
            .post(body.toString().toRequestBody(jsonMedia))
            .build()
        runCatching {
            client.newCall(req).execute().use { it.isSuccessful }
        }.getOrDefault(false)
    }

    suspend fun fetchBatches(limit: Int = 5): List<BatchJobInfo> = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return@withContext emptyList()
        val req = Request.Builder()
            .url("$baseUrl/batches?limit=$limit")
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@withContext emptyList()
                val arr = JSONObject(resp.body?.string().orEmpty()).optJSONArray("batches") ?: JSONArray()
                buildList {
                    for (i in 0 until arr.length()) {
                        val o = arr.optJSONObject(i) ?: continue
                        val itemsArr = o.optJSONArray("items") ?: JSONArray()
                        val itemsList = buildList {
                            for (j in 0 until itemsArr.length()) {
                                val it = itemsArr.optJSONObject(j) ?: continue
                                add(
                                    BatchItemInfo(
                                        seq = it.optInt("seq", j + 1),
                                        title = it.optString("title", ""),
                                        status = it.optString("status", "pending"),
                                        error = it.optString("error", "")
                                    )
                                )
                            }
                        }
                        add(
                            BatchJobInfo(
                                batchId = o.optString("batch_id", ""),
                                title = o.optString("title", "Batch Job"),
                                status = o.optString("status", "running"),
                                totalItems = o.optInt("total_items", 0),
                                doneItems = o.optInt("done_items", 0),
                                failedItems = o.optInt("failed_items", 0),
                                summary = o.optString("summary", ""),
                                items = itemsList
                            )
                        )
                    }
                }
            }
        }.getOrDefault(emptyList())
    }

    suspend fun stopBatch(batchId: String): Boolean = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank() || batchId.isBlank()) return@withContext false
        val req = Request.Builder()
            .url("$baseUrl/batches/${android.net.Uri.encode(batchId)}/stop")
            .header("Authorization", "Bearer $token")
            .post("{}".toRequestBody(jsonMedia))
            .build()
        runCatching {
            client.newCall(req).execute().use { it.isSuccessful }
        }.getOrDefault(false)
    }

    suspend fun fetchHealthSnapshot(): PiHealthSnapshot = withContext(Dispatchers.IO) {
        val baseUrl = config.piUrl.trimEnd('/')
        if (baseUrl.isBlank()) return@withContext PiHealthSnapshot()
        val req = Request.Builder().url("$baseUrl/health").get().build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@withContext PiHealthSnapshot()
                val o = JSONObject(resp.body?.string().orEmpty())
                val wsObj = o.optJSONObject("ws_connected")
                val pcOnline = (wsObj?.optInt("pc", 0) ?: 0) > 0 ||
                    o.optString("pc_state", "").equals("ONLINE", ignoreCase = true)
                val lapOnline = (wsObj?.optInt("laptop", 0) ?: 0) > 0
                PiHealthSnapshot(
                    piOnline = o.optString("status") == "ok",
                    pcOnline = pcOnline,
                    lapOnline = lapOnline,
                    activeProvider = o.optString("active_provider", "gemini"),
                    activeModel = o.optString("active_model", o.optString("model", ""))
                )
            }
        }.getOrDefault(PiHealthSnapshot())
    }

    suspend fun fetchTodayGlance(): TodayGlanceData = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return@withContext TodayGlanceData()
        val req = Request.Builder()
            .url("$baseUrl/today-glance")
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@use TodayGlanceData()
                val o = JSONObject(resp.body?.string().orEmpty())
                TodayGlanceData(
                    agendaCount = o.optInt("agenda_count", 0),
                    nextEvent = o.optString("next_event", ""),
                    spendTodayInr = o.optDouble("spend_today_inr", 0.0),
                    steps = o.optInt("steps", 0),
                    sleepMinutes = o.optInt("sleep_minutes", 0),
                    filesIndexed = o.optInt("files_indexed", 0)
                )
            }
        }.getOrDefault(TodayGlanceData())
    }

    suspend fun switchModelProvider(provider: String): Boolean = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return@withContext false
        val req = Request.Builder()
            .url("$baseUrl/config/model")
            .header("Authorization", "Bearer $token")
            .post(JSONObject().put("llm_provider", provider).toString().toRequestBody(jsonMedia))
            .build()
        runCatching {
            client.newCall(req).execute().use { it.isSuccessful }
        }.getOrDefault(false)
    }

    suspend fun fetchFinanceSummary(month: String = ""): JSONObject? = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return@withContext null
        val q = if (month.isNotBlank()) "?month=$month" else ""
        val req = Request.Builder()
            .url("$baseUrl/finance/summary$q")
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@use null
                JSONObject(resp.body?.string().orEmpty())
            }
        }.getOrNull()
    }

    suspend fun fetchAgyProjects(): List<Pair<String, String>> = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) return@withContext emptyList()
        val req = Request.Builder()
            .url("$baseUrl/agy/projects")
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@use emptyList()
                val obj = JSONObject(resp.body?.string().orEmpty())
                val arr = obj.optJSONArray("projects") ?: return@use emptyList()
                val out = mutableListOf<Pair<String, String>>()
                for (i in 0 until arr.length()) {
                    val item = arr.optJSONObject(i) ?: continue
                    val name = item.optString("name", "").trim()
                    val path = item.optString("path", "").trim()
                    if (name.isNotEmpty() && path.isNotEmpty()) out.add(name to path)
                }
                out
            }
        }.getOrDefault(emptyList())
    }

    suspend fun startAgyJob(
        projectName: String,
        repoPath: String,
        prompt: String,
        sessionId: String = "default"
    ): JSONObject = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) {
            return@withContext JSONObject().put("ok", false).put("error", "Pi URL/token not configured")
        }
        val bodyJson = JSONObject()
            .put("project_name", projectName)
            .put("repo_path", repoPath)
            .put("prompt", prompt)
            .put("session_id", sessionId)
        val req = Request.Builder()
            .url("$baseUrl/agy/start")
            .header("Authorization", "Bearer $token")
            .post(bodyJson.toString().toRequestBody(jsonMedia))
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                val raw = resp.body?.string().orEmpty()
                if (raw.isNotBlank()) JSONObject(raw)
                else JSONObject().put("ok", resp.isSuccessful)
            }
        }.getOrElse { JSONObject().put("ok", false).put("error", it.message ?: "Request failed") }
    }

    suspend fun stopAgyJob(jobId: String): JSONObject = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        val baseUrl = config.piUrl.trimEnd('/')
        if (token.isBlank() || baseUrl.isBlank()) {
            return@withContext JSONObject().put("ok", false).put("error", "Pi URL/token not configured")
        }
        val req = Request.Builder()
            .url("$baseUrl/agy/stop/${android.net.Uri.encode(jobId)}")
            .header("Authorization", "Bearer $token")
            .post("{}".toRequestBody(jsonMedia))
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                val raw = resp.body?.string().orEmpty()
                if (raw.isNotBlank()) JSONObject(raw) else JSONObject().put("ok", resp.isSuccessful)
            }
        }.getOrElse { JSONObject().put("ok", false).put("error", it.message ?: "Request failed") }
    }
}
