package com.example.bro.bridge

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.scaleIn
import androidx.compose.animation.scaleOut
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin

enum class OrbPhase {
    IDLE,
    LISTENING,
    THINKING,
    SPEAKING
}

@Composable
fun JarvisOrbOverlay(
    phase: OrbPhase,
    activeDevices: Set<String> = setOf("PI", "PHONE"),
    statusText: String = "",
    modifier: Modifier = Modifier
) {
    val visible = phase != OrbPhase.IDLE
    AnimatedVisibility(
        visible = visible,
        enter = fadeIn(tween(220)) + scaleIn(initialScale = 0.72f, animationSpec = tween(260)),
        exit = fadeOut(tween(220)) + scaleOut(targetScale = 0.75f, animationSpec = tween(220)),
        modifier = modifier
    ) {
        val transition = rememberInfiniteTransition(label = "jarvis_orb")
        val spin1 by transition.animateFloat(
            initialValue = 0f,
            targetValue = 360f,
            animationSpec = infiniteRepeatable(
                animation = tween(durationMillis = 2400, easing = LinearEasing),
                repeatMode = RepeatMode.Restart
            ),
            label = "spin1"
        )
        val spin2 by transition.animateFloat(
            initialValue = 360f,
            targetValue = 0f,
            animationSpec = infiniteRepeatable(
                animation = tween(durationMillis = 3600, easing = LinearEasing),
                repeatMode = RepeatMode.Restart
            ),
            label = "spin2"
        )
        val pulse by transition.animateFloat(
            initialValue = 0.88f,
            targetValue = 1.12f,
            animationSpec = infiniteRepeatable(
                animation = tween(durationMillis = 900, easing = FastOutSlowInEasing),
                repeatMode = RepeatMode.Reverse
            ),
            label = "pulse"
        )

        val (c1, c2, c3, defaultLabel) = when (phase) {
            OrbPhase.LISTENING -> QuadColors(Color(0xFF00E5FF), Color(0xFF2979FF), Color(0xFF00FFA3), "Listening...")
            OrbPhase.THINKING -> QuadColors(Color(0xFF7C4DFF), Color(0xFF00E5FF), Color(0xFFFF4081), "Thinking & Executing...")
            OrbPhase.SPEAKING -> QuadColors(Color(0xFF00E5FF), Color(0xFF651FFF), Color(0xFF40C4FF), "Speaking...")
            OrbPhase.IDLE -> QuadColors(Color.Transparent, Color.Transparent, Color.Transparent, "")
        }

        val devices = rememberDevices(activeDevices)
        val label = statusText.ifBlank { defaultLabel }

        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            modifier = Modifier.padding(bottom = 12.dp)
        ) {
            Box(
                contentAlignment = Alignment.Center,
                modifier = Modifier.size(126.dp)
            ) {
                Canvas(modifier = Modifier.size(126.dp)) {
                    val cx = size.width / 2f
                    val cy = size.height / 2f
                    val baseR = size.minDimension * 0.22f * pulse

                    // Outer soft aura
                    drawCircle(
                        brush = Brush.radialGradient(
                            colors = listOf(c1.copy(alpha = 0.36f), c2.copy(alpha = 0.14f), Color.Transparent),
                            center = Offset(cx, cy),
                            radius = size.minDimension * 0.48f * pulse
                        ),
                        radius = size.minDimension * 0.48f * pulse,
                        center = Offset(cx, cy)
                    )

                    // Orbit ellipse track
                    val orbitRx = size.minDimension * 0.40f
                    val orbitRy = size.minDimension * 0.16f
                    drawOval(
                        color = c1.copy(alpha = 0.28f),
                        topLeft = Offset(cx - orbitRx, cy - orbitRy),
                        size = Size(orbitRx * 2f, orbitRy * 2f),
                        style = Stroke(width = 1.4.dp.toPx())
                    )

                    // Compute 3D-projected positions for active mini devices
                    val orbitItems = devices.mapIndexed { idx, dev ->
                        val angle = ((spin1 + idx * (360f / devices.size)) * PI / 180.0)
                        val x = cx + (orbitRx * cos(angle)).toFloat()
                        val y = cy + (orbitRy * sin(angle)).toFloat()
                        val depth = ((sin(angle) + 1.0) / 2.0).toFloat() // 0 back .. 1 front
                        Triple(dev, Offset(x, y), depth)
                    }.sortedBy { it.third }

                    // Draw back devices behind orb core
                    orbitItems.filter { it.third < 0.5f }.forEach { (dev, pos, depth) ->
                        drawMiniDeviceToy(dev, pos, 0.72f + 0.42f * depth, 0.55f + 0.45f * depth)
                    }

                    // Energy tether between talking devices
                    if (orbitItems.size >= 2) {
                        val a = orbitItems.first().second
                        val b = orbitItems.last().second
                        drawLine(
                            brush = Brush.linearGradient(listOf(c1.copy(alpha = 0.5f), c3.copy(alpha = 0.5f))),
                            start = a,
                            end = b,
                            strokeWidth = 1.5.dp.toPx(),
                            cap = StrokeCap.Round
                        )
                    }

                    // Rotating outer energy arcs
                    val r1 = size.minDimension * 0.30f
                    drawArc(
                        brush = Brush.sweepGradient(listOf(c1, c2, c3, c1)),
                        startAngle = spin1,
                        sweepAngle = 220f,
                        useCenter = false,
                        topLeft = Offset(cx - r1, cy - r1),
                        size = Size(r1 * 2f, r1 * 2f),
                        style = Stroke(width = 4.dp.toPx(), cap = StrokeCap.Round)
                    )
                    val r2 = size.minDimension * 0.25f
                    drawArc(
                        brush = Brush.sweepGradient(listOf(c3, c1, c2, c3)),
                        startAngle = spin2,
                        sweepAngle = 190f,
                        useCenter = false,
                        topLeft = Offset(cx - r2, cy - r2),
                        size = Size(r2 * 2f, r2 * 2f),
                        style = Stroke(width = 2.6.dp.toPx(), cap = StrokeCap.Round)
                    )

                    // Glowing core sphere
                    drawCircle(
                        brush = Brush.radialGradient(
                            colors = listOf(Color.White.copy(alpha = 0.92f), c1.copy(alpha = 0.85f), c2.copy(alpha = 0.65f)),
                            center = Offset(cx - baseR * 0.2f, cy - baseR * 0.2f),
                            radius = baseR * 1.25f
                        ),
                        radius = baseR,
                        center = Offset(cx, cy)
                    )

                    // Draw front devices in front of orb core
                    orbitItems.filter { it.third >= 0.5f }.forEach { (dev, pos, depth) ->
                        drawMiniDeviceToy(dev, pos, 0.72f + 0.42f * depth, 0.55f + 0.45f * depth)
                    }
                }
            }

            Spacer(modifier = Modifier.height(2.dp))
            Box(
                modifier = Modifier
                    .clip(RoundedCornerShape(999.dp))
                    .background(Color(0xCC0D1526))
                    .border(1.dp, c1.copy(alpha = 0.55f), RoundedCornerShape(999.dp))
                    .padding(horizontal = 12.dp, vertical = 4.dp)
            ) {
                Text(
                    text = label,
                    color = Color.White,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.SemiBold
                )
            }
        }
    }
}

private fun rememberDevices(active: Set<String>): List<String> {
    val norm = active.map { it.uppercase() }.distinct()
    return if (norm.isEmpty()) listOf("PI", "PHONE") else norm
}

/**
 * Draws a tiny 3D-shaded toy representation for each B.R.O. device:
 * - PHONE: sleek mini smartphone with glowing screen
 * - PI: mini Raspberry Pi board with green PCB & LED
 * - PC: mini desktop monitor + stand
 * - LAP: mini laptop screen + angled keyboard base
 */
private fun DrawScope.drawMiniDeviceToy(device: String, center: Offset, scale: Float, alpha: Float) {
    val s = 12.dp.toPx() * scale
    val shadowOff = Offset(center.x + 2f, center.y + 3f)
    drawCircle(color = Color.Black.copy(alpha = 0.28f * alpha), radius = s * 0.9f, center = shadowOff)

    when (device) {
        "PHONE" -> {
            val w = s * 0.85f
            val h = s * 1.45f
            drawRoundRect(
                color = Color(0xFF1E293B).copy(alpha = alpha),
                topLeft = Offset(center.x - w / 2f, center.y - h / 2f),
                size = Size(w, h),
                cornerRadius = CornerRadius(3f * scale, 3f * scale)
            )
            drawRoundRect(
                brush = Brush.verticalGradient(listOf(Color(0xFF34D399).copy(alpha = alpha), Color(0xFF06B6D4).copy(alpha = alpha))),
                topLeft = Offset(center.x - w * 0.36f, center.y - h * 0.38f),
                size = Size(w * 0.72f, h * 0.76f),
                cornerRadius = CornerRadius(2f * scale, 2f * scale)
            )
        }
        "PI" -> {
            val w = s * 1.35f
            val h = s * 0.95f
            drawRoundRect(
                brush = Brush.linearGradient(listOf(Color(0xFF22C55E).copy(alpha = alpha), Color(0xFF15803D).copy(alpha = alpha))),
                topLeft = Offset(center.x - w / 2f, center.y - h / 2f),
                size = Size(w, h),
                cornerRadius = CornerRadius(2.5f * scale, 2.5f * scale)
            )
            // CPU chip + status LED
            drawRect(
                color = Color(0xFF1E293B).copy(alpha = alpha),
                topLeft = Offset(center.x - w * 0.2f, center.y - h * 0.25f),
                size = Size(w * 0.4f, h * 0.5f)
            )
            drawCircle(
                color = Color(0xFFFF4081).copy(alpha = alpha),
                radius = s * 0.14f,
                center = Offset(center.x + w * 0.34f, center.y - h * 0.24f)
            )
        }
        "PC" -> {
            val w = s * 1.45f
            val h = s * 1.0f
            drawRoundRect(
                color = Color(0xFF0F172A).copy(alpha = alpha),
                topLeft = Offset(center.x - w / 2f, center.y - h * 0.65f),
                size = Size(w, h),
                cornerRadius = CornerRadius(2f * scale, 2f * scale)
            )
            drawRoundRect(
                brush = Brush.linearGradient(listOf(Color(0xFF38BDF8).copy(alpha = alpha), Color(0xFF6366F1).copy(alpha = alpha))),
                topLeft = Offset(center.x - w * 0.42f, center.y - h * 0.55f),
                size = Size(w * 0.84f, h * 0.78f),
                cornerRadius = CornerRadius(1.5f * scale, 1.5f * scale)
            )
            drawLine(
                color = Color(0xFF94A3B8).copy(alpha = alpha),
                start = Offset(center.x - w * 0.25f, center.y + h * 0.48f),
                end = Offset(center.x + w * 0.25f, center.y + h * 0.48f),
                strokeWidth = 2.dp.toPx() * scale,
                cap = StrokeCap.Round
            )
        }
        else -> { // LAP
            val w = s * 1.35f
            val h = s * 0.85f
            drawRoundRect(
                brush = Brush.linearGradient(listOf(Color(0xFFA78BFA).copy(alpha = alpha), Color(0xFF38BDF8).copy(alpha = alpha))),
                topLeft = Offset(center.x - w / 2f, center.y - h * 0.62f),
                size = Size(w, h),
                cornerRadius = CornerRadius(2f * scale, 2f * scale)
            )
            drawRoundRect(
                color = Color(0xFFCBD5E1).copy(alpha = alpha),
                topLeft = Offset(center.x - w * 0.62f, center.y + h * 0.28f),
                size = Size(w * 1.24f, s * 0.22f),
                cornerRadius = CornerRadius(2f * scale, 2f * scale)
            )
        }
    }
}

private data class QuadColors(
    val c1: Color,
    val c2: Color,
    val c3: Color,
    val label: String
)
