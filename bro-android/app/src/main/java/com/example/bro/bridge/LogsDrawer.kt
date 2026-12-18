package com.example.bro.bridge

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.bro.ui.theme.JarvisCyan
import com.example.bro.ui.theme.JarvisRed
import com.example.bro.ui.theme.JarvisTextPrimary
import com.example.bro.ui.theme.JarvisTextSecondary
import kotlinx.coroutines.launch

/**
 * Unified Cross-Device Log Viewer (`All`, `Phone`, `Pi`, `PC` + `INFO`, `WARN`, `ERROR`)
 * querying `GET /logs` on `tonypi` with one-tap copy.
 */
@Composable
fun LogsDrawerDialog(
    wsClient: PiHubWsClient,
    onDismiss: () -> Unit
) {
    val scope = rememberCoroutineScope()
    val clipboard = LocalClipboardManager.current
    var deviceFilter by remember { mutableStateOf("All") }
    var levelFilter by remember { mutableStateOf("ALL") }
    var logs by remember { mutableStateOf<List<CrossDeviceLogEntry>>(emptyList()) }
    var activeTab by remember { mutableStateOf("Logs") }
    var financeSummary by remember { mutableStateOf<org.json.JSONObject?>(null) }
    var loading by remember { mutableStateOf(false) }

    fun reload() {
        scope.launch {
            loading = true
            if (activeTab == "Logs") {
                logs = wsClient.fetchLogs(device = deviceFilter, level = levelFilter, limit = 80)
            } else {
                financeSummary = wsClient.fetchFinanceSummary()
            }
            loading = false
        }
    }

    LaunchedEffect(activeTab, deviceFilter, levelFilter) { reload() }

    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = Color(0xFF0E1729),
        title = {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Text("System & Logs", color = JarvisCyan, fontSize = 16.sp, fontWeight = FontWeight.Bold)
                TextButton(onClick = { reload() }) {
                    Text(if (loading) "..." else "Refresh", color = JarvisCyan, fontSize = 11.sp)
                }
            }
        },
        text = {
            Column {
                Row(modifier = Modifier.fillMaxWidth()) {
                    listOf("Logs", "Spends").forEach { tab ->
                        FilterChip(
                            selected = activeTab == tab,
                            onClick = { activeTab = tab },
                            label = { Text(tab, fontSize = 11.sp, fontWeight = FontWeight.Bold) }
                        )
                        Spacer(modifier = Modifier.width(8.dp))
                    }
                }
                Spacer(modifier = Modifier.height(4.dp))
                if (activeTab == "Spends") {
                    val sum = financeSummary
                    Box(
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(340.dp)
                            .background(Color(0xFF060B14), RoundedCornerShape(8.dp))
                            .border(1.dp, Color(0x3300E5FF), RoundedCornerShape(8.dp))
                            .padding(10.dp)
                    ) {
                        if (sum == null) {
                            Text(
                                text = if (loading) "Loading monthly spends from tonypi..." else "No spend summary available.",
                                color = JarvisTextSecondary,
                                fontSize = 11.sp
                            )
                        } else {
                            val month = sum.optString("month", "")
                            val earned = sum.optDouble("total_income", 0.0)
                            val spent = sum.optDouble("total_spend", 0.0)
                            val net = sum.optDouble("net_savings", 0.0)
                            val cats = sum.optJSONArray("by_category")
                            val recents = sum.optJSONArray("recent_transactions")
                            LazyColumn(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                                item {
                                    Text("Month: $month", color = JarvisCyan, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                                    Spacer(modifier = Modifier.height(4.dp))
                                    Row(
                                        modifier = Modifier.fillMaxWidth(),
                                        horizontalArrangement = Arrangement.SpaceBetween
                                    ) {
                                        Text("Earned: ₹${"%.0f".format(earned)}", color = Color(0xFF34D399), fontSize = 11.sp, fontWeight = FontWeight.Bold)
                                        Text("Spent: ₹${"%.0f".format(spent)}", color = JarvisRed, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                                        Text("Net: ₹${"%.0f".format(net)}", color = JarvisTextPrimary, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                                    }
                                }
                                if (cats != null && cats.length() > 0) {
                                    item {
                                        Spacer(modifier = Modifier.height(4.dp))
                                        Text("Top Categories", color = JarvisCyan, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                                    }
                                    items((0 until cats.length()).mapNotNull { cats.optJSONObject(it) }) { cObj ->
                                        Text(
                                            text = "• ${cObj.optString("category")}: ₹${"%.2f".format(cObj.optDouble("total", 0.0))} (${cObj.optInt("count", 0)} tx)",
                                            color = JarvisTextPrimary,
                                            fontSize = 10.sp,
                                            fontFamily = FontFamily.Monospace
                                        )
                                    }
                                }
                                if (recents != null && recents.length() > 0) {
                                    item {
                                        Spacer(modifier = Modifier.height(4.dp))
                                        Text("Recent Transactions", color = JarvisCyan, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                                    }
                                    items((0 until recents.length()).mapNotNull { recents.optJSONObject(it) }) { tObj ->
                                        val dir = if (tObj.optString("direction") == "credit") "+" else "-"
                                        Text(
                                            text = "$dir₹${"%.0f".format(tObj.optDouble("amount", 0.0))} ${tObj.optString("merchant").ifBlank { "UPI" }} [${tObj.optString("category")}]",
                                            color = JarvisTextSecondary,
                                            fontSize = 10.sp,
                                            fontFamily = FontFamily.Monospace
                                        )
                                    }
                                }
                            }
                        }
                    }
                } else {
                Row(modifier = Modifier.horizontalScroll(rememberScrollState())) {
                    listOf("All", "Phone", "Pi", "PC").forEach { dev ->
                        FilterChip(
                            selected = deviceFilter == dev,
                            onClick = { deviceFilter = dev },
                            label = { Text(dev, fontSize = 10.sp) }
                        )
                        Spacer(modifier = Modifier.width(6.dp))
                    }
                }
                Row(modifier = Modifier.horizontalScroll(rememberScrollState())) {
                    listOf("ALL", "INFO", "WARN", "ERROR").forEach { lvl ->
                        FilterChip(
                            selected = levelFilter == lvl,
                            onClick = { levelFilter = lvl },
                            label = { Text(lvl, fontSize = 10.sp) }
                        )
                        Spacer(modifier = Modifier.width(6.dp))
                    }
                }
                Spacer(modifier = Modifier.height(6.dp))
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(300.dp)
                        .background(Color(0xFF060B14), RoundedCornerShape(8.dp))
                        .border(1.dp, Color(0x3300E5FF), RoundedCornerShape(8.dp))
                        .padding(6.dp)
                ) {
                    if (logs.isEmpty()) {
                        Text(
                            text = if (loading) "Loading logs from tonypi..." else "No logs matching filter.",
                            color = JarvisTextSecondary,
                            fontSize = 11.sp
                        )
                    } else {
                        LazyColumn(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            items(logs) { entry ->
                                val lvlColor = when (entry.level.uppercase()) {
                                    "ERROR" -> JarvisRed
                                    "WARN" -> Color(0xFFFBBF24)
                                    else -> JarvisCyan
                                }
                                Column {
                                    Text(
                                        text = "${entry.timestamp.take(19)} [${entry.device.uppercase()}/${entry.level}] ${entry.component}",
                                        color = lvlColor,
                                        fontSize = 9.sp,
                                        fontFamily = FontFamily.Monospace
                                    )
                                    Text(
                                        text = entry.message,
                                        color = JarvisTextPrimary,
                                        fontSize = 10.sp,
                                        fontFamily = FontFamily.Monospace
                                    )
                                }
                            }
                        }
                    }
                }
                }
            }
        },
        dismissButton = {
            TextButton(onClick = {
                val dump = logs.joinToString("\n") {
                    "${it.timestamp} [${it.device}/${it.level}] ${it.component}: ${it.message}"
                }
                clipboard.setText(AnnotatedString(dump))
            }) {
                Text("Copy Logs", color = JarvisCyan)
            }
        },
        confirmButton = {
            TextButton(onClick = onDismiss) {
                Text("Close", color = JarvisTextPrimary)
            }
        }
    )
}
