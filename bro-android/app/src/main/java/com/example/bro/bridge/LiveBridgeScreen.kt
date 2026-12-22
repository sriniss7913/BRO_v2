package com.example.bro.bridge

import android.Manifest
import android.content.pm.PackageManager
import android.graphics.BitmapFactory
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.animateContentSize
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.animation.fadeIn
import androidx.compose.animation.slideInVertically
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.Close
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Slider
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import java.io.File
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import com.example.bro.ui.theme.JarvisCyan
import com.example.bro.ui.theme.JarvisGreen
import com.example.bro.ui.theme.JarvisRed
import com.example.bro.ui.theme.JarvisTextPrimary
import com.example.bro.ui.theme.JarvisTextSecondary
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.util.UUID

object SharedAttachmentBus {
    val pendingShare = kotlinx.coroutines.flow.MutableStateFlow<Pair<android.net.Uri?, String?>?>(null)
}

private data class AttachedFileUi(
    val name: String,
    val bytes: ByteArray,
    val mimeType: String = "application/octet-stream"
)

@Composable
fun LiveBridgeScreen(
    config: BridgeConfig,
    wsClient: PiHubWsClient? = null,
    brainSync: BrainSyncManager? = null,
    wsLiveSteps: List<LiveStepEvent> = emptyList(),
    onApproveJob: (String) -> Unit = {},
    onRejectJob: (String) -> Unit = {},
    phoneTaskRunning: Boolean = false,
    phoneTaskReply: Pair<Long, String>? = null,
    onTriggerPhoneTask: (String) -> Unit = {},
    onCancelPhoneTask: () -> Unit = {},
    modifier: Modifier = Modifier
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val lifecycleOwner = LocalLifecycleOwner.current
    val listState = rememberLazyListState()

    val db = remember { BridgeDatabase.get(context) }
    val syncRepo = remember { TurnSyncRepository(db.turnDao(), config) }
    val piSsh = remember { PiSshClient(config) }
    val geminiLiveClient = remember { GeminiLiveWsClient() }
    val speech = remember { LocalSpeechController(context) }
    val whisperClient = remember { LocalWhisperClient(context) }
    val phoneDirectAgent = remember(brainSync) {
        brainSync?.let { PhoneDirectGeminiAgent(context.applicationContext, it, speech) }
    }
    val router = remember(wsClient, brainSync, phoneDirectAgent) {
        RemoteAgentRouter(config, wsClient = wsClient, brainSync = brainSync, phoneDirectAgent = phoneDirectAgent, appContext = context.applicationContext)
    }
    val actionExecutor = remember { Phase1ConfirmOnlyExecutor(syncRepo) }
    val latestReminder by ReminderAlarmScheduler.latestReminder.collectAsState()

    val isListeningRaw by speech.isListening.collectAsState()
    val whisperListening by whisperClient.isListening.collectAsState()
    val isListening = isListeningRaw || whisperListening
    val isSpeaking by speech.isSpeaking.collectAsState()
    val geminiLiveConnected by geminiLiveClient.isConnected.collectAsState()
    val geminiLiveSpeaking by geminiLiveClient.isModelSpeaking.collectAsState()
    val broLiveConnected by BroLiveService.isConnected.collectAsState()
    val broLiveSpeaking by BroLiveService.isModelSpeaking.collectAsState()
    val broLiveEnabled by BroLiveService.isRunning.collectAsState()
    val broWakeListening by BroLiveService.isWakeListening.collectAsState()
    val broLiveStatus by BroLiveService.statusText.collectAsState()
    val partialText by speech.partialText.collectAsState()
    val missingLang by speech.missingLanguage.collectAsState()
    val speechErr by speech.speechError.collectAsState()
    val ttsFinishedTick by speech.ttsFinishedTick.collectAsState()
    val sttNoMatchTick by speech.sttNoMatchTick.collectAsState()

    var routeMode by remember { mutableStateOf(config.routeMode) }
    var ttsLocale by remember { mutableStateOf(config.ttsLocale) }
    var liveConvEnabled by remember { mutableStateOf(config.liveConversationLoop) }
    var vadModeEnabled by remember { mutableStateOf(false) }
    var whisperModeEnabled by remember { mutableStateOf(false) }
    var geminiLiveEnabled by remember { mutableStateOf(false) }
    var liveSessionActive by remember { mutableStateOf(false) }
    var piStatus by remember { mutableStateOf(NodeStatus.UNKNOWN) }
    var pcStatus by remember { mutableStateOf(NodeStatus.UNKNOWN) }
    var inputBox by remember { mutableStateOf("") }
    var lastReply by remember { mutableStateOf("") }
    var statusBanner by remember { mutableStateOf<String?>(null) }
    var activeJob by remember { mutableStateOf<Job?>(null) }
    var activeTurnId by remember { mutableStateOf<String?>(null) }
    var isBusy by remember { mutableStateOf(false) }
    var activeElapsedSec by remember { mutableStateOf(0) }
    var activeTaskSteps by remember { mutableStateOf<List<RemoteAgentRouter.TaskStepUi>>(emptyList()) }
    var activeTaskTarget by remember { mutableStateOf("pi_bro") }
    val attachedFiles = remember { mutableStateListOf<AttachedFileUi>() }
    var pendingPhotoPrompt by remember { mutableStateOf<String?>(null) }
    var pendingAdbFallback by remember { mutableStateOf<String?>(null) }
    var showPiSshDialog by remember { mutableStateOf(false) }
    var showWakeWordDialog by remember { mutableStateOf(false) }
    var wakeWordEnabled by remember { mutableStateOf(config.wakeWordEnabled) }
    var wakeWordPhrase by remember { mutableStateOf(config.wakeWordPhrase) }
    var wakeVoiceMatchEnabled by remember { mutableStateOf(config.wakeWordVoiceMatchEnabled) }
    var hasEnrolledVoiceprint by remember { mutableStateOf(config.wakeWordVoiceprint.isNotBlank()) }
    var showControlsPanel by remember { mutableStateOf(false) }
    var showAudioTuningDialog by remember { mutableStateOf(false) }
    var vadSensitivityFactor by remember { mutableStateOf(config.vadSensitivityFactor) }
    var vadManualFloorEnabled by remember { mutableStateOf(config.vadManualFloorEnabled) }
    var vadManualFloorRms by remember { mutableStateOf(config.vadManualFloorRms) }
    var speechSilenceMs by remember { mutableStateOf(config.speechSilenceCutoffMs) }
    var bargeInFactor by remember { mutableStateOf(config.bargeInSensitivityFactor) }
    val ambientRms by speech.ambientNoiseRms.collectAsState()
    val activeSpeechThr by speech.activeSpeechThreshold.collectAsState()
    val turnCitations = remember { mutableStateMapOf<String, Pair<List<CitationItem>, List<ImagePreviewItem>>>() }

    LaunchedEffect(vadSensitivityFactor, vadManualFloorEnabled, vadManualFloorRms, speechSilenceMs, bargeInFactor) {
        speech.updateAudioTuning(
            sensitivityFactor = vadSensitivityFactor,
            manualFloorEnabled = vadManualFloorEnabled,
            manualFloorRms = vadManualFloorRms,
            silenceCutoffMs = speechSilenceMs,
            bargeFactor = bargeInFactor
        )
    }
    var piSshBusy by remember { mutableStateOf(false) }
    var piSshOutput by remember { mutableStateOf("Tap Status, Restart Pi, or Logs to connect to ${config.piSshUser}@${config.piSshHost}.") }
    val turns = remember { mutableStateListOf<TurnEntity>() }
    val statusSpeakEvent by (wsClient?.statusSpeakEvent ?: remember { kotlinx.coroutines.flow.MutableStateFlow<Pair<Long, String>?>(null) }).collectAsState()
    LaunchedEffect(statusSpeakEvent) {
        val msg = statusSpeakEvent?.second?.trim().orEmpty()
        if ((isBusy || phoneTaskRunning) && msg.isNotBlank()) {
            speech.speak(msg)
        }
    }
    LaunchedEffect(isBusy, phoneTaskRunning) {
        if (!isBusy && !phoneTaskRunning) {
            EdgeGlowOverlay.setActive(context, false)
        }
    }
    val chatCompletedEvent by (wsClient?.chatCompletedEvent ?: remember { kotlinx.coroutines.flow.MutableStateFlow<org.json.JSONObject?>(null) }).collectAsState()
    LaunchedEffect(chatCompletedEvent) {
        val ev = chatCompletedEvent ?: return@LaunchedEffect
        val tid = ev.optString("turn_id", "").trim()
        val reply = ev.optString("reply", "").trim()
        val sid = ev.optString("session_id", "").trim()
        if (tid.isBlank() || reply.isBlank()) return@LaunchedEffect
        if (sid.isNotBlank() && sid != config.sessionId) return@LaunchedEffect
        val replyTurnId = "$tid-reply"
        if (activeTurnId == tid && isBusy) return@LaunchedEffect
        if (turns.none { it.turnId == replyTurnId }) {
            val replyEntity = syncRepo.recordTurn(
                turnId = replyTurnId,
                sessionId = config.sessionId,
                sourceAgent = "pi_bro",
                targetAgent = "phone_s24",
                role = "assistant",
                text = reply,
                syncedToPi = 1
            )
            turns.add(replyEntity)
            statusBanner = null
            speech.speak(reply)
        }
    }

    LaunchedEffect(latestReminder) {
        val rem = latestReminder ?: return@LaunchedEffect
        val msg = "⏰ Reminder: ${rem.title}"
        val alreadyShown = turns.any { it.turnId == rem.reminderId }
        if (!alreadyShown) {
            turns.add(
                syncRepo.recordTurn(
                    turnId = rem.reminderId,
                    sessionId = config.sessionId,
                    sourceAgent = "pi_bro",
                    targetAgent = "phone_s24",
                    role = "assistant",
                    text = msg,
                    syncedToPi = 0
                )
            )
            speech.speak("Reminder: ${rem.title}")
        }
    }

    fun refreshHealthAndContext() {
        scope.launch {
            piStatus = NodeStatus.CHECKING
            pcStatus = NodeStatus.CHECKING
            piStatus = router.checkHealth(config.piUrl)
            pcStatus = router.checkHealth(config.pcUrl)
            syncRepo.flushPendingTurns(config.sessionId)
            val recent = syncRepo.fetchRecentContext(config.sessionId, limit = 60)
            if (recent.isNotEmpty()) {
                turns.clear()
                turns.addAll(recent)
            }
        }
    }

    LaunchedEffect(Unit) {
        speech.applyLocale(ttsLocale)
        turns.addAll(syncRepo.loadLocalTurns(config.sessionId, limit = 60))
        refreshHealthAndContext()
    }

    DisposableEffect(broLiveEnabled) {
        val win = (context as? android.app.Activity)?.window
        if (broLiveEnabled) {
            win?.addFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            win?.clearFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
        onDispose {
            win?.clearFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }

    DisposableEffect(lifecycleOwner) {
        val obs = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME) {
                scope.launch {
                    val local = syncRepo.loadLocalTurns(config.sessionId, limit = 60)
                    for (ent in local) {
                        if (turns.none { it.turnId == ent.turnId }) {
                            turns.add(ent)
                        }
                    }
                }
            } else if (event == Lifecycle.Event.ON_PAUSE) {
                liveSessionActive = false
                if (geminiLiveEnabled) {
                    geminiLiveClient.stop()
                    geminiLiveEnabled = false
                }
                speech.stopVadLoop()
                speech.stopSpeaking()
                speech.cancelListening()
            }
        }
        lifecycleOwner.lifecycle.addObserver(obs)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(obs)
            geminiLiveClient.stop()
            speech.destroy()
        }
    }

    LaunchedEffect(phoneTaskReply) {
        val replyPair = phoneTaskReply ?: return@LaunchedEffect
        val replyText = replyPair.second.trim()
        if (replyText.isNotEmpty()) {
            val tId = UUID.randomUUID().toString()
            turns.add(
                syncRepo.recordTurn(
                    turnId = tId,
                    sessionId = config.sessionId,
                    sourceAgent = "phone_s24",
                    targetAgent = "phone_s24",
                    role = "assistant",
                    text = replyText,
                    syncedToPi = 0
                )
            )
            syncRepo.flushPendingTurns(config.sessionId)
            statusBanner = replyText
            speech.speak(replyText)
        }
    }

    LaunchedEffect(turns.size) {
        if (turns.isNotEmpty()) {
            listState.animateScrollToItem(turns.size - 1)
        }
    }

    LaunchedEffect(broLiveStatus) {
        broLiveStatus?.let { statusBanner = it }
    }

    LaunchedEffect(isBusy, phoneTaskRunning, wsLiveSteps) {
        val hasApproval = wsLiveSteps.any { it.status == "awaiting_approval" }
        if (!isBusy && !phoneTaskRunning && !hasApproval && wsLiveSteps.isNotEmpty()) {
            wsClient?.clearSteps()
        }
    }

    LaunchedEffect(Unit) {
        BroLiveService.transcripts.collect { ent ->
            if (turns.none { it.turnId == ent.turnId }) {
                turns.add(ent)
            }
        }
    }

    LaunchedEffect(Unit) {
        BroLiveService.switchToDefaultEvents.collect {
            speech.speak("Switched to default mode")
        }
    }

    fun exitBroLiveMode(speakConfirm: Boolean) {
        BroLiveService.stop(context)
        statusBanner = "Switched to Default Mode (TTS + Flash-Lite)."
        if (speakConfirm) {
            speech.speak("Switched to default mode")
        }
    }

    fun enterBroLiveMode() {
        val hasMic = ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        if (!hasMic) {
            statusBanner = "Microphone permission is required for B.R.O. Live."
            return
        }
        if (geminiLiveEnabled) {
            geminiLiveClient.stop()
            geminiLiveEnabled = false
            speech.setCommunicationAudioMode(false)
        }
        liveSessionActive = false
        speech.stopVadLoop()
        speech.cancelListening()
        speech.stopSpeaking()
        val targetBase = if (routeMode == BridgeRouteMode.ROUTE_PC) config.pcUrl else config.piUrl
        val targetAgentName = if (routeMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro"
        statusBanner = "Connecting to B.R.O. Live AEC Beta ($targetAgentName)..."
        BroLiveService.start(
            context = context,
            baseHttpUrl = targetBase,
            token = config.pcAgentToken,
            sessionId = config.sessionId,
            targetAgent = targetAgentName
        )
    }

    fun exitGeminiLiveMode(speakConfirm: Boolean) {
        geminiLiveClient.stop()
        geminiLiveEnabled = false
        speech.setCommunicationAudioMode(false)
        statusBanner = "Switched to Default Mode (TTS + Flash-Lite)."
        if (speakConfirm) {
            speech.speak("Switched to default mode")
        }
    }

    fun enterGeminiLiveMode() {
        val hasMic = ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        if (!hasMic) {
            statusBanner = "Microphone permission is required for Gemini Live."
            return
        }
        if (broLiveEnabled) {
            BroLiveService.stop(context)
        }
        liveSessionActive = false
        speech.stopVadLoop()
        speech.cancelListening()
        speech.stopSpeaking()
        speech.setCommunicationAudioMode(true)
        geminiLiveEnabled = true
        val targetBase = if (routeMode == BridgeRouteMode.ROUTE_PC) config.pcUrl else config.piUrl
        val targetAgentName = if (routeMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro"
        statusBanner = "Connecting to Gemini Live ($targetAgentName)..."
        geminiLiveClient.start(
            baseHttpUrl = targetBase,
            token = config.pcAgentToken,
            sessionId = config.sessionId,
            onReady = { model ->
                scope.launch { statusBanner = "Gemini Live active ($model). Say 'go to default mode' to exit." }
            },
            onTranscript = { role, tx ->
                scope.launch {
                    val tId = UUID.randomUUID().toString()
                    val ent = syncRepo.recordTurn(
                        turnId = tId,
                        sessionId = config.sessionId,
                        sourceAgent = if (role == "user") "phone_s24" else targetAgentName,
                        targetAgent = if (role == "user") targetAgentName else "phone_s24",
                        role = role,
                        text = tx,
                        syncedToPi = 0
                    )
                    turns.add(ent)
                }
            },
            onSwitchToDefault = {
                scope.launch { exitGeminiLiveMode(speakConfirm = true) }
            },
            onError = { err ->
                scope.launch {
                    geminiLiveEnabled = false
                    speech.setCommunicationAudioMode(false)
                    statusBanner = "Gemini Live error: $err"
                }
            }
        )
    }

    fun detectGeminiLiveVoiceSwitch(raw: String): String? {
        val lower = raw.lowercase()
        return when {
            Regex("""\b(go to |switch to |enable |start )?gemini live( mode)?\b""").containsMatchIn(lower) -> "live"
            Regex("""\b(go to |switch to |back to )default mode\b""").containsMatchIn(lower) -> "default"
            else -> null
        }
    }

    fun cancelAll() {
        if (geminiLiveEnabled) {
            exitGeminiLiveMode(speakConfirm = false)
        }
        if (broLiveEnabled) {
            exitBroLiveMode(speakConfirm = false)
        }
        if (broLiveEnabled) {
            BroLiveService.stop(context)
        }
        liveSessionActive = false
        speech.stopVadLoop()
        speech.cancelListening()
        speech.stopSpeaking()
        val tid = activeTurnId
        PhoneDirectGeminiAgent.cancelActive()
        activeJob?.cancel()
        activeJob = null
        activeTurnId = null
        activeTaskSteps = emptyList()
        isBusy = false
        if (phoneTaskRunning) {
            onCancelPhoneTask()
        }
        scope.launch {
            router.cancelInFlight(tid, config.sessionId, routeMode)
        }
        statusBanner = "Cancelled."
    }

    fun detectVoiceModeSwitch(raw: String): BridgeRouteMode? {
        val lower = raw.lowercase()
        return when {
            Regex("""\b(switch to |go to |set )?pi mode\b""").containsMatchIn(lower) -> BridgeRouteMode.ROUTE_PI
            Regex("""\b(switch to |go to |set )?pc mode\b""").containsMatchIn(lower) -> BridgeRouteMode.ROUTE_PC
            Regex("""\b(switch to |go to |set )?multi\s?mode\b""").containsMatchIn(lower) -> BridgeRouteMode.ROUTE_MULTI
            else -> null
        }
    }

    fun applyModeSwitch(newMode: BridgeRouteMode, speakConfirm: Boolean) {
        routeMode = newMode
        config.routeMode = newMode
        val label = when (newMode) {
            BridgeRouteMode.ROUTE_PI -> "Pi Mode"
            BridgeRouteMode.ROUTE_PC -> "PC Mode"
            BridgeRouteMode.ROUTE_MULTI -> "Multi Mode (Pi + PC)"
        }
        statusBanner = "Switched to $label."
        refreshHealthAndContext()
        if (speakConfirm) {
            speech.speak("Switched to $label")
        }
    }

    fun detectLastPhotoRequest(raw: String): Boolean {
        val low = raw.lowercase()
        return Regex(
            """\b(send|share|copy|show|upload)\b.*\b(last|latest|recent)\b.*\b(photo|image|pic|picture|screenshot)\b|\b(last|latest)\s+(photo|image|pic|picture|screenshot)\b|கடைசி\s*(போட்டோ|படம்|ஸ்கிரீன்ஷாட்)""",
            RegexOption.IGNORE_CASE
        ).containsMatchIn(low)
    }

    fun executeSendLastPhoto(text: String, bypassBusy: Boolean = false) {
        if (isBusy && !bypassBusy) return
        val low = text.lowercase()
        val screenshotsOnly = low.contains("screenshot") || low.contains("ஸ்கிரீன்ஷாட்")
        val showOnMonitor = Regex("""\b(show|monitor|display|open|screen)\b|காட்டு|ஸ்கிரீன்""").containsMatchIn(low)
        val action = if (showOnMonitor) "show_on_monitor" else "save"
        val sendToPc = showOnMonitor || low.contains("pc") || low.contains("both") || routeMode == BridgeRouteMode.ROUTE_PC || routeMode == BridgeRouteMode.ROUTE_MULTI || !low.contains("pi")
        val sendToPi = low.contains("pi") || low.contains("both") || routeMode == BridgeRouteMode.ROUTE_PI || routeMode == BridgeRouteMode.ROUTE_MULTI

        isBusy = true
        activeElapsedSec = 0
        activeTaskTarget = if (sendToPc && !sendToPi) "pc_worker" else "pi_bro"
        activeTaskSteps = listOf(RemoteAgentRouter.TaskStepUi("Searching gallery for latest photo...", "running"))
        activeJob = scope.launch {
            try {
                val photo = MediaTransferHelper.findLatestPhoto(context, screenshotsOnly = screenshotsOnly)
                if (photo == null) {
                    val err = "No recent photo found in your phone gallery."
                    statusBanner = err
                    speech.speak(err)
                    return@launch
                }
                activeTaskSteps = listOf(
                    RemoteAgentRouter.TaskStepUi("Found ${photo.filename} (${photo.sizeKb} KB)", "done"),
                    RemoteAgentRouter.TaskStepUi("Uploading to target in background...", "running")
                )
                val targets = mutableListOf<String>()
                val errors = mutableListOf<String>()
                if (sendToPc) {
                    val r = router.uploadFile(photo.filename, photo.bytes, config.pcUrl, action = action, targetLabel = "PC")
                    if (r.ok) targets.add("PC (${r.path})") else errors.add("PC: ${r.error}")
                }
                if (sendToPi) {
                    val r = router.uploadFile(photo.filename, photo.bytes, config.piUrl, action = "save", targetLabel = "Pi")
                    if (r.ok) targets.add("Pi (${r.path})") else errors.add("Pi: ${r.error}")
                }
                val feedback = if (targets.isNotEmpty()) {
                    "File '${photo.filename}' has been shared to ${targets.joinToString(" & ")}. What do you want to do with this file?"
                } else {
                    "Failed to share '${photo.filename}': ${errors.joinToString("; ")}"
                }
                val tId = UUID.randomUUID().toString()
                turns.add(syncRepo.recordTurn(tId, config.sessionId, "phone_s24", activeTaskTarget, "user", text, 0))
                turns.add(syncRepo.recordTurn("$tId-reply", config.sessionId, "bridge", "phone_s24", "assistant", feedback, 0))
                syncRepo.flushPendingTurns(config.sessionId)
                statusBanner = feedback
                speech.speak(feedback)
            } finally {
                isBusy = false
                activeJob = null
                activeTaskSteps = emptyList()
                activeElapsedSec = 0
            }
        }
    }

    val mediaPermLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestPermission()
    ) { granted ->
        val pending = pendingPhotoPrompt
        pendingPhotoPrompt = null
        if (granted && pending != null) {
            executeSendLastPhoto(pending)
        } else if (!granted && pending != null) {
            statusBanner = "Phone gallery permission denied; falling back to ${routeMode.name} wireless ADB..."
            pendingAdbFallback = "Use phone_adb_find_files and phone_adb_pull_file via wireless ADB to handle: $pending"
        } else if (!granted) {
            statusBanner = "Media/Photos permission is required to read your last photo."
        }
    }

    fun submitText(rawText: String) {
        val text = rawText.trim()
        if (text.isEmpty() || isBusy) return
        speech.cancelListening()
        speech.stopSpeaking()
        inputBox = ""
        statusBanner = null

        val geminiSwitch = detectGeminiLiveVoiceSwitch(text)
        if (geminiSwitch == "live") {
            enterGeminiLiveMode()
            return
        } else if (geminiSwitch == "default") {
            exitGeminiLiveMode(speakConfirm = true)
            return
        }

        val requestedMode = detectVoiceModeSwitch(text)
        if (requestedMode != null) {
            applyModeSwitch(requestedMode, speakConfirm = true)
            return
        }

        wsClient?.clearSteps()
        val pendingFiles = attachedFiles.toList()
        if (pendingFiles.isNotEmpty()) {
            attachedFiles.clear()
            isBusy = true
            activeJob = scope.launch {
                try {
                    val low = text.lowercase()
                    val showOnMonitor = Regex("""\b(show|monitor|display|open|screen)\b|காட்டு|ஸ்கிரீன்""").containsMatchIn(low)
                    val isExplicitCopyOnly = (showOnMonitor || Regex("""\b(copy|save|transfer|move)\b""").containsMatchIn(low)) &&
                        !Regex("""\b(read|summarize|summary|what|explain|analyze|ocr|describe|check)\b|என்ன|படி|சொல்லு""").containsMatchIn(low)
                    if (isExplicitCopyOnly) {
                        val action = if (showOnMonitor) "show_on_monitor" else "save"
                        val sendToPc = showOnMonitor || low.contains("pc") || low.contains("both") || routeMode == BridgeRouteMode.ROUTE_PC || routeMode == BridgeRouteMode.ROUTE_MULTI
                        val sendToPi = low.contains("pi") || low.contains("both") || routeMode == BridgeRouteMode.ROUTE_PI || routeMode == BridgeRouteMode.ROUTE_MULTI

                        val outcomes = mutableListOf<String>()
                        for (pf in pendingFiles) {
                            if (sendToPc) {
                                val r = router.uploadFile(pf.name, pf.bytes, config.pcUrl, action = action, targetLabel = "PC")
                                outcomes.add(if (r.ok) "${pf.name} -> PC: ${r.path}${if (r.shown) " (opened)" else ""}" else "${pf.name} PC error: ${r.error}")
                            }
                            if (sendToPi) {
                                val r = router.uploadFile(pf.name, pf.bytes, config.piUrl, action = "save", targetLabel = "Pi")
                                outcomes.add(if (r.ok) "${pf.name} -> Pi: ${r.path}" else "${pf.name} Pi error: ${r.error}")
                            }
                        }
                        val namesLabel = pendingFiles.joinToString(", ") { it.name }
                        val summary = "Files (`$namesLabel`) -> " + outcomes.joinToString(" | ")
                        val tId = UUID.randomUUID().toString()
                        turns.add(syncRepo.recordTurn(tId, config.sessionId, "phone_s24", "multi", "user", "[Attached $namesLabel] $text", 0))
                        turns.add(syncRepo.recordTurn("$tId-reply", config.sessionId, "bridge", "phone_s24", "assistant", summary, 0))
                        syncRepo.flushPendingTurns(config.sessionId)
                        statusBanner = summary
                        speech.speak(if (showOnMonitor) "Opened on PC monitor" else "Files copied successfully")
                    } else {
                        val tId = UUID.randomUUID().toString()
                        val namesLabel = pendingFiles.joinToString(", ") { it.name }
                        val prompt = text.ifBlank { "Analyze and summarize the attached file(s)." }
                        turns.add(syncRepo.recordTurn(tId, config.sessionId, "phone_s24", "pi_bro", "user", "[Attached $namesLabel] $prompt", 0))
                        statusBanner = "Uploading ${pendingFiles.size} file(s) to B.R.O..."
                        val uploadedIds = mutableListOf<String>()
                        var lastUploadErr: String? = null
                        for (pf in pendingFiles) {
                            val up = router.uploadAttachment(pf.name, pf.bytes, pf.mimeType)
                            if (up.ok && up.attachmentId.isNotBlank()) {
                                uploadedIds.add(up.attachmentId)
                            } else {
                                lastUploadErr = up.error ?: "Upload failed for ${pf.name}"
                            }
                        }
                        val firstImg = pendingFiles.firstOrNull {
                            it.mimeType.startsWith("image/") ||
                                Regex("""\.(png|jpe?g|webp|gif)$""", RegexOption.IGNORE_CASE).containsMatchIn(it.name)
                        }
                        val res = if (uploadedIds.isNotEmpty()) {
                            statusBanner = "Analyzing ${uploadedIds.size} attachment(s)..."
                            router.sendChat(prompt, tId, config.sessionId, routeMode, attachmentIds = uploadedIds)
                        } else if (firstImg != null && phoneDirectAgent != null && config.deepSeekApiKey.isNotBlank()) {
                            statusBanner = "Pi unreachable — analyzing image via DeepSeek offline..."
                            phoneDirectAgent.runDeepSeekOffline(
                                prompt = prompt,
                                sessionId = config.sessionId,
                                apiKey = config.deepSeekApiKey,
                                imageBytes = firstImg.bytes,
                                imageMime = firstImg.mimeType
                            )
                        } else {
                            RouteChatResult(ok = false, reply = "", targetAgent = "pi_bro", error = lastUploadErr ?: "Attachment upload failed")
                        }
                        val replyTxt = if (res.ok) res.reply else "Error: ${res.error ?: "Failed to analyze attachment"}"
                        turns.add(syncRepo.recordTurn("$tId-reply", config.sessionId, res.targetAgent, "phone_s24", "assistant", replyTxt, 0))
                        syncRepo.flushPendingTurns(config.sessionId)
                        statusBanner = if (res.ok) "Ready" else (res.error ?: "Error")
                        if (res.ok && replyTxt.isNotBlank()) speech.speak(replyTxt)
                    }
                } finally {
                    isBusy = false
                    activeJob = null
                }
            }
            return
        }

        if (detectLastPhotoRequest(text)) {
            if (MediaTransferHelper.hasImagePermission(context)) {
                executeSendLastPhoto(text)
            } else {
                pendingPhotoPrompt = text
                mediaPermLauncher.launch(MediaTransferHelper.requiredImagePermission())
            }
            return
        }

        val forceAdbRoute = LocalIntentRouter.isExplicitPcIntent(text)
        val lastAssistant = turns.lastOrNull { it.role == "assistant" }
        val recentPhoneUiActive = lastAssistant != null &&
            lastAssistant.sourceAgent == "phone_s24" &&
            (System.currentTimeMillis() - lastAssistant.createdAtMs) <= 180_000L
        // Forward turns to bro-pi's Plan-First Orchestrator when VPN/Pi is online;
        // RemoteAgentRouter handles immediate local Plan-First fallback if VPN/Pi is offline.

        val turnId = UUID.randomUUID().toString()
        val effectiveRouteMode = if (forceAdbRoute && pcStatus == NodeStatus.ONLINE) {
            BridgeRouteMode.ROUTE_PC
        } else {
            routeMode
        }
        val targetTag = if (effectiveRouteMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro"
        activeTurnId = turnId
        isBusy = true

        activeJob = scope.launch {
            activeElapsedSec = 0
            activeTaskTarget = targetTag
            activeTaskSteps = listOf(RemoteAgentRouter.TaskStepUi("Sending request to $targetTag...", "running"))
            val progressJob = launch {
                var sec = 0
                while (isBusy) {
                    delay(1_000)
                    if (!isBusy) break
                    sec += 1
                    activeElapsedSec = sec
                    if (sec == 1 || sec % 2 == 0) {
                        val details = router.fetchProgressDetails(turnId, routeMode)
                        if (details != null && details.steps.isNotEmpty()) {
                            activeTaskSteps = details.steps
                        }
                        val msg = details?.progress?.takeIf { it.isNotBlank() }
                            ?: "Executing on $targetTag (${sec}s)..."
                        statusBanner = msg
                        if (sec >= 10 && (sec == 10 || (sec - 10) % 12 == 0) && !speech.isSpeaking.value) {
                            speech.speak(msg)
                        }
                    }
                }
            }
            try {
                val userEntity = syncRepo.recordTurn(
                    turnId = turnId,
                    sessionId = config.sessionId,
                    sourceAgent = "phone_s24",
                    targetAgent = targetTag,
                    role = "user",
                    text = text,
                    syncedToPi = 0
                )
                turns.add(userEntity)
                android.util.Log.i("BRO_SEND", "submitText dispatching turnId=$turnId target=$targetTag")

                val result = router.sendChat(
                    message = text,
                    turnId = turnId,
                    sessionId = config.sessionId,
                    routeMode = effectiveRouteMode,
                    recentPhoneUiActive = recentPhoneUiActive
                )
                android.util.Log.i("BRO_SEND", "submitText result turnId=$turnId ok=${result.ok} target=${result.targetAgent} err=${result.error}")

                if (result.ok && result.targetAgent == "pi_bro") {
                    runCatching { db.turnDao().markSynced(listOf(turnId)) }
                }

                if (result.cancelled) {
                    statusBanner = "Request cancelled."
                    return@launch
                }
                if (result.authError) {
                    statusBanner = result.error ?: "Auth error (401). Check PC_AGENT_TOKEN in Settings."
                    return@launch
                }
                if (!result.ok) {
                    val isTimeout = (result.error ?: "").contains("timeout", ignoreCase = true) ||
                        (result.error ?: "").contains("timed out", ignoreCase = true)
                    statusBanner = if (isTimeout && result.targetAgent == "pi_bro") {
                        "Pi is still finishing this task in background — reply will arrive over WebSocket."
                    } else {
                        "Error (${result.targetAgent}): ${result.error ?: "unreachable"}"
                    }
                    return@launch
                }

                if (result.fellBackToPi) {
                    statusBanner = "PC unreachable; answered via Pi Bro."
                } else if (result.fellBackToPc) {
                    statusBanner = "Pi unreachable; answered directly via Windows PC."
                }
                val heardText = result.transcript?.trim().orEmpty()
                if (heardText.isNotEmpty()) {
                    db.turnDao().updateTurnText(turnId, heardText)
                    val idx = turns.indexOfFirst { it.turnId == turnId }
                    if (idx >= 0) {
                        turns[idx] = turns[idx].copy(text = heardText)
                    }
                    detectVoiceModeSwitch(heardText)?.let { newMode ->
                        applyModeSwitch(newMode, speakConfirm = false)
                    }
                    if (detectGeminiLiveVoiceSwitch(heardText) == "live") {
                        enterGeminiLiveMode()
                        return@launch
                    }
                    if (detectLastPhotoRequest(heardText)) {
                        if (MediaTransferHelper.hasImagePermission(context)) {
                            executeSendLastPhoto(heardText, bypassBusy = true)
                        } else {
                            pendingPhotoPrompt = heardText
                            mediaPermLauncher.launch(MediaTransferHelper.requiredImagePermission())
                        }
                        return@launch
                    }
                }
                val cleanReply = result.reply.ifBlank { "(empty response)" }
                val attachmentTags = buildString {
                    if (result.attachments.isNotEmpty()) {
                        val baseUrl = if (result.targetAgent == "pc_worker") config.pcUrl else config.piUrl
                        for (att in result.attachments) {
                            val bytes = router.downloadAttachment(baseUrl, att) ?: continue
                            val saved = MediaTransferHelper.saveAttachmentToDevice(
                                context = context,
                                filename = att.filename.ifBlank { "file.bin" },
                                mimeType = att.mimeType.ifBlank { "application/octet-stream" },
                                bytes = bytes
                            )
                            append("\n[[BRO_FILE:${saved.localPath}|${saved.filename}|${saved.mimeType}|${saved.savedLocation}]]")
                        }
                    }
                }
                val replyText = cleanReply + attachmentTags
                lastReply = cleanReply
                if (result.citations.isNotEmpty() || result.images.isNotEmpty()) {
                    turnCitations["$turnId-reply"] = result.citations to result.images
                }

                val replyEntity = syncRepo.recordTurn(
                    turnId = "$turnId-reply",
                    sessionId = config.sessionId,
                    sourceAgent = result.targetAgent,
                    targetAgent = "phone_s24",
                    role = "assistant",
                    text = replyText,
                    syncedToPi = if (result.targetAgent == "pi_bro") 1 else 0
                )
                if (turns.none { it.turnId == replyEntity.turnId }) {
                    turns.add(replyEntity)
                    speech.speak(cleanReply)
                }
                syncRepo.flushPendingTurns(config.sessionId)
            } finally {
                runCatching { syncRepo.flushPendingTurns(config.sessionId) }
                progressJob.cancel()
                isBusy = false
                activeTurnId = null
                activeJob = null
                activeTaskSteps = emptyList()
                activeElapsedSec = 0
            }
        }
    }

    LaunchedEffect(pendingAdbFallback) {
        val msg = pendingAdbFallback
        if (!msg.isNullOrBlank()) {
            pendingAdbFallback = null
            submitText(msg)
        }
    }

    fun submitAudio(wavBytes: ByteArray) {
        if (wavBytes.isEmpty() || isBusy) return
        speech.stopSpeaking()
        statusBanner = null

        val turnId = UUID.randomUUID().toString()
        val targetTag = if (routeMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro"
        activeTurnId = turnId
        isBusy = true

        activeJob = scope.launch {
            activeElapsedSec = 0
            activeTaskTarget = targetTag
            activeTaskSteps = listOf(RemoteAgentRouter.TaskStepUi("Sending request to $targetTag...", "running"))
            val progressJob = launch {
                var sec = 0
                while (isBusy) {
                    delay(1_000)
                    if (!isBusy) break
                    sec += 1
                    activeElapsedSec = sec
                    if (sec == 1 || sec % 2 == 0) {
                        val details = router.fetchProgressDetails(turnId, routeMode)
                        if (details != null && details.steps.isNotEmpty()) {
                            activeTaskSteps = details.steps
                        }
                        val msg = details?.progress?.takeIf { it.isNotBlank() }
                            ?: "Executing on $targetTag (${sec}s)..."
                        statusBanner = msg
                        if (sec >= 10 && (sec == 10 || (sec - 10) % 12 == 0) && !speech.isSpeaking.value) {
                            speech.speak(msg)
                        }
                    }
                }
            }
            try {
                val userEntity = syncRepo.recordTurn(
                    turnId = turnId,
                    sessionId = config.sessionId,
                    sourceAgent = "phone_s24",
                    targetAgent = targetTag,
                    role = "user",
                    text = "[voice utterance]",
                    syncedToPi = 0
                )
                turns.add(userEntity)

                val result = router.sendAudioChat(
                    wavBytes = wavBytes,
                    turnId = turnId,
                    sessionId = config.sessionId,
                    routeMode = routeMode,
                    locale = ttsLocale
                )
                if (result.cancelled) {
                    statusBanner = "Request cancelled."
                    return@launch
                }
                if (result.authError) {
                    statusBanner = result.error ?: "Auth error (401). Check PC_AGENT_TOKEN in Settings."
                    return@launch
                }
                if (!result.ok) {
                    val isTimeout = (result.error ?: "").contains("timeout", ignoreCase = true) ||
                        (result.error ?: "").contains("timed out", ignoreCase = true)
                    statusBanner = if (isTimeout && result.targetAgent == "pi_bro") {
                        "Pi is still finishing this task in background — reply will arrive over WebSocket."
                    } else {
                        "Error (${result.targetAgent}): ${result.error ?: "unreachable"}"
                    }
                    return@launch
                }
                if (result.fellBackToPi) {
                    statusBanner = "PC unreachable; answered via Pi Bro."
                } else if (result.fellBackToPc) {
                    statusBanner = "Pi unreachable; answered directly via Windows PC."
                }
                val heardText = result.transcript?.trim().orEmpty()
                if (heardText.isNotEmpty()) {
                    db.turnDao().updateTurnText(turnId, heardText)
                    val idx = turns.indexOfFirst { it.turnId == turnId }
                    if (idx >= 0) {
                        turns[idx] = turns[idx].copy(text = heardText)
                    }
                    detectVoiceModeSwitch(heardText)?.let { newMode ->
                        applyModeSwitch(newMode, speakConfirm = false)
                    }
                    if (detectGeminiLiveVoiceSwitch(heardText) == "live") {
                        enterGeminiLiveMode()
                        return@launch
                    }
                    if (detectLastPhotoRequest(heardText)) {
                        if (MediaTransferHelper.hasImagePermission(context)) {
                            executeSendLastPhoto(heardText, bypassBusy = true)
                        } else {
                            pendingPhotoPrompt = heardText
                            mediaPermLauncher.launch(MediaTransferHelper.requiredImagePermission())
                        }
                        return@launch
                    }
                }
                val cleanReply = result.reply.ifBlank { "(empty response)" }
                val attachmentTags = buildString {
                    if (result.attachments.isNotEmpty()) {
                        val baseUrl = if (result.targetAgent == "pc_worker") config.pcUrl else config.piUrl
                        for (att in result.attachments) {
                            val bytes = router.downloadAttachment(baseUrl, att) ?: continue
                            val saved = MediaTransferHelper.saveAttachmentToDevice(
                                context = context,
                                filename = att.filename.ifBlank { "file.bin" },
                                mimeType = att.mimeType.ifBlank { "application/octet-stream" },
                                bytes = bytes
                            )
                            append("\n[[BRO_FILE:${saved.localPath}|${saved.filename}|${saved.mimeType}|${saved.savedLocation}]]")
                        }
                    }
                }
                val replyText = cleanReply + attachmentTags
                lastReply = cleanReply
                if (result.citations.isNotEmpty() || result.images.isNotEmpty()) {
                    turnCitations["$turnId-reply"] = result.citations to result.images
                }

                val replyEntity = syncRepo.recordTurn(
                    turnId = "$turnId-reply",
                    sessionId = config.sessionId,
                    sourceAgent = result.targetAgent,
                    targetAgent = "phone_s24",
                    role = "assistant",
                    text = replyText,
                    syncedToPi = 1
                )
                if (turns.none { it.turnId == replyEntity.turnId }) {
                    turns.add(replyEntity)
                    speech.speak(cleanReply)
                }
                syncRepo.flushPendingTurns(config.sessionId)
            } finally {
                runCatching { syncRepo.flushPendingTurns(config.sessionId) }
                progressJob.cancel()
                isBusy = false
                activeTurnId = null
                activeJob = null
                activeTaskSteps = emptyList()
                activeElapsedSec = 0
            }
        }
    }

    val filePickerLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.OpenMultipleDocuments()
    ) { uris ->
        if (uris.isNotEmpty()) {
            var added = 0
            for (uri in uris) {
                runCatching {
                    var displayName = "attachment.bin"
                    context.contentResolver.query(uri, null, null, null, null)?.use { cursor ->
                        val idx = cursor.getColumnIndex(android.provider.OpenableColumns.DISPLAY_NAME)
                        if (idx >= 0 && cursor.moveToFirst()) {
                            displayName = cursor.getString(idx) ?: displayName
                        }
                    }
                    val mime = context.contentResolver.getType(uri) ?: "application/octet-stream"
                    val bytes = context.contentResolver.openInputStream(uri)?.use { it.readBytes() }
                    if (bytes != null && bytes.isNotEmpty()) {
                        attachedFiles.add(AttachedFileUi(displayName, bytes, mime))
                        added++
                    }
                }
            }
            if (added > 0) {
                statusBanner = "Attached $added file(s) (${attachedFiles.size} total)"
            }
        }
    }

    var pendingCameraUri by remember { mutableStateOf<android.net.Uri?>(null) }
    var pendingCameraFile by remember { mutableStateOf<java.io.File?>(null) }
    var showAttachMenu by remember { mutableStateOf(false) }

    val cameraLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.TakePicture()
    ) { success ->
        val f = pendingCameraFile
        if (success && f != null && f.exists()) {
            runCatching {
                val bytes = f.readBytes()
                if (bytes.isNotEmpty()) {
                    attachedFiles.add(AttachedFileUi(f.name, bytes, "image/jpeg"))
                    statusBanner = "Captured ${f.name} (${attachedFiles.size} attached)"
                }
            }.onFailure {
                statusBanner = "Failed to read captured photo: ${it.message}"
            }
        }
    }

    val sharedIncoming by SharedAttachmentBus.pendingShare.collectAsState()
    LaunchedEffect(sharedIncoming) {
        val pair = sharedIncoming ?: return@LaunchedEffect
        val uri = pair.first
        val txt = pair.second
        if (uri != null) {
            runCatching {
                var displayName = "shared_file.bin"
                context.contentResolver.query(uri, null, null, null, null)?.use { cursor ->
                    val idx = cursor.getColumnIndex(android.provider.OpenableColumns.DISPLAY_NAME)
                    if (idx >= 0 && cursor.moveToFirst()) {
                        displayName = cursor.getString(idx) ?: displayName
                    }
                }
                val mime = context.contentResolver.getType(uri) ?: "application/octet-stream"
                val bytes = context.contentResolver.openInputStream(uri)?.use { it.readBytes() }
                if (bytes != null && bytes.isNotEmpty()) {
                    attachedFiles.add(AttachedFileUi(displayName, bytes, mime))
                    statusBanner = "Shared $displayName (${(bytes.size / 1024).coerceAtLeast(1)} KB)"
                }
            }
        }
        if (!txt.isNullOrBlank() && inputBox.isBlank()) {
            inputBox = txt
        }
        SharedAttachmentBus.pendingShare.value = null
    }

    // Whisper ggml-tiny.bin removed (stale on-device STT)

    fun startOfflineOrSystemStt() {
        whisperClient.silenceCutoffMs = config.speechSilenceCutoffMs
        whisperClient.vadSensitivityFactor = config.vadSensitivityFactor
        if (whisperModeEnabled && whisperClient.isNativeAvailable() && whisperClient.ensureModelLoaded()) {
            statusBanner = "Listening offline (Whisper.cpp)..."
            whisperClient.startListening(
                localeTag = ttsLocale,
                onTranscript = { spoken ->
                    statusBanner = "Heard: $spoken"
                    submitText(spoken)
                },
                onError = { err ->
                    statusBanner = "$err Falling back to Android STT..."
                    speech.startListening(ttsLocale) { spoken -> submitText(spoken) }
                }
            )
        } else {
            speech.startListening(ttsLocale) { spoken -> submitText(spoken) }
        }
    }

    val micPermLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            if (vadModeEnabled) {
                liveSessionActive = true
                speech.startVadLoop(isBusyProvider = { isBusy }) { wav -> submitAudio(wav) }
            } else {
                if (liveConvEnabled) liveSessionActive = true
                startOfflineOrSystemStt()
            }
        } else {
            if (broLiveEnabled) {
            BroLiveService.stop(context)
        }
        liveSessionActive = false
            statusBanner = "Microphone permission is required for voice input."
        }
    }

    // Route audio through MODE_IN_COMMUNICATION for hardware AEC while Live/VAD is active
    LaunchedEffect(liveSessionActive, liveConvEnabled, vadModeEnabled) {
        speech.setCommunicationAudioMode(liveSessionActive && (liveConvEnabled || vadModeEnabled))
    }

    // Hard-mute Whisper while TTS is actively speaking; raise barge-in threshold
    LaunchedEffect(isSpeaking, liveSessionActive, liveConvEnabled, vadModeEnabled, whisperModeEnabled) {
        if (isSpeaking && whisperModeEnabled) {
            whisperClient.stopListening()
        }
        speech.bargeInFactor = if (whisperModeEnabled) {
            (config.bargeInSensitivityFactor * 1.45f).coerceIn(2.8f, 4.5f)
        } else {
            config.bargeInSensitivityFactor
        }
        if (!vadModeEnabled && isSpeaking && liveSessionActive && liveConvEnabled) {
            speech.startBargeInMonitor {
                if (liveSessionActive) {
                    startOfflineOrSystemStt()
                }
            }
        } else {
            speech.stopBargeInMonitor()
        }
    }

    // Hands-free Live Conversation loop: 800ms post-TTS cooldown before resuming Whisper/STT capture
    LaunchedEffect(ttsFinishedTick, sttNoMatchTick, liveSessionActive, liveConvEnabled, vadModeEnabled, whisperModeEnabled) {
        if (vadModeEnabled || !liveSessionActive || !liveConvEnabled) return@LaunchedEffect
        if (isBusy || isSpeaking || isListening) return@LaunchedEffect
        delay(if (whisperModeEnabled) 800L else 250L)
        if (!vadModeEnabled && liveSessionActive && liveConvEnabled && !isBusy && !isSpeaking && !isListening) {
            startOfflineOrSystemStt()
        }
    }

    val orbPhase = when {
        isBusy || phoneTaskRunning -> OrbPhase.THINKING
        isSpeaking || geminiLiveSpeaking || broLiveSpeaking -> OrbPhase.SPEAKING
        isListening || geminiLiveConnected || broLiveConnected -> OrbPhase.LISTENING
        else -> OrbPhase.IDLE
    }

    Box(modifier = modifier.fillMaxSize()) {
        val toggleCtrlTick by BridgeUiBus.toggleControlsTick.collectAsState()
        LaunchedEffect(toggleCtrlTick) {
            if (toggleCtrlTick > 0) showControlsPanel = !showControlsPanel
        }
        val overrideMode by BridgeUiBus.routeModeOverride.collectAsState()
        LaunchedEffect(overrideMode) {
            val m = overrideMode
            if (m != null) {
                routeMode = m
                config.routeMode = m
            }
        }
        Column(modifier = Modifier.fillMaxSize()) {

        if (showControlsPanel) {
        // Node health + route controls
        Card(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 12.dp, vertical = 4.dp),
            shape = RoundedCornerShape(12.dp),
            colors = CardDefaults.cardColors(containerColor = Color(0x990D1526)),
            border = BorderStroke(1.dp, Color(0x2200E5FF))
        ) {
            Column(modifier = Modifier.padding(10.dp)) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        StatusPill("Pi:8768", piStatus)
                        Spacer(modifier = Modifier.width(8.dp))
                        StatusPill("PC:8766", pcStatus)
                    }
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        TextButton(onClick = {
                            ttsLocale = if (ttsLocale == "ta-IN") "en-IN" else "ta-IN"
                            config.ttsLocale = ttsLocale
                            speech.applyLocale(ttsLocale)
                        }) {
                            Text(
                                text = if (ttsLocale == "ta-IN") "தமிழ் ta-IN" else "English en-IN",
                                fontSize = 11.sp,
                                color = JarvisCyan,
                                fontWeight = FontWeight.Bold
                            )
                        }
                        TextButton(onClick = { refreshHealthAndContext() }) {
                            Text("Sync", fontSize = 11.sp, color = JarvisTextPrimary)
                        }
                    }
                }

                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    FilterChip(
                        selected = routeMode == BridgeRouteMode.ROUTE_PI,
                        onClick = { applyModeSwitch(BridgeRouteMode.ROUTE_PI, speakConfirm = false) },
                        label = { Text("Pi", fontSize = 11.sp) }
                    )
                    Spacer(modifier = Modifier.width(6.dp))
                    FilterChip(
                        selected = routeMode == BridgeRouteMode.ROUTE_PC,
                        onClick = { applyModeSwitch(BridgeRouteMode.ROUTE_PC, speakConfirm = false) },
                        label = { Text("PC", fontSize = 11.sp) }
                    )
                    Spacer(modifier = Modifier.width(6.dp))
                    FilterChip(
                        selected = routeMode == BridgeRouteMode.ROUTE_MULTI,
                        onClick = { applyModeSwitch(BridgeRouteMode.ROUTE_MULTI, speakConfirm = false) },
                        label = { Text("Multi", fontSize = 11.sp) }
                    )
                    Spacer(modifier = Modifier.width(6.dp))
                    FilterChip(
                        selected = liveConvEnabled,
                        onClick = {
                            liveConvEnabled = !liveConvEnabled
                            config.liveConversationLoop = liveConvEnabled
                            if (!liveConvEnabled && !vadModeEnabled) liveSessionActive = false
                        },
                        label = { Text("Live Conv", fontSize = 11.sp) }
                    )
                    Spacer(modifier = Modifier.width(6.dp))
                    FilterChip(
                        selected = geminiLiveEnabled,
                        onClick = {
                            if (geminiLiveEnabled) {
                                exitGeminiLiveMode(speakConfirm = true)
                            } else {
                                enterGeminiLiveMode()
                            }
                        },
                        label = { Text("Gemini Live", fontSize = 11.sp) }
                    )
                    Spacer(modifier = Modifier.width(6.dp))
                    FilterChip(
                        selected = broLiveEnabled,
                        onClick = {
                            if (broLiveEnabled) {
                                exitBroLiveMode(speakConfirm = true)
                            } else {
                                enterBroLiveMode()
                            }
                        },
                        label = {
                            val labelText = when {
                                broLiveSpeaking -> "B.R.O. Live (Speaking)"
                                broLiveConnected -> "B.R.O. Live (Listening)"
                                broLiveEnabled -> "B.R.O. Live (Connecting)"
                                else -> "B.R.O. Live · AEC Beta"
                            }
                            Text(labelText, fontSize = 11.sp)
                        }
                    )
                    Spacer(modifier = Modifier.width(6.dp))
                    FilterChip(
                        selected = wakeWordEnabled || broWakeListening,
                        onClick = { showWakeWordDialog = true },
                        label = {
                            val wLabel = if (wakeWordEnabled) "Wake: $wakeWordPhrase" else "Wake Word"
                            Text(wLabel, fontSize = 11.sp)
                        }
                    )
                }

                Spacer(modifier = Modifier.height(4.dp))

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.End,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    OutlinedButton(
                        onClick = { showAudioTuningDialog = true },
                        border = BorderStroke(1.dp, Color(0xFF10B981))
                    ) {
                        Text("Mic / Noise", fontSize = 11.sp, color = Color(0xFF34D399))
                    }
                    Spacer(modifier = Modifier.width(8.dp))
                    OutlinedButton(
                        onClick = { showPiSshDialog = true },
                        border = BorderStroke(1.dp, Color(0xFF7C4DFF)),
                        enabled = !isBusy
                    ) {
                        Text("Pi SSH", fontSize = 11.sp, color = Color(0xFFB388FF))
                    }
                    Spacer(modifier = Modifier.width(8.dp))
                    OutlinedButton(
                        onClick = {
                            if (isBusy) return@OutlinedButton
                            isBusy = true
                            activeJob = scope.launch {
                                try {
                                    val online = router.wakePcAndPoll { msg -> statusBanner = msg }
                                    pcStatus = if (online) NodeStatus.ONLINE else NodeStatus.OFFLINE
                                    if (online && config.autoSwitchToPcAfterWake) {
                                        routeMode = BridgeRouteMode.ROUTE_PC
                                        config.routeMode = routeMode
                                    }
                                } finally {
                                    isBusy = false
                                    activeJob = null
                                }
                            }
                        },
                        border = BorderStroke(1.dp, JarvisCyan),
                        enabled = !isBusy
                    ) {
                        Text("Wake PC", fontSize = 11.sp, color = JarvisCyan)
                    }
                }

                if (missingLang != null) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(top = 4.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(
                            "TTS voice data missing for $missingLang",
                            fontSize = 11.sp,
                            color = Color(0xFFF59E0B)
                        )
                        TextButton(onClick = { speech.openTtsDataInstaller() }) {
                            Text("Install Voice", fontSize = 11.sp, color = JarvisCyan)
                        }
                    }
                }
            }
        }
        }

        val banner = speechErr
        if (!banner.isNullOrBlank()) {
            Text(
                text = banner,
                fontSize = 11.sp,
                color = JarvisRed,
                modifier = Modifier.padding(horizontal = 14.dp, vertical = 2.dp)
            )
        }

        // Cross-device conversation feed (Gemini-style)
        val uniqueTurns = turns.distinctBy { it.turnId }
        LazyColumn(
            state = listState,
            modifier = Modifier
                .weight(1f)
                .fillMaxWidth()
                .padding(horizontal = 12.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            itemsIndexed(uniqueTurns, key = { _, t -> t.turnId }) { idx, turn ->
                val curDate = remember(turn.createdAtMs) { formatChatDateLabel(turn.createdAtMs) }
                val prevDate = remember(idx, uniqueTurns) {
                    if (idx > 0) formatChatDateLabel(uniqueTurns[idx - 1].createdAtMs) else ""
                }
                if (curDate.isNotBlank() && curDate != prevDate) {
                    DateDividerPill(label = curDate)
                }
                val isUser = turn.role == "user"
                val nodeBadge = when (turn.sourceAgent) {
                    "pc_worker" -> "PC"
                    "phone_s24" -> "Phone"
                    else -> "Pi"
                }
                AnimatedVisibility(
                    visible = true,
                    enter = fadeIn(animationSpec = tween(220)) + slideInVertically(
                        animationSpec = tween(220),
                        initialOffsetY = { it / 6 }
                    )
                ) {
                    Column(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalAlignment = if (isUser) Alignment.End else Alignment.Start
                    ) {
                        if (!isUser) {
                            Row(
                                verticalAlignment = Alignment.CenterVertically,
                                modifier = Modifier.padding(bottom = 4.dp, start = 2.dp)
                            ) {
                                Text(
                                    text = "✦ B.R.O.",
                                    fontSize = 11.sp,
                                    fontWeight = FontWeight.SemiBold,
                                    color = Color(0xFF7DD3FC)
                                )
                                Spacer(modifier = Modifier.width(6.dp))
                                Surface(
                                    color = Color(0xFF1A2438),
                                    shape = RoundedCornerShape(6.dp)
                                ) {
                                    Text(
                                        text = nodeBadge,
                                        fontSize = 9.sp,
                                        color = Color(0xFF93C5FD),
                                        fontFamily = FontFamily.Monospace,
                                        modifier = Modifier.padding(horizontal = 6.dp, vertical = 1.dp)
                                    )
                                }
                            }
                        }
                        Surface(
                            color = if (isUser) Color(0xFF282B33) else Color.Transparent,
                            shape = RoundedCornerShape(
                                topStart = if (isUser) 20.dp else 0.dp,
                                topEnd = if (isUser) 20.dp else 0.dp,
                                bottomStart = if (isUser) 16.dp else 0.dp,
                                bottomEnd = if (isUser) 6.dp else 0.dp
                            ),
                            border = if (isUser) BorderStroke(0.5.dp, Color(0x33FFFFFF)) else null,
                            modifier = if (isUser) Modifier else Modifier.fillMaxWidth()
                        ) {
                            val fileRegex = remember { Regex("""\[\[BRO_FILE:([^|\]]+)\|([^|\]]+)\|([^|\]]+)\|([^\]]+)\]\]""") }
                            val fileMatches = remember(turn.text) { fileRegex.findAll(turn.text).toList() }
                            val displayText = remember(turn.text) { fileRegex.replace(turn.text, "").trim() }
                            Column(
                                modifier = Modifier.padding(
                                    horizontal = if (isUser) 14.dp else 2.dp,
                                    vertical = if (isUser) 10.dp else 4.dp
                                )
                            ) {
                                if (displayText.isNotEmpty()) {
                                    RichMarkdownContent(text = displayText)
                                }
                                val citPair = turnCitations[turn.turnId]
                                if (citPair != null) {
                                    Spacer(modifier = Modifier.height(6.dp))
                                    CitationsStrip(
                                        citations = citPair.first,
                                        images = citPair.second
                                    )
                                }
                                for (m in fileMatches) {
                                    val fPath = m.groupValues[1]
                                    val fName = m.groupValues[2]
                                    val fMime = m.groupValues[3]
                                    val fSaved = m.groupValues[4]
                                    Spacer(modifier = Modifier.height(8.dp))
                                    ChatFileAttachmentCard(
                                        filePath = fPath,
                                        fileName = fName,
                                        mimeType = fMime,
                                        savedLocation = fSaved,
                                        onStatusMessage = { msg -> statusBanner = msg }
                                    )
                                }
                                val timeTxt = remember(turn.createdAtMs) { formatChatTime(turn.createdAtMs) }
                                if (timeTxt.isNotBlank()) {
                                    Text(
                                        text = timeTxt,
                                        color = if (isUser) Color(0x99FFFFFF) else JarvisTextSecondary,
                                        fontSize = 9.sp,
                                        modifier = Modifier
                                            .align(Alignment.End)
                                            .padding(top = 2.dp)
                                    )
                                }
                            }
                        }
                    }
                }
            }
            val hasApprovalStep = wsLiveSteps.any { it.status == "awaiting_approval" }
            if (isBusy || phoneTaskRunning || hasApprovalStep) {
                item(key = "__gemini_thinking__") {
                    var detailsExpanded by remember { mutableStateOf(false) }
                    LaunchedEffect(hasApprovalStep) {
                        if (hasApprovalStep) detailsExpanded = true
                    }
                    val pulse = rememberInfiniteTransition(label = "bro_thinking")
                    val alpha by pulse.animateFloat(
                        initialValue = 0.35f,
                        targetValue = 1.0f,
                        animationSpec = infiniteRepeatable(
                            animation = tween(650),
                            repeatMode = RepeatMode.Reverse
                        ),
                        label = "bro_thinking_alpha"
                    )
                    val mergedSteps = remember(wsLiveSteps, activeTaskSteps, phoneTaskRunning) {
                        val raw = buildList {
                            wsLiveSteps.forEach { ws ->
                                add(
                                    Triple(
                                        "[${ws.device}] ${ws.title}" + (if (ws.detail.isNotBlank()) " — ${ws.detail}" else ""),
                                        ws.status,
                                        if (ws.status == "awaiting_approval") ws.jobId else null
                                    )
                                )
                            }
                            if (phoneTaskRunning && activeTaskSteps.isEmpty() && wsLiveSteps.isEmpty()) {
                                add(Triple("Running phone automation...", "running", null))
                            } else {
                                activeTaskSteps.forEach { st ->
                                    add(Triple(st.title, st.status, null))
                                }
                            }
                        }
                        // Deduplicate repeated step titles, keeping the latest status
                        val byTitle = LinkedHashMap<String, Triple<String, String, String?>>()
                        for (item in raw) {
                            byTitle[item.first] = item
                        }
                        byTitle.values.toList().takeLast(10)
                    }
                    val headerLabel = remember(statusBanner, activeTaskTarget, wsLiveSteps) {
                        val latestStep = wsLiveSteps.lastOrNull()
                        val raw = statusBanner.orEmpty().trim()
                        when {
                            latestStep != null -> latestStep.title + (if (latestStep.detail.isNotBlank()) " · ${latestStep.detail}" else "")
                            raw.isNotBlank() -> raw
                            activeTaskTarget == "pc_worker" -> "Executing on PC..."
                            else -> "Thinking..."
                        }
                    }
                    Surface(
                        color = Color(0xFF101829),
                        shape = RoundedCornerShape(14.dp),
                        border = BorderStroke(1.dp, Color(0x4438BDF8)),
                        modifier = Modifier
                            .fillMaxWidth()
                            .animateContentSize()
                    ) {
                        Column(modifier = Modifier.padding(horizontal = 12.dp, vertical = 10.dp)) {
                            Row(
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.SpaceBetween,
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .clickable(enabled = mergedSteps.isNotEmpty()) {
                                        detailsExpanded = !detailsExpanded
                                    }
                            ) {
                                Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.weight(1f)) {
                                    Text(
                                        text = "✦",
                                        color = Color(0xFF7DD3FC).copy(alpha = alpha),
                                        fontSize = 14.sp,
                                        fontWeight = FontWeight.Bold
                                    )
                                    Spacer(modifier = Modifier.width(8.dp))
                                    Text(
                                        text = headerLabel,
                                        color = Color(0xFF93C5FD).copy(alpha = alpha),
                                        fontSize = 12.sp,
                                        fontStyle = FontStyle.Italic,
                                        maxLines = 1
                                    )
                                }
                                Row(verticalAlignment = Alignment.CenterVertically) {
                                    if (isBusy || phoneTaskRunning) {
                                        Text(
                                            text = "${activeElapsedSec}s",
                                            color = Color(0xFFFBBF24),
                                            fontSize = 10.sp,
                                            fontFamily = FontFamily.Monospace
                                        )
                                        Spacer(modifier = Modifier.width(6.dp))
                                    }
                                    if (mergedSteps.isNotEmpty()) {
                                        Text(
                                            text = if (detailsExpanded) "▲" else "▼ ${mergedSteps.size}",
                                            color = JarvisTextSecondary,
                                            fontSize = 10.sp,
                                            modifier = Modifier.padding(end = 6.dp)
                                        )
                                    }
                                    IconButton(
                                        onClick = {
                                            cancelAll()
                                            wsClient?.clearSteps()
                                        },
                                        modifier = Modifier.size(28.dp)
                                    ) {
                                        Canvas(modifier = Modifier.size(12.dp)) {
                                            drawRoundRect(
                                                color = JarvisRed,
                                                cornerRadius = CornerRadius(3f, 3f)
                                            )
                                        }
                                    }
                                }
                            }
                            if (detailsExpanded && mergedSteps.isNotEmpty()) {
                                Spacer(modifier = Modifier.height(6.dp))
                                mergedSteps.forEach { (title, stStatus, approvalJobId) ->
                                    val isDone = stStatus == "done" || stStatus == "completed"
                                    Row(
                                        verticalAlignment = Alignment.CenterVertically,
                                        modifier = Modifier
                                            .fillMaxWidth()
                                            .padding(vertical = 2.dp)
                                    ) {
                                        Text(
                                            text = if (isDone) "✓" else "●",
                                            color = if (isDone) JarvisGreen else JarvisCyan,
                                            fontSize = 11.sp,
                                            fontWeight = FontWeight.Bold
                                        )
                                        Spacer(modifier = Modifier.width(6.dp))
                                        Text(
                                            text = title,
                                            color = if (isDone) JarvisTextSecondary else JarvisTextPrimary,
                                            fontSize = 11.sp,
                                            modifier = Modifier.weight(1f)
                                        )
                                    }
                                    if (approvalJobId != null) {
                                        Row(
                                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                                            modifier = Modifier.padding(start = 18.dp, top = 4.dp, bottom = 4.dp)
                                        ) {
                                            Button(
                                                onClick = { onApproveJob(approvalJobId) },
                                                colors = ButtonDefaults.buttonColors(containerColor = JarvisGreen),
                                                modifier = Modifier.height(28.dp)
                                            ) {
                                                Text("Approve", fontSize = 10.sp, color = Color.Black)
                                            }
                                            OutlinedButton(
                                                onClick = { onRejectJob(approvalJobId) },
                                                border = BorderStroke(1.dp, JarvisRed),
                                                modifier = Modifier.height(28.dp)
                                            ) {
                                                Text("Reject", fontSize = 10.sp, color = JarvisRed)
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // Gemini-style auto-expanding composer bar (Attach + Multiline TextBox + Mic & Stop/Send icons inside the same pill)
        Surface(
            color = Color(0xF00B1220),
            modifier = Modifier
                .fillMaxWidth()
                .navigationBarsPadding()
                .animateContentSize()
        ) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 10.dp, vertical = 8.dp)
            ) {
                if (isListening || isSpeaking || liveSessionActive) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 6.dp, vertical = 4.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(
                            text = when {
                                isListening && partialText.isNotBlank() -> partialText
                                isListening -> "Listening ($ttsLocale)..."
                                isSpeaking -> "Speaking ($ttsLocale)..."
                                else -> "Live voice active"
                            },
                            color = JarvisCyan,
                            fontStyle = FontStyle.Italic,
                            fontSize = 12.sp,
                            modifier = Modifier.weight(1f)
                        )
                        if (lastReply.isNotBlank() && isSpeaking) {
                            IconButton(onClick = { speech.stopSpeaking() }, modifier = Modifier.size(24.dp)) {
                                Canvas(modifier = Modifier.size(11.dp)) {
                                    drawRoundRect(color = JarvisRed, cornerRadius = CornerRadius(3f, 3f))
                                }
                            }
                        }
                    }
                }

                if (attachedFiles.isNotEmpty()) {
                    Column(
                        verticalArrangement = Arrangement.spacedBy(4.dp),
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(bottom = 6.dp)
                    ) {
                        attachedFiles.forEachIndexed { idx, af ->
                            Row(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .background(Color(0xFF152038), RoundedCornerShape(12.dp))
                                    .border(0.5.dp, JarvisCyan, RoundedCornerShape(12.dp))
                                    .padding(horizontal = 10.dp, vertical = 4.dp),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Text(
                                    text = "📎 ${af.name} (${(af.bytes.size / 1024).coerceAtLeast(1)} KB)",
                                    color = JarvisCyan,
                                    fontSize = 11.sp,
                                    modifier = Modifier.weight(1f)
                                )
                                IconButton(onClick = { attachedFiles.removeAt(idx) }, modifier = Modifier.size(24.dp)) {
                                    Icon(Icons.Filled.Close, contentDescription = "Remove attachment", tint = JarvisRed, modifier = Modifier.size(15.dp))
                                }
                            }
                        }
                    }
                }

                Surface(
                    color = Color(0xFF1B2232),
                    shape = RoundedCornerShape(28.dp),
                    border = BorderStroke(
                        1.dp,
                        if (isListening || liveSessionActive) JarvisCyan else Color(0x337DD3FC)
                    ),
                    modifier = Modifier
                        .fillMaxWidth()
                        .animateContentSize()
                ) {
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 8.dp, vertical = 4.dp)
                    ) {
                        Box {
                            IconButton(
                                onClick = { showAttachMenu = true },
                                enabled = !isBusy,
                                modifier = Modifier.size(44.dp)
                            ) {
                                Icon(
                                    imageVector = Icons.Filled.Add,
                                    contentDescription = "Attach",
                                    tint = Color(0xFF93C5FD),
                                    modifier = Modifier.size(24.dp)
                                )
                            }
                            DropdownMenu(
                                expanded = showAttachMenu,
                                onDismissRequest = { showAttachMenu = false }
                            ) {
                                DropdownMenuItem(
                                    text = { Text("Pick Image / PDF / Doc") },
                                    onClick = {
                                        showAttachMenu = false
                                        filePickerLauncher.launch(
                                            arrayOf(
                                                "image/*",
                                                "application/pdf",
                                                "text/*",
                                                "application/vnd.openxmlformats-officedocument.*"
                                            )
                                        )
                                    }
                                )
                                DropdownMenuItem(
                                    text = { Text("Take Photo") },
                                    onClick = {
                                        showAttachMenu = false
                                        runCatching {
                                            val camDir = java.io.File(context.cacheDir, "camera").apply { mkdirs() }
                                            val photoFile = java.io.File(camDir, "capture_${System.currentTimeMillis()}.jpg")
                                            val uri = androidx.core.content.FileProvider.getUriForFile(
                                                context,
                                                "${context.packageName}.fileprovider",
                                                photoFile
                                            )
                                            pendingCameraFile = photoFile
                                            pendingCameraUri = uri
                                            cameraLauncher.launch(uri)
                                        }.onFailure {
                                            statusBanner = "Camera launch failed: ${it.message}"
                                        }
                                    }
                                )
                            }
                        }

                        OutlinedTextField(
                            value = inputBox,
                            onValueChange = { inputBox = it },
                            modifier = Modifier
                                .weight(1f)
                                .animateContentSize(),
                            placeholder = {
                                Text(
                                    "Ask B.R.O...",
                                    fontSize = 14.sp,
                                    color = JarvisTextSecondary
                                )
                            },
                            singleLine = false,
                            minLines = 1,
                            maxLines = 5,
                            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Default),
                            colors = OutlinedTextFieldDefaults.colors(
                                focusedBorderColor = Color.Transparent,
                                unfocusedBorderColor = Color.Transparent,
                                focusedContainerColor = Color.Transparent,
                                unfocusedContainerColor = Color.Transparent,
                                focusedTextColor = JarvisTextPrimary,
                                unfocusedTextColor = JarvisTextPrimary
                            )
                        )

                        // Non-overlapping Mic vs Stop vs Send controls
                        val isVoiceActive = isListening || liveSessionActive
                        val canStop = isBusy || phoneTaskRunning || isVoiceActive || isSpeaking

                        if (isVoiceActive) {
                            // While listening, show a single clear red Stop button (no Mic/Stop overlap)
                            IconButton(
                                onClick = { cancelAll() },
                                modifier = Modifier
                                    .size(44.dp)
                                    .background(Color(0x33EF4444), CircleShape)
                            ) {
                                Canvas(modifier = Modifier.size(16.dp)) {
                                    drawRoundRect(
                                        color = JarvisRed,
                                        cornerRadius = CornerRadius(4f, 4f)
                                    )
                                }
                            }
                        } else {
                            // Mic icon button
                            IconButton(
                                onClick = {
                                    val granted = ContextCompat.checkSelfPermission(
                                        context,
                                        Manifest.permission.RECORD_AUDIO
                                    ) == PackageManager.PERMISSION_GRANTED
                                    if (granted) {
                                        if (vadModeEnabled) {
                                            liveSessionActive = true
                                            speech.startVadLoop(isBusyProvider = { isBusy }) { wav -> submitAudio(wav) }
                                        } else {
                                            if (liveConvEnabled) liveSessionActive = true
                                            startOfflineOrSystemStt()
                                        }
                                    } else {
                                        micPermLauncher.launch(Manifest.permission.RECORD_AUDIO)
                                    }
                                },
                                modifier = Modifier.size(44.dp)
                            ) {
                                val micTint = Color(0xFF93C5FD)
                                Canvas(modifier = Modifier.size(22.dp)) {
                                    val w = size.width
                                    val h = size.height
                                    drawRoundRect(
                                        color = micTint,
                                        topLeft = Offset(w * 0.34f, h * 0.12f),
                                        size = Size(w * 0.32f, h * 0.46f),
                                        cornerRadius = CornerRadius(w * 0.16f, w * 0.16f)
                                    )
                                    drawArc(
                                        color = micTint,
                                        startAngle = 0f,
                                        sweepAngle = 180f,
                                        useCenter = false,
                                        topLeft = Offset(w * 0.20f, h * 0.28f),
                                        size = Size(w * 0.60f, h * 0.42f),
                                        style = Stroke(width = w * 0.09f, cap = StrokeCap.Round)
                                    )
                                    drawLine(
                                        color = micTint,
                                        start = Offset(w * 0.50f, h * 0.70f),
                                        end = Offset(w * 0.50f, h * 0.88f),
                                        strokeWidth = w * 0.09f,
                                        cap = StrokeCap.Round
                                    )
                                    drawLine(
                                        color = micTint,
                                        start = Offset(w * 0.32f, h * 0.88f),
                                        end = Offset(w * 0.68f, h * 0.88f),
                                        strokeWidth = w * 0.09f,
                                        cap = StrokeCap.Round
                                    )
                                }
                            }

                            if (canStop) {
                                Spacer(modifier = Modifier.width(4.dp))
                                IconButton(
                                    onClick = { cancelAll() },
                                    modifier = Modifier
                                        .size(44.dp)
                                        .background(Color(0x33EF4444), CircleShape)
                                ) {
                                    Canvas(modifier = Modifier.size(16.dp)) {
                                        drawRoundRect(
                                            color = JarvisRed,
                                            cornerRadius = CornerRadius(4f, 4f)
                                        )
                                    }
                                }
                            } else if (inputBox.isNotBlank() || attachedFiles.isNotEmpty()) {
                                Spacer(modifier = Modifier.width(4.dp))
                                IconButton(
                                    onClick = {
                                        val msg = inputBox.ifBlank {
                                            if (routeMode == BridgeRouteMode.ROUTE_PC) "show on pc monitor" else "copy to target"
                                        }
                                        submitText(msg)
                                    },
                                    modifier = Modifier
                                        .size(44.dp)
                                        .background(JarvisCyan, CircleShape)
                                ) {
                                    Icon(
                                        imageVector = Icons.AutoMirrored.Filled.Send,
                                        contentDescription = "Send",
                                        tint = Color.Black,
                                        modifier = Modifier.size(20.dp)
                                    )
                                }
                            }
                        }
                    }
                }

                // Keep Phase-2 boundary referenced cleanly
                if (false) {
                    LaunchedEffect(Unit) {
                        actionExecutor.executeLocalAction("", false, config.sessionId)
                    }
                }
            }
        }
        }

        val activeOrbDevices = remember(wsLiveSteps, phoneTaskRunning, isBusy) {
            val devs = mutableSetOf("PI", "PHONE")
            val lastDev = wsLiveSteps.lastOrNull()?.device?.uppercase().orEmpty()
            if (lastDev.contains("PC")) devs.add("PC")
            if (lastDev.contains("LAP")) devs.add("LAP")
            devs
        }
        val orbStatusText = remember(orbPhase, wsLiveSteps) {
            if (orbPhase == OrbPhase.THINKING) {
                wsLiveSteps.lastOrNull()?.title?.take(38).orEmpty()
            } else {
                ""
            }
        }
        JarvisOrbOverlay(
            phase = orbPhase,
            activeDevices = activeOrbDevices,
            statusText = orbStatusText,
            modifier = Modifier
                .align(Alignment.BottomCenter)
                .padding(bottom = 116.dp)
        )

        if (showWakeWordDialog) {
            var phraseInput by remember(showWakeWordDialog) { mutableStateOf(wakeWordPhrase) }
            var enrollSamples by remember(showWakeWordDialog) { mutableStateOf<List<FloatArray>>(emptyList()) }
            var isEnrolling by remember(showWakeWordDialog) { mutableStateOf(false) }
            var enrollMsg by remember(showWakeWordDialog) {
                mutableStateOf(
                    if (hasEnrolledVoiceprint) "Voiceprint enrolled (3 samples). Only your voice triggers wake word."
                    else "Optional: record 3 samples saying your wake phrase for Hey Google-style voice match."
                )
            }

            AlertDialog(
                onDismissRequest = { if (!isEnrolling) showWakeWordDialog = false },
                title = { Text("Custom Wake Word (Offline)", fontWeight = FontWeight.Bold) },
                text = {
                    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        OutlinedTextField(
                            value = phraseInput,
                            onValueChange = { phraseInput = it.uppercase() },
                            label = { Text("Wake Phrase (e.g. HEY BRO)") },
                            singleLine = true,
                            modifier = Modifier.fillMaxWidth()
                        )
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween,
                            modifier = Modifier.fillMaxWidth()
                        ) {
                            Text("Listen in background / locked", fontSize = 12.sp)
                            Switch(
                                checked = wakeWordEnabled,
                                onCheckedChange = { checked ->
                                    val hasMic = ContextCompat.checkSelfPermission(
                                        context,
                                        Manifest.permission.RECORD_AUDIO
                                    ) == PackageManager.PERMISSION_GRANTED
                                    if (checked && !hasMic) {
                                        enrollMsg = "Microphone permission is required."
                                        return@Switch
                                    }
                                    val clean = phraseInput.trim().ifBlank { "HEY BRO" }
                                    wakeWordPhrase = clean
                                    config.wakeWordPhrase = clean
                                    wakeWordEnabled = checked
                                    config.wakeWordEnabled = checked
                                    if (checked) {
                                        val targetBase = if (routeMode == BridgeRouteMode.ROUTE_PC) config.pcUrl else config.piUrl
                                        val targetAgentName = if (routeMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro"
                                        BroLiveService.startWakeWord(
                                            context = context,
                                            baseHttpUrl = targetBase,
                                            token = config.pcAgentToken,
                                            sessionId = config.sessionId,
                                            targetAgent = targetAgentName
                                        )
                                    } else {
                                        BroLiveService.stopWakeWord(context)
                                    }
                                }
                            )
                        }
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween,
                            modifier = Modifier.fillMaxWidth()
                        ) {
                            Text("Only My Voice (Voice Match)", fontSize = 12.sp)
                            Switch(
                                checked = wakeVoiceMatchEnabled,
                                enabled = hasEnrolledVoiceprint,
                                onCheckedChange = { checked ->
                                    wakeVoiceMatchEnabled = checked
                                    config.wakeWordVoiceMatchEnabled = checked
                                }
                            )
                        }
                        Text(enrollMsg, fontSize = 11.sp, color = JarvisTextSecondary)
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            OutlinedButton(
                                enabled = !isEnrolling && enrollSamples.size < 3,
                                onClick = {
                                    val hasMic = ContextCompat.checkSelfPermission(
                                        context,
                                        Manifest.permission.RECORD_AUDIO
                                    ) == PackageManager.PERMISSION_GRANTED
                                    if (!hasMic) {
                                        enrollMsg = "Microphone permission is required."
                                        return@OutlinedButton
                                    }
                                    if (broWakeListening) BroLiveService.stopWakeWord(context)
                                    isEnrolling = true
                                    val nextIdx = enrollSamples.size + 1
                                    enrollMsg = "Listening ($nextIdx/3)... Speak \"${phraseInput.trim().ifBlank { "HEY BRO" }}\" now!"
                                    BroWakeWordEngine.recordEnrollmentSample { vp ->
                                        scope.launch {
                                            isEnrolling = false
                                            if (vp == null) {
                                                enrollMsg = "Too quiet — tap again and speak clearly ($nextIdx/3)."
                                            } else {
                                                val updated = enrollSamples + vp
                                                enrollSamples = updated
                                                if (updated.size >= 3) {
                                                    val avg = BroWakeWordEngine.averageVoiceprints(updated)
                                                    if (avg != null) {
                                                        config.wakeWordVoiceprint = BroWakeWordEngine.serializeVoiceprint(avg)
                                                        config.wakeWordVoiceMatchEnabled = true
                                                        hasEnrolledVoiceprint = true
                                                        wakeVoiceMatchEnabled = true
                                                        enrollMsg = "3/3 samples saved! Voice Match enabled."
                                                    }
                                                } else {
                                                    enrollMsg = "Saved ${updated.size}/3. Tap Record again for sample ${updated.size + 1}/3."
                                                }
                                            }
                                        }
                                    }
                                }
                            ) {
                                Text(
                                    if (isEnrolling) "Recording..." else "Record (${enrollSamples.size}/3)",
                                    fontSize = 11.sp
                                )
                            }
                            if (hasEnrolledVoiceprint) {
                                TextButton(onClick = {
                                    config.wakeWordVoiceprint = ""
                                    config.wakeWordVoiceMatchEnabled = false
                                    hasEnrolledVoiceprint = false
                                    wakeVoiceMatchEnabled = false
                                    enrollSamples = emptyList()
                                    enrollMsg = "Voiceprint cleared."
                                }) {
                                    Text("Clear Voice", fontSize = 11.sp)
                                }
                            }
                        }
                    }
                },
                confirmButton = {
                    TextButton(
                        enabled = !isEnrolling,
                        onClick = {
                            val clean = phraseInput.trim().ifBlank { "HEY BRO" }
                            wakeWordPhrase = clean
                            config.wakeWordPhrase = clean
                            if (wakeWordEnabled) {
                                val targetBase = if (routeMode == BridgeRouteMode.ROUTE_PC) config.pcUrl else config.piUrl
                                val targetAgentName = if (routeMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro"
                                BroLiveService.startWakeWord(
                                    context = context,
                                    baseHttpUrl = targetBase,
                                    token = config.pcAgentToken,
                                    sessionId = config.sessionId,
                                    targetAgent = targetAgentName
                                )
                            }
                            showWakeWordDialog = false
                        }
                    ) {
                        Text("Save")
                    }
                },
                dismissButton = {
                    TextButton(enabled = !isEnrolling, onClick = { showWakeWordDialog = false }) {
                        Text("Close")
                    }
                }
            )
        }

        if (showPiSshDialog) {
            AlertDialog(
                onDismissRequest = { if (!piSshBusy) showPiSshDialog = false },
                containerColor = Color(0xFF0D1526),
                title = {
                    Text(
                        "Pi SSH Recovery (${config.piSshUser}@${config.piSshHost})",
                        color = JarvisCyan,
                        fontSize = 14.sp,
                        fontWeight = FontWeight.Bold
                    )
                },
                text = {
                    Column {
                        Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                            OutlinedButton(
                                enabled = !piSshBusy,
                                onClick = {
                                    piSshBusy = true
                                    piSshOutput = "Checking bro-pi.service..."
                                    scope.launch {
                                        val res = piSsh.checkStatus()
                                        piSshOutput = if (res.ok) res.output else "Error: ${res.error}\n${res.output}"
                                        piSshBusy = false
                                    }
                                }
                            ) { Text("Status", fontSize = 11.sp) }

                            OutlinedButton(
                                enabled = !piSshBusy,
                                onClick = {
                                    piSshBusy = true
                                    piSshOutput = "Restarting bro-pi.service..."
                                    scope.launch {
                                        val res = piSsh.restartPiAgent()
                                        piSshOutput = if (res.ok) {
                                            refreshHealthAndContext()
                                            "Restarted:\n${res.output}"
                                        } else {
                                            "Error: ${res.error}\n${res.output}"
                                        }
                                        piSshBusy = false
                                    }
                                }
                            ) { Text("Restart Pi", fontSize = 11.sp) }

                            OutlinedButton(
                                enabled = !piSshBusy,
                                onClick = {
                                    piSshBusy = true
                                    piSshOutput = "Fetching journalctl logs..."
                                    scope.launch {
                                        val res = piSsh.fetchLogs(40)
                                        piSshOutput = if (res.ok) res.output else "Error: ${res.error}\n${res.output}"
                                        piSshBusy = false
                                    }
                                }
                            ) { Text("Logs", fontSize = 11.sp) }
                        }
                        Spacer(modifier = Modifier.height(10.dp))
                        Box(
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(220.dp)
                                .background(Color(0xFF060B14), RoundedCornerShape(8.dp))
                                .border(1.dp, Color(0x3300E5FF), RoundedCornerShape(8.dp))
                                .padding(8.dp)
                                .verticalScroll(rememberScrollState())
                        ) {
                            Text(
                                text = piSshOutput,
                                color = JarvisTextPrimary,
                                fontFamily = FontFamily.Monospace,
                                fontSize = 10.sp
                            )
                        }
                    }
                },
                confirmButton = {
                    TextButton(
                        enabled = !piSshBusy,
                        onClick = { showPiSshDialog = false }
                    ) {
                        Text("Close", color = JarvisCyan)
                    }
                }
            )
        }

        if (showAudioTuningDialog) {
            AlertDialog(
                onDismissRequest = { showAudioTuningDialog = false },
                containerColor = Color(0xFF0E1729),
                title = { Text("Mic & Noise Calibration", color = JarvisCyan, fontSize = 16.sp) },
                text = {
                    Column(modifier = Modifier.verticalScroll(rememberScrollState())) {
                        Text(
                            text = "Ambient Noise: $ambientRms RMS · Threshold: $activeSpeechThr RMS",
                            color = JarvisTextPrimary,
                            fontSize = 12.sp,
                            fontFamily = FontFamily.Monospace
                        )
                        Spacer(modifier = Modifier.height(8.dp))
                        OutlinedButton(
                            onClick = {
                                speech.calibrateNow { med, thr ->
                                    statusBanner = "Calibrated: ambient=${med} RMS, threshold=${thr} RMS"
                                }
                            },
                            border = BorderStroke(1.dp, JarvisCyan),
                            modifier = Modifier.fillMaxWidth()
                        ) {
                            Text("Calibrate Ambient Noise Now", fontSize = 12.sp, color = JarvisCyan)
                        }
                        Spacer(modifier = Modifier.height(10.dp))
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text("Manual Noise Floor Override", color = JarvisTextPrimary, fontSize = 12.sp)
                                Text(
                                    if (vadManualFloorEnabled) "Locked to manual RMS" else "Auto-calibrates every session",
                                    color = JarvisTextSecondary,
                                    fontSize = 10.sp
                                )
                            }
                            Switch(
                                checked = vadManualFloorEnabled,
                                onCheckedChange = {
                                    vadManualFloorEnabled = it
                                    config.vadManualFloorEnabled = it
                                }
                            )
                        }
                        if (vadManualFloorEnabled) {
                            Text(
                                "Manual Floor: ${vadManualFloorRms.toInt()} RMS",
                                color = JarvisCyan,
                                fontSize = 11.sp
                            )
                            Slider(
                                value = vadManualFloorRms,
                                onValueChange = {
                                    vadManualFloorRms = it
                                    config.vadManualFloorRms = it
                                },
                                valueRange = 80f..1500f
                            )
                        } else {
                            Text(
                                "Sensitivity Multiplier: ${"%.1f".format(vadSensitivityFactor)}x (lower = picks up further speech)",
                                color = JarvisCyan,
                                fontSize = 11.sp
                            )
                            Slider(
                                value = vadSensitivityFactor,
                                onValueChange = {
                                    vadSensitivityFactor = it
                                    config.vadSensitivityFactor = it
                                },
                                valueRange = 1.2f..4.0f
                            )
                        }
                        Spacer(modifier = Modifier.height(6.dp))
                        Text(
                            "Sentence End Silence Wait: ${speechSilenceMs} ms",
                            color = JarvisCyan,
                            fontSize = 11.sp
                        )
                        Slider(
                            value = speechSilenceMs.toFloat(),
                            onValueChange = {
                                val v = it.toInt()
                                speechSilenceMs = v
                                config.speechSilenceCutoffMs = v
                            },
                            valueRange = 800f..3500f
                        )
                        Spacer(modifier = Modifier.height(6.dp))
                        Text(
                            "Barge-In Noise Rejection: ${"%.1f".format(bargeInFactor)}x (higher = fewer false interrupts)",
                            color = JarvisCyan,
                            fontSize = 11.sp
                        )
                        Slider(
                            value = bargeInFactor,
                            onValueChange = {
                                bargeInFactor = it
                                config.bargeInSensitivityFactor = it
                            },
                            valueRange = 1.5f..4.0f
                        )
                    }
                },
                dismissButton = {
                    TextButton(onClick = {
                        vadSensitivityFactor = 2.0f
                        vadManualFloorEnabled = false
                        vadManualFloorRms = 260f
                        speechSilenceMs = 1800
                        bargeInFactor = 2.4f
                        config.vadSensitivityFactor = 2.0f
                        config.vadManualFloorEnabled = false
                        config.vadManualFloorRms = 260f
                        config.speechSilenceCutoffMs = 1800
                        config.bargeInSensitivityFactor = 2.4f
                    }) {
                        Text("Reset", color = JarvisTextSecondary)
                    }
                },
                confirmButton = {
                    TextButton(onClick = { showAudioTuningDialog = false }) {
                        Text("Done", color = JarvisCyan)
                    }
                }
            )
        }
    }
}

@Composable
private fun StatusPill(label: String, status: NodeStatus) {
    val dotColor = when (status) {
        NodeStatus.ONLINE -> JarvisGreen
        NodeStatus.OFFLINE, NodeStatus.AUTH_ERROR -> JarvisRed
        NodeStatus.CHECKING -> JarvisCyan
        NodeStatus.UNKNOWN -> JarvisTextSecondary
    }
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier
            .clip(RoundedCornerShape(999.dp))
            .background(Color(0xFF152038))
            .border(0.5.dp, Color(0x3300E5FF), RoundedCornerShape(999.dp))
            .padding(horizontal = 8.dp, vertical = 4.dp)
    ) {
        Box(
            modifier = Modifier
                .size(7.dp)
                .clip(CircleShape)
                .background(dotColor)
        )
        Spacer(modifier = Modifier.width(5.dp))
        Text(label, fontSize = 10.sp, color = JarvisTextPrimary, fontFamily = FontFamily.Monospace)
    }
}
