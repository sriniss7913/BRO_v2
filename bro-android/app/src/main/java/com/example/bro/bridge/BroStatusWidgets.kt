package com.example.bro.bridge

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.bro.ui.theme.JarvisCyan
import com.example.bro.ui.theme.JarvisGreen
import com.example.bro.ui.theme.JarvisRed
import com.example.bro.ui.theme.JarvisTextPrimary
import com.example.bro.ui.theme.JarvisTextSecondary
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale

data class BatchItemInfo(
    val seq: Int,
    val title: String,
    val status: String,
    val error: String = ""
)

data class BatchJobInfo(
    val batchId: String,
    val title: String,
    val status: String,
    val totalItems: Int,
    val doneItems: Int,
    val failedItems: Int,
    val summary: String = "",
    val items: List<BatchItemInfo> = emptyList()
)

data class PiHealthSnapshot(
    val piOnline: Boolean = false,
    val pcOnline: Boolean = false,
    val lapOnline: Boolean = false,
    val activeProvider: String = "",
    val activeModel: String = ""
)

data class TodayGlanceData(
    val agendaCount: Int = 0,
    val nextEvent: String = "",
    val spendTodayInr: Double = 0.0,
    val steps: Int = 0,
    val sleepMinutes: Int = 0,
    val filesIndexed: Int = 0
)

@Composable
fun TodayGlanceStrip(
    data: TodayGlanceData,
    modifier: Modifier = Modifier
) {
    Row(
        modifier = modifier
            .fillMaxWidth()
            .horizontalScroll(rememberScrollState())
            .padding(horizontal = 10.dp, vertical = 2.dp),
        horizontalArrangement = Arrangement.spacedBy(6.dp)
    ) {
        GlanceMiniCard("Agenda", "${data.agendaCount}", data.nextEvent.ifBlank { "Clear" }, JarvisCyan)
        GlanceMiniCard("Spend", "₹${data.spendTodayInr.toInt()}", "Today", Color(0xFFFBBF24))
        val sleepH = if (data.sleepMinutes > 0) "${data.sleepMinutes / 60}h ${data.sleepMinutes % 60}m" else "—"
        GlanceMiniCard("Health", if (data.steps > 0) "${data.steps}" else "—", "Sleep $sleepH", JarvisGreen)
        GlanceMiniCard("Files", "${data.filesIndexed}", "Indexed", Color(0xFFA78BFA))
    }
}

@Composable
private fun GlanceMiniCard(title: String, value: String, subtitle: String, accent: Color) {
    Surface(
        color = Color(0xFF0E1729),
        shape = RoundedCornerShape(10.dp),
        border = BorderStroke(0.6.dp, accent.copy(alpha = 0.35f)),
        modifier = Modifier.width(108.dp)
    ) {
        Column(modifier = Modifier.padding(horizontal = 8.dp, vertical = 6.dp)) {
            Text(text = title, color = accent, fontSize = 9.sp, fontWeight = FontWeight.Bold)
            Text(
                text = value,
                color = JarvisTextPrimary,
                fontSize = 13.sp,
                fontWeight = FontWeight.Bold,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
            Text(
                text = subtitle,
                color = JarvisTextSecondary,
                fontSize = 9.sp,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
        }
    }
}

@Composable
fun DeviceStatusPillsRow(
    piOnline: Boolean,
    wsConnected: Boolean,
    pcOnline: Boolean,
    lapOnline: Boolean,
    activeProvider: String,
    onReconnectWs: () -> Unit,
    onSwitchModel: () -> Unit,
    modifier: Modifier = Modifier
) {
    Row(
        modifier = modifier
            .fillMaxWidth()
            .horizontalScroll(rememberScrollState())
            .padding(horizontal = 10.dp, vertical = 4.dp),
        horizontalArrangement = Arrangement.spacedBy(6.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        StatusPill("Pi", piOnline)
        StatusPill(
            label = if (wsConnected) "WS" else "WS ↻",
            online = wsConnected,
            onClick = if (!wsConnected) onReconnectWs else null
        )
        StatusPill("PC", pcOnline)
        StatusPill("Lap", lapOnline)
        val modelLabel = when (activeProvider.lowercase()) {
            "deepseek" -> "DeepSeek"
            "nvidia", "nimotron" -> "NVIDIA"
            "gemini" -> "Gemini"
            else -> activeProvider.ifBlank { "Model" }
        }
        Surface(
            color = Color(0xFF152238),
            shape = RoundedCornerShape(999.dp),
            border = BorderStroke(0.7.dp, Color(0x6600E5FF)),
            modifier = Modifier.clickable { onSwitchModel() }
        ) {
            Text(
                text = "⚡ $modelLabel",
                color = JarvisCyan,
                fontSize = 10.sp,
                fontWeight = FontWeight.SemiBold,
                modifier = Modifier.padding(horizontal = 8.dp, vertical = 3.dp)
            )
        }
    }
}

@Composable
private fun StatusPill(
    label: String,
    online: Boolean,
    onClick: (() -> Unit)? = null
) {
    val dot = if (online) JarvisGreen else JarvisRed
    Surface(
        color = Color(0xFF0E1729),
        shape = RoundedCornerShape(999.dp),
        border = BorderStroke(0.6.dp, if (online) Color(0x4434D399) else Color(0x55EF4444)),
        modifier = if (onClick != null) Modifier.clickable { onClick() } else Modifier
    ) {
        Row(
            modifier = Modifier.padding(horizontal = 7.dp, vertical = 3.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(4.dp)
        ) {
            Box(
                modifier = Modifier
                    .size(6.dp)
                    .clip(CircleShape)
                    .background(dot)
            )
            Text(
                text = label,
                color = if (online) JarvisTextPrimary else Color(0xFFFCA5A5),
                fontSize = 10.sp,
                fontFamily = FontFamily.Monospace
            )
        }
    }
}

@Composable
fun BatchProgressBanner(
    batch: BatchJobInfo,
    onStop: (String) -> Unit,
    modifier: Modifier = Modifier
) {
    var expanded by remember(batch.batchId) { mutableStateOf(false) }
    val runningItem = batch.items.firstOrNull { it.status == "running" }
    val progress = if (batch.totalItems > 0) batch.doneItems.toFloat() / batch.totalItems.toFloat() else 0f
    val isRunning = batch.status == "running"
    val borderCol = when (batch.status) {
        "completed" -> JarvisGreen
        "failed" -> JarvisRed
        else -> JarvisCyan
    }

    Surface(
        color = Color(0xEE0C1628),
        shape = RoundedCornerShape(12.dp),
        border = BorderStroke(0.9.dp, borderCol.copy(alpha = 0.7f)),
        modifier = modifier
            .fillMaxWidth()
            .padding(horizontal = 10.dp, vertical = 4.dp)
            .clickable { expanded = !expanded }
    ) {
        Column(modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = batch.title,
                        color = JarvisTextPrimary,
                        fontSize = 12.sp,
                        fontWeight = FontWeight.SemiBold,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                    Text(
                        text = "${batch.doneItems}/${batch.totalItems} done" +
                            (if (batch.failedItems > 0) " · ${batch.failedItems} failed" else "") +
                            (if (runningItem != null) " · ${runningItem.title}" else " · ${batch.status}"),
                        color = borderCol,
                        fontSize = 10.sp,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                }
                if (isRunning) {
                    Spacer(modifier = Modifier.width(6.dp))
                    TextButton(onClick = { onStop(batch.batchId) }) {
                        Text("Stop", color = JarvisRed, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                    }
                } else {
                    Text(
                        text = if (expanded) "▲" else "▼",
                        color = JarvisTextSecondary,
                        fontSize = 10.sp,
                        modifier = Modifier.padding(horizontal = 6.dp)
                    )
                }
            }
            Spacer(modifier = Modifier.height(4.dp))
            LinearProgressIndicator(
                progress = { progress.coerceIn(0f, 1f) },
                color = borderCol,
                trackColor = Color(0x33FFFFFF),
                modifier = Modifier
                    .fillMaxWidth()
                    .height(3.dp)
                    .clip(RoundedCornerShape(999.dp))
            )
            AnimatedVisibility(visible = expanded && batch.items.isNotEmpty()) {
                Column(
                    modifier = Modifier.padding(top = 6.dp),
                    verticalArrangement = Arrangement.spacedBy(2.dp)
                ) {
                    batch.items.take(12).forEach { it ->
                        val icon = when (it.status) {
                            "done" -> "✓"
                            "running" -> "▶"
                            "failed" -> "✕"
                            else -> "·"
                        }
                        val col = when (it.status) {
                            "done" -> JarvisGreen
                            "running" -> JarvisCyan
                            "failed" -> JarvisRed
                            else -> JarvisTextSecondary
                        }
                        Text(
                            text = "$icon ${it.seq}. ${it.title}",
                            color = col,
                            fontSize = 10.sp,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis
                        )
                    }
                }
            }
        }
    }
}

@Composable
fun SessionRenameDialog(
    currentTitle: String,
    onDismiss: () -> Unit,
    onConfirm: (String) -> Unit
) {
    var draft by remember(currentTitle) { mutableStateOf(currentTitle) }
    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = Color(0xFF0E1729),
        title = {
            Text("Rename Chat Session", color = JarvisCyan, fontSize = 15.sp, fontWeight = FontWeight.Bold)
        },
        text = {
            OutlinedTextField(
                value = draft,
                onValueChange = { draft = it },
                singleLine = true,
                placeholder = { Text("Category • Summary", color = JarvisTextSecondary, fontSize = 12.sp) },
                colors = OutlinedTextFieldDefaults.colors(
                    focusedBorderColor = JarvisCyan,
                    unfocusedBorderColor = Color(0x4400E5FF),
                    focusedTextColor = JarvisTextPrimary,
                    unfocusedTextColor = JarvisTextPrimary
                ),
                modifier = Modifier.fillMaxWidth()
            )
        },
        confirmButton = {
            Button(
                onClick = { if (draft.trim().isNotEmpty()) onConfirm(draft.trim()) },
                colors = ButtonDefaults.buttonColors(containerColor = JarvisCyan)
            ) {
                Text("Save", color = Color.Black, fontWeight = FontWeight.Bold)
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) {
                Text("Cancel", color = JarvisTextSecondary)
            }
        }
    )
}

@Composable
fun DateDividerPill(label: String, modifier: Modifier = Modifier) {
    Box(
        modifier = modifier
            .fillMaxWidth()
            .padding(vertical = 6.dp),
        contentAlignment = Alignment.Center
    ) {
        Surface(
            color = Color(0xCC162238),
            shape = RoundedCornerShape(999.dp),
            border = BorderStroke(0.5.dp, Color(0x3300E5FF))
        ) {
            Text(
                text = label,
                color = JarvisTextSecondary,
                fontSize = 10.sp,
                fontWeight = FontWeight.Medium,
                modifier = Modifier.padding(horizontal = 10.dp, vertical = 3.dp)
            )
        }
    }
}

fun formatChatTime(epochMs: Long): String {
    if (epochMs <= 0L) return ""
    return SimpleDateFormat("h:mm a", Locale.getDefault()).format(Date(epochMs))
}

fun formatChatDateLabel(epochMs: Long): String {
    if (epochMs <= 0L) return ""
    val target = Calendar.getInstance().apply { timeInMillis = epochMs }
    val today = Calendar.getInstance()
    val yesterday = Calendar.getInstance().apply { add(Calendar.DAY_OF_YEAR, -1) }
    return when {
        target.get(Calendar.YEAR) == today.get(Calendar.YEAR) &&
            target.get(Calendar.DAY_OF_YEAR) == today.get(Calendar.DAY_OF_YEAR) -> "Today"
        target.get(Calendar.YEAR) == yesterday.get(Calendar.YEAR) &&
            target.get(Calendar.DAY_OF_YEAR) == yesterday.get(Calendar.DAY_OF_YEAR) -> "Yesterday"
        else -> SimpleDateFormat("d MMM yyyy", Locale.getDefault()).format(Date(epochMs))
    }
}
