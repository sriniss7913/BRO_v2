package com.example.bro.bridge

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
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
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.bro.ui.theme.JarvisCyan
import com.example.bro.ui.theme.JarvisGreen
import com.example.bro.ui.theme.JarvisRed
import com.example.bro.ui.theme.JarvisTextPrimary
import com.example.bro.ui.theme.JarvisTextSecondary

/**
 * Live "Antigravity-Style" Execution Timeline rendering WebSocket `step_event` frames
 * with device badges (`PHONE`, `PI`, `PC`), live spinners/checkmarks/errors, elapsed time,
 * expandable technical detail, and inline Approve / Reject buttons when `awaiting_approval`.
 */
@Composable
fun ActionStepsCard(
    steps: List<LiveStepEvent>,
    onApprove: (String) -> Unit,
    onReject: (String) -> Unit,
    modifier: Modifier = Modifier
) {
    if (steps.isEmpty()) return
    var expanded by remember { mutableStateOf(false) }
    val pendingApproval = steps.lastOrNull { it.status == "awaiting_approval" }

    Card(
        modifier = modifier.fillMaxWidth(),
        shape = RoundedCornerShape(12.dp),
        colors = CardDefaults.cardColors(containerColor = Color(0xCC0A1324)),
        border = BorderStroke(1.dp, Color(0x5500E5FF))
    ) {
        Column(modifier = Modifier.padding(10.dp)) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clickable { expanded = !expanded },
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = steps.lastOrNull()?.title?.take(46)?.ifBlank { "LIVE EXECUTION TIMELINE (${steps.size})" }
                        ?: "LIVE EXECUTION TIMELINE (${steps.size})",
                    color = JarvisCyan,
                    fontSize = 10.sp,
                    fontWeight = FontWeight.Bold,
                    fontFamily = FontFamily.Monospace
                )
                Text(
                    text = if (expanded) "▲ Collapse" else "▼ Expand",
                    color = JarvisTextSecondary,
                    fontSize = 10.sp
                )
            }

            AnimatedVisibility(visible = expanded) {
                Column(modifier = Modifier.padding(top = 6.dp)) {
                    steps.takeLast(6).forEach { step ->
                        var showDetail by remember(step) { mutableStateOf(false) }
                        val isDone = step.status == "completed" || step.status == "done" || step.status == "ready"
                        val isErr = step.status == "error" || step.status == "failed"

                        Column(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clickable { if (step.detail.isNotBlank()) showDetail = !showDetail }
                                .padding(vertical = 3.dp)
                        ) {
                            Row(
                                verticalAlignment = Alignment.CenterVertically,
                                modifier = Modifier.fillMaxWidth()
                            ) {
                                when {
                                    isDone -> Text("✓", color = JarvisGreen, fontSize = 12.sp, fontWeight = FontWeight.Bold)
                                    isErr -> Text("✕", color = JarvisRed, fontSize = 12.sp, fontWeight = FontWeight.Bold)
                                    else -> CircularProgressIndicator(
                                        modifier = Modifier.size(11.dp),
                                        strokeWidth = 1.6.dp,
                                        color = JarvisCyan
                                    )
                                }
                                Spacer(modifier = Modifier.width(6.dp))
                                Text(
                                    text = step.device.ifBlank { "PI" },
                                    color = Color.Black,
                                    fontSize = 9.sp,
                                    fontWeight = FontWeight.Bold,
                                    modifier = Modifier
                                        .clip(RoundedCornerShape(4.dp))
                                        .background(
                                            when (step.device.uppercase()) {
                                                "PC" -> Color(0xFF38BDF8)
                                                "PHONE" -> Color(0xFF34D399)
                                                else -> Color(0xFFA78BFA)
                                            }
                                        )
                                        .padding(horizontal = 4.dp, vertical = 1.dp)
                                )
                                Spacer(modifier = Modifier.width(6.dp))
                                Text(
                                    text = step.title,
                                    color = if (isDone) JarvisTextSecondary else JarvisTextPrimary,
                                    fontSize = 11.sp,
                                    modifier = Modifier.weight(1f)
                                )
                                if (step.elapsedMs > 0) {
                                    Text(
                                        text = "${step.elapsedMs}ms",
                                        color = Color(0xFFFBBF24),
                                        fontSize = 9.sp,
                                        fontFamily = FontFamily.Monospace
                                    )
                                }
                            }
                            if (showDetail && step.detail.isNotBlank()) {
                                Text(
                                    text = step.detail,
                                    color = JarvisTextSecondary,
                                    fontSize = 10.sp,
                                    fontFamily = FontFamily.Monospace,
                                    modifier = Modifier.padding(start = 18.dp, top = 2.dp)
                                )
                            }
                        }
                    }

                    if (pendingApproval != null) {
                        Spacer(modifier = Modifier.height(6.dp))
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.spacedBy(8.dp)
                        ) {
                            Button(
                                onClick = { onApprove(pendingApproval.jobId) },
                                colors = ButtonDefaults.buttonColors(containerColor = JarvisGreen),
                                modifier = Modifier.weight(1f)
                            ) {
                                Text("Approve", color = Color.Black, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                            }
                            OutlinedButton(
                                onClick = { onReject(pendingApproval.jobId) },
                                border = BorderStroke(1.dp, JarvisRed),
                                modifier = Modifier.weight(1f)
                            ) {
                                Text("Reject", color = JarvisRed, fontSize = 11.sp)
                            }
                        }
                    }
                }
            }
        }
    }
}
