package com.example.bro.bridge

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import com.google.gson.Gson
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import okhttp3.Call
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.IOException
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit

class RemoteAgentRouter(
    private val config: BridgeConfig,
    private val wsClient: PiHubWsClient? = null,
    private val brainSync: BrainSyncManager? = null,
    private val phoneDirectAgent: PhoneDirectGeminiAgent? = null,
    private val appContext: Context? = null,
    private val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(6500, TimeUnit.MILLISECONDS)
        .readTimeout(120, TimeUnit.SECONDS)
        .callTimeout(125, TimeUnit.SECONDS)
        .build(),
    private val pcFailoverClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(3500, TimeUnit.MILLISECONDS)
        .readTimeout(90, TimeUnit.SECONDS)
        .callTimeout(95, TimeUnit.SECONDS)
        .build(),
    private val healthClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(2000, TimeUnit.MILLISECONDS)
        .readTimeout(2000, TimeUnit.MILLISECONDS)
        .build(),
    private val piExtendedClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(6500, TimeUnit.MILLISECONDS)
        .readTimeout(180, TimeUnit.SECONDS)
        .callTimeout(185, TimeUnit.SECONDS)
        .build(),
    private val gson: Gson = Gson()
) {
    private val jsonMedia = "application/json; charset=utf-8".toMediaType()
    private val inFlightCalls = ConcurrentHashMap.newKeySet<Call>()

    suspend fun checkHealth(baseUrl: String): NodeStatus = withContext(Dispatchers.IO) {
        val url = "${baseUrl.trimEnd('/')}/health"
        val req = Request.Builder().url(url).get().build()
        try {
            healthClient.newCall(req).execute().use { resp ->
                when (resp.code) {
                    200 -> NodeStatus.ONLINE
                    401, 403 -> NodeStatus.AUTH_ERROR
                    else -> NodeStatus.OFFLINE
                }
            }
        } catch (_: Exception) {
            NodeStatus.OFFLINE
        }
    }

    fun isTailscaleVpnActive(): Boolean {
        val ctx = appContext ?: return true
        return runCatching {
            val cm = ctx.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return@runCatching true
            cm.allNetworks.any { net ->
                val caps = cm.getNetworkCapabilities(net)
                caps != null && caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
            }
        }.getOrDefault(true)
    }

    private suspend fun runOfflineProviderFallback(
        message: String,
        sessionId: String,
        prefix: String = ""
    ): RouteChatResult? {
        if (phoneDirectAgent == null) return null
        if (config.llmProvider == "deepseek") {
            if (config.deepSeekApiKey.isNotBlank()) {
                val dsRes = phoneDirectAgent.runDeepSeekOffline(message, sessionId, config.deepSeekApiKey)
                if (dsRes.ok) {
                    return dsRes.copy(reply = prefix + dsRes.reply)
                }
            } else {
                val gemRes = phoneDirectAgent.run(message, sessionId)
                val note = "(DeepSeek key not set on phone — using Gemini offline) "
                return if (gemRes.ok) gemRes.copy(reply = prefix + note + gemRes.reply) else gemRes
            }
        }
        val phoneRes = phoneDirectAgent.run(message, sessionId)
        return if (phoneRes.ok) phoneRes.copy(reply = prefix + phoneRes.reply) else phoneRes
    }

    suspend fun sendChat(
        message: String,
        turnId: String,
        sessionId: String,
        routeMode: BridgeRouteMode,
        attachmentIds: List<String> = emptyList(),
        recentPhoneUiActive: Boolean = false
    ): RouteChatResult = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        if (token.isBlank()) {
            return@withContext RouteChatResult(
                ok = false,
                reply = "",
                targetAgent = if (routeMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro",
                authError = true,
                error = "PC_AGENT_TOKEN is empty. Set it in Settings."
            )
        }

        // Fast Tailscale / VPN pre-check: avoid 6.5s-10s timeout when VPN is disconnected
        if (!isTailscaleVpnActive()) {
            wsClient?.emitStep(
                LiveStepEvent(
                    jobId = turnId,
                    sessionId = sessionId,
                    device = "PHONE",
                    status = "error",
                    title = "Tailscale VPN is disconnected",
                    detail = "Routing locally to Phone Agent / Phone Gemini",
                    elapsedMs = 0L
                )
            )
            appContext?.let { ctx ->
                val det = LocalIntentRouter.tryHandleDeterministic(ctx, message)
                if (det != null && det.handled) {
                    return@withContext RouteChatResult(
                        ok = true,
                        reply = "⚠️ Tailscale VPN is disconnected. ${det.reply}",
                        targetAgent = "phone_s24"
                    )
                }
            }
            val offRes = runOfflineProviderFallback(message, sessionId, "⚠️ Tailscale VPN is disconnected. ")
            if (offRes != null) {
                return@withContext if (offRes.ok) offRes else RouteChatResult(ok = false, reply = "", targetAgent = offRes.targetAgent, error = "⚠️ Tailscale VPN is disconnected. " + (offRes.error ?: "Offline"))
            }
            return@withContext RouteChatResult(
                ok = false,
                reply = "",
                targetAgent = "phone_s24",
                error = "Tailscale VPN is disconnected."
            )
        }

        val payload = ChatPayload(
            message = message,
            turnId = turnId,
            sessionId = sessionId,
            sourceAgent = "phone_s24",
            llmProvider = config.llmProvider,
            attachmentIds = attachmentIds
        )

        val routeClass = LocalIntentRouter.classify(message, routeMode, recentPhoneUiActive)
        android.util.Log.i("BRO_SEND", "sendChat turnId=$turnId routeMode=$routeMode routeClass=$routeClass msg=${message.take(60)}")
        if (routeClass == RouteClass.PHONE_ONLY && attachmentIds.isEmpty()) {
            if (phoneDirectAgent != null) {
                wsClient?.emitStep(
                    LiveStepEvent(
                        jobId = turnId,
                        sessionId = sessionId,
                        device = "PHONE",
                        status = "running",
                        title = "Running phone-native task locally",
                        detail = "Phone-First routing (${config.llmProvider})",
                        elapsedMs = 0L
                    )
                )
                val phoneRes = if (config.llmProvider == "deepseek" && config.deepSeekApiKey.isNotBlank()) {
                    phoneDirectAgent.runDeepSeekUiAgent(message, sessionId, config.deepSeekApiKey)
                } else {
                    phoneDirectAgent.run(message, sessionId)
                }
                val needsPiHandoff = !phoneRes.ok ||
                    phoneRes.reply.contains("tonypi", ignoreCase = true) ||
                    phoneRes.reply.contains("Pi agent", ignoreCase = true) ||
                    phoneRes.reply.contains("திறன் எனக்கு இல்லை")
                wsClient?.emitStep(
                    LiveStepEvent(
                        jobId = turnId,
                        sessionId = sessionId,
                        device = "PHONE",
                        status = if (phoneRes.ok && !needsPiHandoff) "completed" else "running",
                        title = if (phoneRes.ok && !needsPiHandoff) "Phone agent completed" else "Handing off to tonypi...",
                        detail = phoneRes.reply.ifBlank { phoneRes.error.orEmpty() }.take(140),
                        elapsedMs = 0L
                    )
                )
                if (!needsPiHandoff || phoneRes.cancelled) {
                    return@withContext phoneRes
                }
            }
            // Fall forward automatically to tonypi instead of failing locally
        }

        if (routeClass == RouteClass.PC_ONLY || routeMode == BridgeRouteMode.ROUTE_PC) {
            val pcOutcome = postChat(config.pcUrl, payload, token, targetAgent = "pc_worker")
            if (pcOutcome.ok || pcOutcome.cancelled || pcOutcome.authError) {
                return@withContext pcOutcome
            }
            // Fallback to tonypi when Direct PC is unreachable / non-2xx (except 401/cancel)
            val piOutcome = postChat(config.piUrl, payload, token, targetAgent = "pi_bro")
            return@withContext piOutcome.copy(fellBackToPi = true)
        }

        // Step 1 (Primary): Attempt tonypi (6500ms connect timeout + health-gated retry)
        var piOutcome = postChat(config.piUrl, payload, token, targetAgent = "pi_bro")
        if (isTimeoutError(piOutcome)) {
            if (checkHealth(config.piUrl) == NodeStatus.ONLINE) {
                piOutcome = postChat(config.piUrl, payload, token, targetAgent = "pi_bro", httpClient = piExtendedClient)
            } else {
                piOutcome = postChat(config.piUrl, payload, token, targetAgent = "pi_bro")
            }
        }
        if (!isFailoverEligible(piOutcome)) {
            return@withContext piOutcome
        }
        // Health-gate: if Pi /health is 200 OK, avoid split-brain failover on transient latency
        if (isTimeoutError(piOutcome) && checkHealth(config.piUrl) == NodeStatus.ONLINE) {
            return@withContext piOutcome
        }

        // Step 2 (Failover): tonypi unreachable / 5xx -> probe & route directly to Windows PC (only for non-phone intents)
        if (!LocalIntentRouter.isPhoneNativeIntent(message)) {
            wsClient?.emitStep(
                LiveStepEvent(
                    jobId = turnId,
                    sessionId = sessionId,
                    device = "PC",
                    status = "running",
                    title = "Pi unreachable — failing over to Windows PC",
                    detail = "Routing directly to ${config.pcUrl}",
                    elapsedMs = 0L
                )
            )
            if (checkHealth(config.pcUrl) == NodeStatus.ONLINE) {
                wsClient?.connectPcFallback()
                wsClient?.queueDeferredLog(
                    level = "WARN",
                    component = "failover",
                    message = "Pi unreachable (${piOutcome.error ?: "offline"}); routed chat directly to PC (${config.pcUrl})",
                    sessionId = sessionId,
                    jobId = turnId
                )
                val pcPayload = payload.copy(
                    message = buildFailoverMessage(message),
                    text = buildFailoverMessage(message)
                )
                val pcOutcome = postChat(config.pcUrl, pcPayload, token, targetAgent = "pc_worker", httpClient = pcFailoverClient)
                wsClient?.emitStep(
                    LiveStepEvent(
                        jobId = turnId,
                        sessionId = sessionId,
                        device = "PC",
                        status = if (pcOutcome.ok) "completed" else "error",
                        title = "Pi unreachable — failing over to Windows PC",
                        detail = if (pcOutcome.ok) "Completed directly on Windows PC" else (pcOutcome.error ?: "PC execution failed"),
                        elapsedMs = 0L
                    )
                )
                return@withContext pcOutcome.copy(fellBackToPc = true)
            }
        }

        // Step 3 (Final Fallback): Both Pi and PC offline -> DeepSeek / PhoneDirectGeminiAgent
        if (phoneDirectAgent != null) {
            wsClient?.emitStep(
                LiveStepEvent(
                    jobId = turnId,
                    sessionId = sessionId,
                    device = "PHONE",
                    status = "running",
                    title = "Pi & PC offline — running locally (${config.llmProvider})",
                    detail = "Using cached brain/state_snapshot.json",
                    elapsedMs = 0L
                )
            )
            val phoneRes = runOfflineProviderFallback(message, sessionId) ?: phoneDirectAgent.run(message, sessionId)
            wsClient?.emitStep(
                LiveStepEvent(
                    jobId = turnId,
                    sessionId = sessionId,
                    device = "PHONE",
                    status = if (phoneRes.ok) "completed" else "error",
                    title = if (phoneRes.ok) "Phone Gemini completed" else "Phone Gemini failed",
                    detail = phoneRes.reply.ifBlank { phoneRes.error.orEmpty() }.take(140),
                    elapsedMs = 0L
                )
            )
            return@withContext phoneRes
        }

        val bothDownMsg = "Both tonypi (${config.piUrl}) and Windows PC (${config.pcUrl}) are unreachable."
        wsClient?.emitStep(
            LiveStepEvent(
                jobId = turnId,
                sessionId = sessionId,
                device = "PHONE",
                status = "error",
                title = "Pi & PC unreachable",
                detail = bothDownMsg,
                elapsedMs = 0L
            )
        )
        RouteChatResult(
            ok = false,
            reply = "",
            targetAgent = "phone_local",
            error = bothDownMsg
        )
    }

    suspend fun sendAudioChat(
        wavBytes: ByteArray,
        turnId: String,
        sessionId: String,
        routeMode: BridgeRouteMode,
        locale: String
    ): RouteChatResult = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        if (token.isBlank()) {
            return@withContext RouteChatResult(
                ok = false,
                reply = "",
                targetAgent = if (routeMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro",
                authError = true,
                error = "PC_AGENT_TOKEN is empty. Set it in Settings."
            )
        }

        val b64 = android.util.Base64.encodeToString(wavBytes, android.util.Base64.NO_WRAP)
        val jsonBody = gson.toJson(
            AudioChatPayload(
                audioB64 = b64,
                turnId = turnId,
                sessionId = sessionId,
                sourceAgent = "phone_s24",
                locale = locale
            )
        )

        if (routeMode == BridgeRouteMode.ROUTE_PC) {
            val pcOutcome = postJson(config.pcUrl, "/chat/audio", jsonBody, token, targetAgent = "pc_worker")
            if (pcOutcome.ok || pcOutcome.cancelled || pcOutcome.authError) {
                return@withContext pcOutcome
            }
            val piOutcome = postJson(config.piUrl, "/chat/audio", jsonBody, token, targetAgent = "pi_bro")
            return@withContext piOutcome.copy(fellBackToPi = true)
        }

        var piOutcome = postJson(config.piUrl, "/chat/audio", jsonBody, token, targetAgent = "pi_bro")
        if (isTimeoutError(piOutcome)) {
            piOutcome = postJson(config.piUrl, "/chat/audio", jsonBody, token, targetAgent = "pi_bro")
        }
        if (!isFailoverEligible(piOutcome)) {
            return@withContext piOutcome
        }

        wsClient?.emitStep(
            LiveStepEvent(
                jobId = turnId,
                sessionId = sessionId,
                device = "PC",
                status = "running",
                title = "Pi unreachable — failing over to Windows PC",
                detail = "Routing voice directly to ${config.pcUrl}",
                elapsedMs = 0L
            )
        )
        if (checkHealth(config.pcUrl) == NodeStatus.ONLINE) {
            wsClient?.connectPcFallback()
            wsClient?.queueDeferredLog(
                level = "WARN",
                component = "failover",
                message = "Pi unreachable (${piOutcome.error ?: "offline"}); routed audio directly to PC (${config.pcUrl})",
                sessionId = sessionId,
                jobId = turnId
            )
            val pcOutcome = postJson(config.pcUrl, "/chat/audio", jsonBody, token, targetAgent = "pc_worker", httpClient = pcFailoverClient)
            wsClient?.emitStep(
                LiveStepEvent(
                    jobId = turnId,
                    sessionId = sessionId,
                    device = "PC",
                    status = if (pcOutcome.ok) "completed" else "error",
                    title = "Pi unreachable — failing over to Windows PC",
                    detail = if (pcOutcome.ok) "Voice handled directly on Windows PC" else (pcOutcome.error ?: "PC audio failed"),
                    elapsedMs = 0L
                )
            )
            return@withContext pcOutcome.copy(fellBackToPc = true)
        }

        RouteChatResult(
            ok = false,
            reply = "",
            targetAgent = "phone_local",
            error = "Both tonypi (${config.piUrl}) and Windows PC (${config.pcUrl}) are unreachable."
        )
    }

    private fun isTimeoutError(res: RouteChatResult): Boolean {
        val err = res.error?.lowercase().orEmpty()
        return !res.ok && !res.cancelled && !res.authError &&
            (err.contains("timeout") || err.contains("timed out"))
    }

    private fun isFailoverEligible(res: RouteChatResult): Boolean =
        !res.ok && !res.cancelled && !res.authError &&
            (res.error == null || (!res.error.startsWith("HTTP 4") && !res.error.startsWith("HTTP 5")))

    private fun buildFailoverMessage(rawMessage: String): String {
        val userMd = brainSync?.getUserProfile()?.trim().orEmpty()
        val pcMd = brainSync?.getPrompt("system_pc.md", "")?.trim().orEmpty()
        val snap = brainSync?.getStateSnapshot()?.trim().orEmpty()
        if (userMd.isBlank() && pcMd.isBlank() && snap.isBlank()) return rawMessage
        val ctx = buildString {
            append("[CACHED_BRAIN_CONTEXT - Pi offline direct failover]\n")
            append("Rule: For agenda/schedule/registration questions, rely ONLY on State Snapshot plans/memories. If empty for the requested date, state it is empty—NEVER substitute Downloads or .txt files.\n")
            if (userMd.isNotBlank()) append("User Profile:\n").append(userMd.take(800)).append("\n")
            if (pcMd.isNotBlank()) append("PC Instructions:\n").append(pcMd.take(800)).append("\n")
            if (snap.isNotBlank()) append("State Snapshot:\n").append(snap.take(3000)).append("\n")
        }
        return "$ctx\nUser Request:\n$rawMessage"
    }

    private fun postChat(
        baseUrl: String,
        payload: ChatPayload,
        token: String,
        targetAgent: String,
        httpClient: OkHttpClient = client
    ): RouteChatResult = postJson(baseUrl, "/chat", gson.toJson(payload), token, targetAgent, httpClient)

    private fun postJson(
        baseUrl: String,
        path: String,
        jsonBody: String,
        token: String,
        targetAgent: String,
        httpClient: OkHttpClient = client
    ): RouteChatResult {
        val req = Request.Builder()
            .url("${baseUrl.trimEnd('/')}$path")
            .header("Authorization", "Bearer $token")
            .post(jsonBody.toRequestBody(jsonMedia))
            .build()
        android.util.Log.i("BRO_SEND", "postJson url=${baseUrl.trimEnd('/')}$path target=$targetAgent bytes=${jsonBody.length}")
        val call = httpClient.newCall(req)
        inFlightCalls.add(call)
        return try {
            call.execute().use { resp ->
                val raw = resp.body?.string().orEmpty()
                android.util.Log.i("BRO_SEND", "postJson resp code=${resp.code} target=$targetAgent len=${raw.length}")
                if (resp.code == 401 || resp.code == 403) {
                    return RouteChatResult(
                        ok = false,
                        reply = "",
                        targetAgent = targetAgent,
                        authError = true,
                        error = "Auth failed (${resp.code}) on $targetAgent"
                    )
                }
                if (!resp.isSuccessful) {
                    return RouteChatResult(
                        ok = false,
                        reply = "",
                        targetAgent = targetAgent,
                        error = "HTTP ${resp.code}: $raw"
                    )
                }
                val parsed = gson.fromJson(raw, ChatReply::class.java)
                if (parsed?.cancelled == true) {
                    return RouteChatResult(
                        ok = false,
                        reply = "",
                        targetAgent = targetAgent,
                        cancelled = true
                    )
                }
                if (parsed?.ok == false && !parsed.error.isNullOrBlank()) {
                    return RouteChatResult(
                        ok = false,
                        reply = "",
                        targetAgent = targetAgent,
                        error = parsed.error
                    )
                }
                RouteChatResult(
                    ok = true,
                    reply = parsed?.reply.orEmpty(),
                    targetAgent = parsed?.targetAgent ?: targetAgent,
                    transcript = parsed?.transcript,
                    attachments = parsed?.attachments.orEmpty(),
                    citations = parsed?.citations.orEmpty(),
                    images = parsed?.images.orEmpty()
                )
            }
        } catch (ioe: IOException) {
            if (call.isCanceled()) {
                RouteChatResult(ok = false, reply = "", targetAgent = targetAgent, cancelled = true)
            } else {
                RouteChatResult(ok = false, reply = "", targetAgent = targetAgent, error = ioe.message)
            }
        } finally {
            inFlightCalls.remove(call)
        }
    }

    suspend fun wakePcAndPoll(
        maxWaitMs: Long = 60_000L,
        pollIntervalMs: Long = 2_000L,
        onProgress: (String) -> Unit = {}
    ): Boolean {
        val token = config.pcAgentToken
        if (token.isBlank()) {
            onProgress("Missing PC_AGENT_TOKEN in Settings.")
            return false
        }
        val dispatched = withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${config.piUrl}/wake-pc")
                .header("Authorization", "Bearer $token")
                .post("{}".toRequestBody(jsonMedia))
                .build()
            val call = client.newCall(req)
            inFlightCalls.add(call)
            try {
                call.execute().use { resp ->
                    if (!resp.isSuccessful) {
                        onProgress("Wake dispatch failed (HTTP ${resp.code})")
                        false
                    } else {
                        val parsed = gson.fromJson(resp.body?.string().orEmpty(), WakePcResponse::class.java)
                        if (parsed?.ok == true) {
                            onProgress("WOL sent via Pi. Polling PC health...")
                            true
                        } else {
                            onProgress("WOL error: ${parsed?.error ?: "unknown"}")
                            false
                        }
                    }
                }
            } catch (e: Exception) {
                onProgress("Wake request error: ${e.message}")
                false
            } finally {
                inFlightCalls.remove(call)
            }
        }
        if (!dispatched) return false

        val deadline = System.currentTimeMillis() + maxWaitMs
        while (System.currentTimeMillis() < deadline) {
            if (checkHealth(config.pcUrl) == NodeStatus.ONLINE) {
                onProgress("PC is Online!")
                return true
            }
            delay(pollIntervalMs)
        }
        onProgress("PC did not come online within ${maxWaitMs / 1000}s.")
        return false
    }

    suspend fun cancelInFlight(turnId: String?, sessionId: String, routeMode: BridgeRouteMode, preferPc: Boolean = false) {
        inFlightCalls.toList().forEach { it.cancel() }
        inFlightCalls.clear()

        val tid = turnId?.trim().orEmpty()
        val token = config.pcAgentToken
        if (tid.isEmpty() || token.isBlank()) return

        val targetBase = if (preferPc || routeMode == BridgeRouteMode.ROUTE_PC) config.pcUrl else config.piUrl
        withContext(Dispatchers.IO) {
            val payload = CancelPayload(turnId = tid, sessionId = sessionId)
            val req = Request.Builder()
                .url("${targetBase.trimEnd('/')}/chat/cancel")
                .header("Authorization", "Bearer $token")
                .post(gson.toJson(payload).toRequestBody(jsonMedia))
                .build()
            runCatching { client.newCall(req).execute().close() }
        }
    }

    data class TaskStepUi(val title: String, val status: String)
    data class TaskProgressUi(
        val active: Boolean,
        val elapsedSec: Double,
        val progress: String,
        val steps: List<TaskStepUi>
    )

    suspend fun fetchProgressDetails(turnId: String, routeMode: BridgeRouteMode, preferPc: Boolean = false): TaskProgressUi? =
        withContext(Dispatchers.IO) {
            val token = config.pcAgentToken
            if (token.isBlank() || turnId.isBlank()) return@withContext null
            val primaryBase = if (preferPc || routeMode == BridgeRouteMode.ROUTE_PC) config.pcUrl else config.piUrl
            val first = fetchProgressFromBase(primaryBase, turnId, token)
            if (first != null) return@withContext first
            if (primaryBase.trimEnd('/') != config.pcUrl.trimEnd('/') && wsClient?.connected?.value == false) {
                return@withContext fetchProgressFromBase(config.pcUrl, turnId, token)
            }
            null
        }

    private fun fetchProgressFromBase(baseUrl: String, turnId: String, token: String): TaskProgressUi? {
        val req = Request.Builder()
            .url("${baseUrl.trimEnd('/')}/chat/progress?turn_id=$turnId")
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        return runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@use null
                val body = resp.body?.string().orEmpty()
                val obj = org.json.JSONObject(body)
                val arr = obj.optJSONArray("steps")
                val list = mutableListOf<TaskStepUi>()
                if (arr != null) {
                    for (i in 0 until arr.length()) {
                        val item = arr.optJSONObject(i) ?: continue
                        val title = item.optString("title", "").trim()
                        val st = item.optString("status", "running")
                        if (title.isNotBlank()) list.add(TaskStepUi(title, st))
                    }
                }
                TaskProgressUi(
                    active = obj.optBoolean("active", false),
                    elapsedSec = obj.optDouble("elapsed_sec", 0.0),
                    progress = obj.optString("progress", "").trim(),
                    steps = list
                )
            }
        }.getOrNull()
    }

    suspend fun fetchProgress(turnId: String, routeMode: BridgeRouteMode): String =
        fetchProgressDetails(turnId, routeMode)?.progress.orEmpty()

    data class AttachmentUploadResult(
        val ok: Boolean,
        val attachmentId: String = "",
        val filename: String = "",
        val mime: String = "",
        val error: String? = null
    )

    suspend fun uploadAttachment(
        filename: String,
        bytes: ByteArray,
        mimeType: String = "application/octet-stream"
    ): AttachmentUploadResult = withContext(Dispatchers.IO) {
        val token = config.pcAgentToken
        if (token.isBlank()) {
            return@withContext AttachmentUploadResult(ok = false, error = "PC_AGENT_TOKEN is empty.")
        }
        val media = runCatching { mimeType.toMediaType() }.getOrDefault("application/octet-stream".toMediaType())
        val mpBody = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart("file", filename, bytes.toRequestBody(media))
            .build()
        val url = "${config.piUrl.trimEnd('/')}/attachments/upload"
        val req = Request.Builder()
            .url(url)
            .header("Authorization", "Bearer $token")
            .post(mpBody)
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                val raw = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return@use AttachmentUploadResult(ok = false, error = "HTTP ${resp.code}: ${raw.take(160)}")
                }
                val j = org.json.JSONObject(raw)
                AttachmentUploadResult(
                    ok = j.optBoolean("ok", true),
                    attachmentId = j.optString("attachment_id", ""),
                    filename = j.optString("filename", filename),
                    mime = j.optString("mime", mimeType)
                )
            }
        }.getOrElse { exc ->
            AttachmentUploadResult(ok = false, error = exc.message ?: "Attachment upload failed")
        }
    }

    data class FileUploadResult(
        val ok: Boolean,
        val target: String,
        val path: String = "",
        val shown: Boolean = false,
        val error: String? = null
    )

    suspend fun uploadFile(
        filename: String,
        bytes: ByteArray,
        targetBaseUrl: String,
        action: String = "save",
        targetLabel: String = "target"
    ): FileUploadResult = withContext(Dispatchers.IO) {
        val primary = uploadFileSingle(filename, bytes, targetBaseUrl, action, targetLabel)
        if (primary.ok) return@withContext primary

        val isPiTarget = targetBaseUrl.trimEnd('/') == config.piUrl.trimEnd('/')
        if (isPiTarget && config.pcUrl.trimEnd('/') != targetBaseUrl.trimEnd('/') && checkHealth(config.pcUrl) == NodeStatus.ONLINE) {
            wsClient?.emitStep(
                LiveStepEvent(
                    jobId = "upload-${System.currentTimeMillis()}",
                    sessionId = config.sessionId,
                    device = "PC",
                    status = "running",
                    title = "Pi unreachable — failing over to Windows PC",
                    detail = "Uploading $filename directly to ${config.pcUrl}",
                    elapsedMs = 0L
                )
            )
            wsClient?.queueDeferredLog(
                level = "WARN",
                component = "failover",
                message = "Pi upload unreachable (${primary.error}); uploaded $filename directly to PC (${config.pcUrl})",
                sessionId = config.sessionId
            )
            return@withContext uploadFileSingle(filename, bytes, config.pcUrl, action, "PC (Pi failover)")
        }
        primary
    }

    private fun uploadFileSingle(
        filename: String,
        bytes: ByteArray,
        targetBaseUrl: String,
        action: String,
        targetLabel: String
    ): FileUploadResult {
        val token = config.pcAgentToken
        if (token.isBlank()) {
            return FileUploadResult(false, targetLabel, error = "PC_AGENT_TOKEN is empty.")
        }
        val b64 = android.util.Base64.encodeToString(bytes, android.util.Base64.NO_WRAP)
        val json = org.json.JSONObject().apply {
            put("filename", filename)
            put("content_b64", b64)
            put("action", action)
        }.toString()
        val req = Request.Builder()
            .url("${targetBaseUrl.trimEnd('/')}/files/upload")
            .header("Authorization", "Bearer $token")
            .post(json.toRequestBody(jsonMedia))
            .build()
        return try {
            client.newCall(req).execute().use { resp ->
                val raw = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return@use FileUploadResult(false, targetLabel, error = "HTTP ${resp.code}: $raw")
                }
                val obj = org.json.JSONObject(raw)
                FileUploadResult(
                    ok = obj.optBoolean("ok", false),
                    target = targetLabel,
                    path = obj.optString("path", ""),
                    shown = obj.optBoolean("shown", false),
                    error = obj.optString("error", "").ifBlank { null }
                )
            }
        } catch (e: Exception) {
            FileUploadResult(false, targetLabel, error = e.message ?: "Upload failed")
        }
    }

    suspend fun downloadAttachment(baseUrl: String, attachment: ChatAttachmentDto): ByteArray? =
        withContext(Dispatchers.IO) {
            val token = config.pcAgentToken
            if (token.isBlank() || attachment.downloadPath.isBlank()) return@withContext null
            val primaryBytes = downloadFromUrl("${baseUrl.trimEnd('/')}${attachment.downloadPath}", token)
            if (primaryBytes != null) return@withContext primaryBytes

            if (attachment.fileId.isNotBlank() && baseUrl.trimEnd('/') != config.pcUrl.trimEnd('/')) {
                return@withContext downloadFromUrl("${config.pcUrl.trimEnd('/')}/files/download/${attachment.fileId}", token)
            }
            null
        }

    private fun downloadFromUrl(url: String, token: String): ByteArray? {
        val req = Request.Builder()
            .url(url)
            .header("Authorization", "Bearer $token")
            .get()
            .build()
        return try {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@use null
                resp.body?.bytes()
            }
        } catch (_: Exception) {
            null
        }
    }
}
