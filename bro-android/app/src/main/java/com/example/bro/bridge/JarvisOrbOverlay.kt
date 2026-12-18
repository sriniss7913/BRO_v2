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
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

enum class OrbPhase {
    IDLE,
    LISTENING,
    THINKING,
    SPEAKING
}

@Composable
fun JarvisOrbOverlay(
    phase: OrbPhase,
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
                animation = tween(durationMillis = 2200, easing = LinearEasing),
                repeatMode = RepeatMode.Restart
            ),
            label = "spin1"
        )
        val spin2 by transition.animateFloat(
            initialValue = 360f,
            targetValue = 0f,
            animationSpec = infiniteRepeatable(
                animation = tween(durationMillis = 3100, easing = LinearEasing),
                repeatMode = RepeatMode.Restart
            ),
            label = "spin2"
        )
        val pulse by transition.animateFloat(
            initialValue = 0.86f,
            targetValue = 1.14f,
            animationSpec = infiniteRepeatable(
                animation = tween(durationMillis = 900, easing = FastOutSlowInEasing),
                repeatMode = RepeatMode.Reverse
            ),
            label = "pulse"
        )

        val (c1, c2, c3, label) = when (phase) {
            OrbPhase.LISTENING -> QuadColors(
                Color(0xFF00E5FF),
                Color(0xFF2979FF),
                Color(0xFF00FFA3),
                "Listening..."
            )
            OrbPhase.THINKING -> QuadColors(
                Color(0xFF7C4DFF),
                Color(0xFF00E5FF),
                Color(0xFFFF4081),
                "Thinking & Executing..."
            )
            OrbPhase.SPEAKING -> QuadColors(
                Color(0xFF00E5FF),
                Color(0xFF651FFF),
                Color(0xFF40C4FF),
                "Speaking..."
            )
            OrbPhase.IDLE -> QuadColors(
                Color.Transparent,
                Color.Transparent,
                Color.Transparent,
                ""
            )
        }

        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            modifier = Modifier.padding(bottom = 12.dp)
        ) {
            Box(
                contentAlignment = Alignment.Center,
                modifier = Modifier.size(104.dp)
            ) {
                Canvas(modifier = Modifier.size(104.dp)) {
                    val cx = size.width / 2f
                    val cy = size.height / 2f
                    val baseR = size.minDimension * 0.28f * pulse

                    // Outer soft aura
                    drawCircle(
                        brush = Brush.radialGradient(
                            colors = listOf(c1.copy(alpha = 0.42f), c2.copy(alpha = 0.16f), Color.Transparent),
                            center = Offset(cx, cy),
                            radius = size.minDimension * 0.5f * pulse
                        ),
                        radius = size.minDimension * 0.5f * pulse,
                        center = Offset(cx, cy)
                    )

                    // Rotating outer energy arcs (Siri / Gemini style)
                    val r1 = size.minDimension * 0.38f
                    drawArc(
                        brush = Brush.sweepGradient(listOf(c1, c2, c3, c1)),
                        startAngle = spin1,
                        sweepAngle = 220f,
                        useCenter = false,
                        topLeft = Offset(cx - r1, cy - r1),
                        size = Size(r1 * 2f, r1 * 2f),
                        style = Stroke(width = 4.5.dp.toPx(), cap = StrokeCap.Round)
                    )

                    val r2 = size.minDimension * 0.31f
                    drawArc(
                        brush = Brush.sweepGradient(listOf(c3, c1, c2, c3)),
                        startAngle = spin2,
                        sweepAngle = 190f,
                        useCenter = false,
                        topLeft = Offset(cx - r2, cy - r2),
                        size = Size(r2 * 2f, r2 * 2f),
                        style = Stroke(width = 3.2.dp.toPx(), cap = StrokeCap.Round)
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

private data class QuadColors(
    val c1: Color,
    val c2: Color,
    val c3: Color,
    val label: String
)
