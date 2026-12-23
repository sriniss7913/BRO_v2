package com.example.bro.bridge

import android.content.Intent
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.DrawerValue
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.ModalDrawerSheet
import androidx.compose.material3.ModalNavigationDrawer
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberDrawerState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.foundation.text.ClickableText
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.bro.ui.theme.JarvisCyan
import com.example.bro.ui.theme.JarvisGreen
import com.example.bro.ui.theme.JarvisTextPrimary
import com.example.bro.ui.theme.JarvisTextSecondary
import kotlinx.coroutines.launch
import java.util.UUID

/**
 * Material 3 multi-session shell wrapping `LiveBridgeScreen` with:
 * - Left session drawer (`New Chat`, search, synced `/sessions`)
 * - Zero-rebuild `BrainSyncManager` (`context.filesDir/brain/`)
 * - Live WebSocket `ActionStepsCard` (`/ws/phone`)
 * - `LogsDrawerDialog` (`System & Logs`)
 */
@Composable
fun ChatScreen(
    config: BridgeConfig,
    phoneTaskRunning: Boolean = false,
    phoneTaskReply: Pair<Long, String>? = null,
    onTriggerPhoneTask: (String) -> Unit = {},
    onCancelPhoneTask: () -> Unit = {},
    modifier: Modifier = Modifier
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val drawerState = rememberDrawerState(initialValue = DrawerValue.Closed)

    val brainSync = remember { BrainSyncManager(context, config) }
    val wsClient = remember { PiHubWsClientHolder.get(context, config) }

    val wsConnected by wsClient.connected.collectAsState()
    val liveSteps by wsClient.liveSteps.collectAsState()
    val brainTick by wsClient.brainUpdatedTick.collectAsState()
    val brainVersion by brainSync.brainVersion.collectAsState()
    val planEvent by wsClient.planEvent.collectAsState()
    val latestReminder by ReminderAlarmScheduler.latestReminder.collectAsState()
    var activeReminderBanner by remember { mutableStateOf<ReminderAlertEvent?>(null) }

    LaunchedEffect(latestReminder) {
        if (latestReminder != null) {
            activeReminderBanner = latestReminder
        }
    }

    var activeSessionId by remember { mutableStateOf(config.sessionId) }
    var sessions by remember { mutableStateOf<List<SessionSummary>>(emptyList()) }
    var searchQuery by remember { mutableStateOf("") }
    var selectedCategory by remember { mutableStateOf("All") }
    var renamingSession by remember { mutableStateOf<SessionSummary?>(null) }
    var healthSnap by remember { mutableStateOf(PiHealthSnapshot()) }
    var todayGlance by remember { mutableStateOf(TodayGlanceData()) }
    var activeBatch by remember { mutableStateOf<BatchJobInfo?>(null) }
    var showLogsDialog by remember { mutableStateOf(false) }

    fun refreshSessionsAndBrain() {
        scope.launch {
            brainSync.syncFromPi()
            sessions = wsClient.fetchSessions()
            healthSnap = wsClient.fetchHealthSnapshot()
            todayGlance = wsClient.fetchTodayGlance()
            val batches = wsClient.fetchBatches(limit = 3)
            activeBatch = batches.firstOrNull { it.status == "running" }
        }
    }

    LaunchedEffect(Unit) {
        while (true) {
            healthSnap = wsClient.fetchHealthSnapshot()
            todayGlance = wsClient.fetchTodayGlance()
            val batches = wsClient.fetchBatches(limit = 3)
            activeBatch = batches.firstOrNull { it.status == "running" }
            kotlinx.coroutines.delay(if (activeBatch != null) 10_000L else 30_000L)
        }
    }

    LaunchedEffect(Unit) {
        PiHubKeepAliveService.start(context)
        BrainSyncManager.schedulePeriodicSync(context)
        PhoneFileIndexer.scheduleDailyIndex(context)
        AccessibilityWatchdog.ensureAccessibilityEnabled(context)
        wsClient.connect()
        refreshSessionsAndBrain()
        if (config.wakeWordEnabled) {
            val baseHttp = if (config.routeMode == BridgeRouteMode.ROUTE_PC) config.pcUrl else config.piUrl
            val targetAg = if (config.routeMode == BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro"
            BroLiveService.startWakeWord(
                context = context,
                baseHttpUrl = baseHttp,
                token = config.pcAgentToken,
                sessionId = config.sessionId,
                targetAgent = targetAg
            )
        }
    }

    LaunchedEffect(wsConnected) {
        if (wsConnected) refreshSessionsAndBrain()
    }

    LaunchedEffect(drawerState.isOpen) {
        if (drawerState.isOpen) refreshSessionsAndBrain()
    }

        LaunchedEffect(brainTick) {
        if (brainTick > 0) {
            brainSync.syncFromPi()
        }
    }

    val openLogsTick by BridgeUiBus.openLogsTick.collectAsState()
    LaunchedEffect(openLogsTick) {
        if (openLogsTick > 0) showLogsDialog = true
    }
    val syncBrainTick by BridgeUiBus.syncBrainTick.collectAsState()
    LaunchedEffect(syncBrainTick) {
        if (syncBrainTick > 0) refreshSessionsAndBrain()
    }
    val openDrawerTick by BridgeUiBus.openDrawerTick.collectAsState()
    LaunchedEffect(openDrawerTick) {
        if (openDrawerTick > 0) drawerState.open()
    }

    DisposableEffect(Unit) {
        onDispose {
            EdgeGlowOverlay.setActive(context, false)
        }
    }

    LaunchedEffect(phoneTaskRunning) {
        EdgeGlowOverlay.setActive(context, phoneTaskRunning, EdgeGlowOverlay.Mode.GOLD_RED)
    }

    ModalNavigationDrawer(
        drawerState = drawerState,
        drawerContent = {
            ModalDrawerSheet(
                drawerContainerColor = Color(0xFF09101E),
                modifier = Modifier.width(290.dp)
            ) {
                Column(
                    modifier = Modifier
                        .fillMaxHeight()
                        .padding(12.dp)
                ) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(
                            text = "B.R.O. SESSIONS",
                            color = JarvisCyan,
                            fontSize = 14.sp,
                            fontWeight = FontWeight.Bold,
                            fontFamily = FontFamily.Monospace
                        )
                        Button(
                            onClick = {
                                val nextId = "s24-${UUID.randomUUID().toString().take(8)}"
                                config.sessionId = nextId
                                activeSessionId = nextId
                                wsClient.clearSteps()
                                scope.launch {
                                    drawerState.close()
                                    sessions = wsClient.fetchSessions()
                                }
                            },
                            colors = ButtonDefaults.buttonColors(containerColor = JarvisCyan)
                        ) {
                            Text("+ New Chat", color = Color.Black, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                        }
                    }

                    Spacer(modifier = Modifier.height(10.dp))
                    OutlinedTextField(
                        value = searchQuery,
                        onValueChange = { searchQuery = it },
                        placeholder = { Text("Search sessions...", fontSize = 12.sp, color = JarvisTextSecondary) },
                        singleLine = true,
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = JarvisCyan,
                            unfocusedBorderColor = Color(0x3300E5FF),
                            focusedTextColor = JarvisTextPrimary,
                            unfocusedTextColor = JarvisTextPrimary
                        ),
                        modifier = Modifier.fillMaxWidth()
                    )

                    Spacer(modifier = Modifier.height(8.dp))
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .horizontalScroll(rememberScrollState()),
                        horizontalArrangement = Arrangement.spacedBy(5.dp)
                    ) {
                        listOf("All", "Dev", "PA", "Finance", "Health", "Files").forEach { cat ->
                            val sel = selectedCategory == cat
                            Surface(
                                color = if (sel) JarvisCyan else Color(0xFF142038),
                                shape = RoundedCornerShape(999.dp),
                                modifier = Modifier.clickable { selectedCategory = cat }
                            ) {
                                Text(
                                    text = cat,
                                    color = if (sel) Color.Black else JarvisTextSecondary,
                                    fontSize = 10.sp,
                                    fontWeight = if (sel) FontWeight.Bold else FontWeight.Normal,
                                    modifier = Modifier.padding(horizontal = 8.dp, vertical = 3.dp)
                                )
                            }
                        }
                    }

                    Spacer(modifier = Modifier.height(8.dp))
                    HorizontalDivider(color = Color(0x2200E5FF))
                    Spacer(modifier = Modifier.height(8.dp))

                    val filtered = remember(sessions, searchQuery, selectedCategory, activeSessionId) {
                        val base = if (sessions.any { it.sessionId == activeSessionId }) sessions
                        else listOf(SessionSummary(activeSessionId, "New Chat", "", "")) + sessions
                        base.filter { s ->
                            val catOk = selectedCategory == "All" ||
                                s.category.equals(selectedCategory, ignoreCase = true) ||
                                s.title.startsWith("$selectedCategory ", ignoreCase = true)
                            val qOk = searchQuery.isBlank() ||
                                s.title.contains(searchQuery, ignoreCase = true) ||
                                s.sessionId.contains(searchQuery, ignoreCase = true) ||
                                s.rollingSummary.contains(searchQuery, ignoreCase = true)
                            catOk && qOk
                        }
                    }

                    LazyColumn(
                        modifier = Modifier.weight(1f),
                        verticalArrangement = Arrangement.spacedBy(6.dp)
                    ) {
                        items(filtered, key = { it.sessionId }) { sess ->
                            val selected = sess.sessionId == activeSessionId
                            Surface(
                                color = if (selected) Color(0xFF152946) else Color(0xFF0E1729),
                                shape = RoundedCornerShape(10.dp),
                                border = BorderStroke(
                                    0.8.dp,
                                    if (selected) JarvisCyan else Color(0x2200E5FF)
                                ),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .clickable {
                                        config.sessionId = sess.sessionId
                                        activeSessionId = sess.sessionId
                                        scope.launch { drawerState.close() }
                                    }
                            ) {
                                Row(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .padding(horizontal = 10.dp, vertical = 8.dp),
                                    verticalAlignment = Alignment.CenterVertically,
                                    horizontalArrangement = Arrangement.SpaceBetween
                                ) {
                                    Column(modifier = Modifier.weight(1f)) {
                                        Text(
                                            text = sess.title.ifBlank { sess.sessionId },
                                            color = if (selected) JarvisCyan else JarvisTextPrimary,
                                            fontSize = 13.sp,
                                            fontWeight = FontWeight.SemiBold,
                                            maxLines = 1,
                                            overflow = TextOverflow.Ellipsis
                                        )
                                        Text(
                                            text = sess.sessionId,
                                            color = JarvisTextSecondary,
                                            fontSize = 10.sp,
                                            fontFamily = FontFamily.Monospace
                                        )
                                        if (sess.rollingSummary.isNotBlank()) {
                                            Text(
                                                text = sess.rollingSummary,
                                                color = JarvisTextSecondary,
                                                fontSize = 10.sp,
                                                maxLines = 1,
                                                overflow = TextOverflow.Ellipsis
                                            )
                                        }
                                    }
                                    TextButton(
                                        onClick = { renamingSession = sess },
                                        modifier = Modifier.width(30.dp)
                                    ) {
                                        Text("✎", color = JarvisCyan, fontSize = 13.sp)
                                    }
                                    TextButton(
                                        onClick = {
                                            scope.launch {
                                                wsClient.deleteSession(sess.sessionId)
                                                BridgeDatabase.get(context).turnDao().deleteSessionTurns(sess.sessionId)
                                                val updated = wsClient.fetchSessions()
                                                sessions = updated
                                                if (sess.sessionId == activeSessionId) {
                                                    val next = updated.firstOrNull()?.sessionId
                                                        ?: "s24-${UUID.randomUUID().toString().take(8)}"
                                                    config.sessionId = next
                                                    activeSessionId = next
                                                }
                                            }
                                        },
                                        modifier = Modifier.width(34.dp)
                                    ) {
                                        Text("✕", color = Color(0xFFFCA5A5), fontSize = 13.sp)
                                    }
                                }
                            }
                        }
                    }

                    HorizontalDivider(color = Color(0x2200E5FF))
                    Spacer(modifier = Modifier.height(6.dp))
                    Text(
                        text = "Brain: ${brainSync.cachedFiles.collectAsState().value.size} files · ${brainVersion.take(10)}",
                        color = JarvisTextSecondary,
                        fontSize = 10.sp,
                        fontFamily = FontFamily.Monospace
                    )
                }
            }
        },
        modifier = modifier
    ) {
        Column(modifier = Modifier.fillMaxSize()) {
            DeviceStatusPillsRow(
                piOnline = healthSnap.piOnline,
                wsConnected = wsConnected,
                pcOnline = healthSnap.pcOnline,
                lapOnline = healthSnap.lapOnline,
                activeProvider = healthSnap.activeProvider,
                onReconnectWs = { wsClient.connect() },
                onSwitchModel = {
                    val order = listOf("deepseek", "gemini", "nvidia")
                    val curIdx = order.indexOf(healthSnap.activeProvider.lowercase())
                    val nextProv = order[(curIdx + 1) % order.size]
                    scope.launch {
                        if (wsClient.switchModelProvider(nextProv)) {
                            healthSnap = healthSnap.copy(activeProvider = nextProv)
                        }
                    }
                }
            )
            TodayGlanceStrip(data = todayGlance)
            activeBatch?.let { batch ->
                BatchProgressBanner(
                    batch = batch,
                    onStop = { bid ->
                        scope.launch {
                            wsClient.stopBatch(bid)
                            activeBatch = wsClient.fetchBatches(limit = 3).firstOrNull { it.status == "running" }
                        }
                    }
                )
            }
            if (activeReminderBanner != null) {
                val rem = activeReminderBanner!!
                Surface(
                    color = Color(0xFF14223B),
                    border = BorderStroke(0.8.dp, JarvisCyan),
                    shape = RoundedCornerShape(10.dp),
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 12.dp, vertical = 4.dp)
                        .clickable {
                            activeReminderBanner = null
                            ReminderAlarmScheduler.dismiss(context, rem.reminderId)
                        }
                ) {
                    Row(
                        modifier = Modifier.padding(8.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(
                            text = "⏰ ${rem.title}",
                            color = JarvisTextPrimary,
                            fontSize = 11.sp,
                            modifier = Modifier.weight(1f)
                        )
                        TextButton(onClick = {
                            activeReminderBanner = null
                            ReminderAlarmScheduler.dismiss(context, rem.reminderId)
                        }) {
                            Text("Dismiss", color = JarvisCyan, fontSize = 11.sp)
                        }
                    }
                }
            }

            if (planEvent != null) {
                val planObj = planEvent!!.optJSONObject("plan")
                val title = planObj?.optString("title", "Calendar suggestion") ?: "Calendar suggestion"
                val time = planObj?.optString("event_time", "") ?: ""
                Surface(
                    color = Color(0xFF14223B),
                    border = BorderStroke(0.8.dp, JarvisCyan),
                    shape = RoundedCornerShape(10.dp),
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 12.dp, vertical = 4.dp)
                ) {
                    Row(
                        modifier = Modifier.padding(8.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(
                            text = "📅 $title ($time)",
                            color = JarvisTextPrimary,
                            fontSize = 11.sp,
                            modifier = Modifier.weight(1f)
                        )
                        TextButton(onClick = { wsClient.clearPlanEvent() }) {
                            Text("OK", color = JarvisCyan, fontSize = 11.sp)
                        }
                    }
                }
            }

            key(activeSessionId) {
                LiveBridgeScreen(
                    config = config,
                    wsClient = wsClient,
                    brainSync = brainSync,
                    wsLiveSteps = liveSteps,
                    onApproveJob = { jid -> wsClient.sendApproval(jid, true) },
                    onRejectJob = { jid -> wsClient.sendApproval(jid, false) },
                    phoneTaskRunning = phoneTaskRunning,
                    phoneTaskReply = phoneTaskReply,
                    onTriggerPhoneTask = onTriggerPhoneTask,
                    onCancelPhoneTask = {
                        wsClient.cancelPhoneUiAutomation(activeSessionId)
                        wsClient.clearSteps()
                        onCancelPhoneTask()
                    },
                    modifier = Modifier.weight(1f)
                )
            }
        }
    }

    if (showLogsDialog) {
        LogsDrawerDialog(
            wsClient = wsClient,
            onDismiss = { showLogsDialog = false }
        )
    }

    renamingSession?.let { target ->
        SessionRenameDialog(
            currentTitle = target.title.ifBlank { target.sessionId },
            onDismiss = { renamingSession = null },
            onConfirm = { newTitle ->
                val sid = target.sessionId
                renamingSession = null
                scope.launch {
                    if (wsClient.renameSession(sid, newTitle)) {
                        sessions = wsClient.fetchSessions()
                    }
                }
            }
        )
    }
}

/**
 * Rich Markdown message renderer supporting fenced code blocks with one-tap Copy,
 * Markdown tables, and copy/share actions.
 */
@Composable
fun RichMarkdownContent(
    text: String,
    modifier: Modifier = Modifier
) {
    val clipboard = LocalClipboardManager.current
    val context = LocalContext.current
    val codeBlockRe = remember { Regex("""```([a-zA-Z0-9_-]*)\n([\s\S]*?)```""") }
    val segments = remember(text) {
        val out = mutableListOf<Triple<Boolean, String, String>>()
        var cursor = 0
        for (m in codeBlockRe.findAll(text)) {
            if (m.range.first > cursor) {
                out.add(Triple(false, "", text.substring(cursor, m.range.first)))
            }
            out.add(Triple(true, m.groupValues[1], m.groupValues[2]))
            cursor = m.range.last + 1
        }
        if (cursor < text.length) {
            out.add(Triple(false, "", text.substring(cursor)))
        }
        out
    }

    Column(modifier = modifier) {
        segments.forEach { (isCode, lang, body) ->
            if (isCode) {
                Surface(
                    color = Color(0xFF0D1117),
                    shape = RoundedCornerShape(10.dp),
                    border = BorderStroke(0.6.dp, Color(0xFF30363D)),
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(vertical = 6.dp)
                ) {
                    Column {
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .background(Color(0xFF161B22))
                                .padding(horizontal = 12.dp, vertical = 6.dp),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Text(
                                text = lang.ifBlank { "code" },
                                color = Color(0xFF8B949E),
                                fontSize = 11.sp,
                                fontFamily = FontFamily.Monospace
                            )
                            Text(
                                text = "Copy",
                                color = Color(0xFF58A6FF),
                                fontSize = 11.sp,
                                fontWeight = FontWeight.Medium,
                                modifier = Modifier.clickable {
                                    clipboard.setText(AnnotatedString(body.trimEnd()))
                                }
                            )
                        }
                        Box(
                            modifier = Modifier
                                .horizontalScroll(rememberScrollState())
                                .padding(horizontal = 12.dp, vertical = 10.dp)
                        ) {
                            Text(
                                text = body.trimEnd(),
                                color = Color(0xFFE6EDF3),
                                fontSize = 12.sp,
                                lineHeight = 18.sp,
                                fontFamily = FontFamily.Monospace
                            )
                        }
                    }
                }
            } else if (body.isNotBlank()) {
                val uriHandler = LocalUriHandler.current
                val lines = remember(body) { body.replace("\r\n", "\n").lines() }
                Column(verticalArrangement = Arrangement.spacedBy(5.dp)) {
                    lines.forEach { rawLine ->
                        val trimmed = rawLine.trim()
                        if (trimmed.isEmpty()) {
                            Spacer(modifier = Modifier.height(3.dp))
                        } else if (trimmed == "---" || trimmed == "***" || trimmed == "___") {
                            HorizontalDivider(
                                color = Color(0xFF30363D),
                                modifier = Modifier.padding(vertical = 6.dp)
                            )
                        } else if (trimmed.startsWith("### ")) {
                            MarkdownInlineLine(
                                raw = trimmed.removePrefix("### ").trim(),
                                baseStyle = TextStyle(
                                    color = Color(0xFFF0F6FC),
                                    fontSize = 15.sp,
                                    lineHeight = 22.sp,
                                    fontWeight = FontWeight.SemiBold
                                ),
                                onOpenUrl = { url -> runCatching { uriHandler.openUri(url) } },
                                modifier = Modifier.padding(top = 6.dp, bottom = 1.dp)
                            )
                        } else if (trimmed.startsWith("## ")) {
                            MarkdownInlineLine(
                                raw = trimmed.removePrefix("## ").trim(),
                                baseStyle = TextStyle(
                                    color = Color(0xFFF0F6FC),
                                    fontSize = 16.5.sp,
                                    lineHeight = 24.sp,
                                    fontWeight = FontWeight.Bold
                                ),
                                onOpenUrl = { url -> runCatching { uriHandler.openUri(url) } },
                                modifier = Modifier.padding(top = 8.dp, bottom = 2.dp)
                            )
                        } else if (trimmed.startsWith("# ")) {
                            MarkdownInlineLine(
                                raw = trimmed.removePrefix("# ").trim(),
                                baseStyle = TextStyle(
                                    color = Color(0xFFFFFFFF),
                                    fontSize = 18.sp,
                                    lineHeight = 26.sp,
                                    fontWeight = FontWeight.Bold
                                ),
                                onOpenUrl = { url -> runCatching { uriHandler.openUri(url) } },
                                modifier = Modifier.padding(top = 8.dp, bottom = 3.dp)
                            )
                        } else if (
                            trimmed.startsWith("- ") ||
                            trimmed.startsWith("* ") ||
                            trimmed.startsWith("• ")
                        ) {
                            val itemText = trimmed.substring(2).trim()
                            Row(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .padding(start = 6.dp),
                                verticalAlignment = Alignment.Top
                            ) {
                                Text(
                                    text = "•",
                                    color = Color(0xFF7DD3FC),
                                    fontSize = 14.5.sp,
                                    lineHeight = 22.sp,
                                    fontWeight = FontWeight.Bold,
                                    modifier = Modifier.padding(end = 8.dp)
                                )
                                MarkdownInlineLine(
                                    raw = itemText,
                                    baseStyle = TextStyle(
                                        color = Color(0xFFE6EDF3),
                                        fontSize = 14.5.sp,
                                        lineHeight = 22.sp
                                    ),
                                    onOpenUrl = { url -> runCatching { uriHandler.openUri(url) } },
                                    modifier = Modifier.weight(1f)
                                )
                            }
                        } else if (Regex("""^\d+\.\s+""").containsMatchIn(trimmed)) {
                            val numMatch = Regex("""^(\d+\.)\s+(.*)$""").find(trimmed)
                            if (numMatch != null) {
                                Row(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .padding(start = 4.dp),
                                    verticalAlignment = Alignment.Top
                                ) {
                                    Text(
                                        text = numMatch.groupValues[1],
                                        color = Color(0xFF93C5FD),
                                        fontSize = 14.sp,
                                        lineHeight = 22.sp,
                                        fontWeight = FontWeight.SemiBold,
                                        modifier = Modifier.padding(end = 7.dp)
                                    )
                                    MarkdownInlineLine(
                                        raw = numMatch.groupValues[2].trim(),
                                        baseStyle = TextStyle(
                                            color = Color(0xFFE6EDF3),
                                            fontSize = 14.5.sp,
                                            lineHeight = 22.sp
                                        ),
                                        onOpenUrl = { url -> runCatching { uriHandler.openUri(url) } },
                                        modifier = Modifier.weight(1f)
                                    )
                                }
                            }
                        } else {
                            MarkdownInlineLine(
                                raw = trimmed,
                                baseStyle = TextStyle(
                                    color = Color(0xFFE6EDF3),
                                    fontSize = 14.5.sp,
                                    lineHeight = 22.sp
                                ),
                                onOpenUrl = { url -> runCatching { uriHandler.openUri(url) } }
                            )
                        }
                    }
                }
            }
        }
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(top = 4.dp),
            horizontalArrangement = Arrangement.End
        ) {
            Text(
                text = "Copy",
                color = JarvisTextSecondary,
                fontSize = 10.sp,
                modifier = Modifier
                    .clickable { clipboard.setText(AnnotatedString(text)) }
                    .padding(horizontal = 6.dp, vertical = 2.dp)
            )
            Text(
                text = "Share",
                color = JarvisTextSecondary,
                fontSize = 10.sp,
                modifier = Modifier
                    .clickable {
                        val send = Intent(Intent.ACTION_SEND).apply {
                            type = "text/plain"
                            putExtra(Intent.EXTRA_TEXT, text)
                        }
                        runCatching { context.startActivity(Intent.createChooser(send, "Share B.R.O. reply")) }
                    }
                    .padding(horizontal = 6.dp, vertical = 2.dp)
            )
        }
    }
}

@Composable
private fun MarkdownInlineLine(
    raw: String,
    baseStyle: TextStyle,
    onOpenUrl: (String) -> Unit,
    modifier: Modifier = Modifier
) {
    // Matches: [label](url), bare https://..., **bold**, `code`, *italic*
    val tokenRe = remember {
        Regex("""\[([^\]]+)\]\((https?://[^)\s]+)\)|(https?://[^\s)]+)|\*\*(.+?)\*\*|`([^`]+)`|\*([^*\n]+)\*""")
    }
    val annotated = remember(raw) {
        buildAnnotatedString {
            var cursor = 0
            for (m in tokenRe.findAll(raw)) {
                if (m.range.first > cursor) {
                    append(raw.substring(cursor, m.range.first))
                }
                when {
                    m.groupValues[2].isNotEmpty() -> {
                        val start = length
                        append(m.groupValues[1])
                        addStyle(
                            SpanStyle(
                                color = Color(0xFF58A6FF),
                                fontWeight = FontWeight.SemiBold,
                                textDecoration = TextDecoration.Underline
                            ),
                            start,
                            length
                        )
                        addStringAnnotation("URL", m.groupValues[2], start, length)
                    }
                    m.groupValues[3].isNotEmpty() -> {
                        val url = m.groupValues[3]
                        val label = runCatching { android.net.Uri.parse(url).host?.removePrefix("www.") ?: "link" }.getOrDefault("link")
                        val start = length
                        append(label)
                        addStyle(
                            SpanStyle(
                                color = Color(0xFF58A6FF),
                                fontWeight = FontWeight.SemiBold,
                                textDecoration = TextDecoration.Underline
                            ),
                            start,
                            length
                        )
                        addStringAnnotation("URL", url, start, length)
                    }
                    m.groupValues[4].isNotEmpty() -> {
                        val start = length
                        append(m.groupValues[4])
                        addStyle(
                            SpanStyle(fontWeight = FontWeight.Bold, color = Color(0xFFFFFFFF)),
                            start,
                            length
                        )
                    }
                    m.groupValues[5].isNotEmpty() -> {
                        val start = length
                        append(" ${m.groupValues[5]} ")
                        addStyle(
                            SpanStyle(
                                fontFamily = FontFamily.Monospace,
                                background = Color(0xFF1F2937),
                                color = Color(0xFF7DD3FC),
                                fontSize = 13.sp
                            ),
                            start,
                            length
                        )
                    }
                    m.groupValues[6].isNotEmpty() -> {
                        val start = length
                        append(m.groupValues[6])
                        addStyle(SpanStyle(fontStyle = FontStyle.Italic), start, length)
                    }
                }
                cursor = m.range.last + 1
            }
            if (cursor < raw.length) {
                append(raw.substring(cursor))
            }
        }
    }
    ClickableText(
        text = annotated,
        style = baseStyle,
        modifier = modifier,
        onClick = { offset ->
            annotated.getStringAnnotations(tag = "URL", start = offset, end = offset)
                .firstOrNull()
                ?.let { ann -> onOpenUrl(ann.item) }
        }
    )
}
