package com.example.bro.bridge

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.PixelFormat
import android.graphics.RectF
import android.graphics.Shader
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.Gravity
import android.view.View
import android.view.WindowManager

/**
 * Non-touchable pulsing edge-lighting border shown while Android UI automation is active
 * (blue or gold+red mode), removed immediately when automation stops or errors.
 */
object EdgeGlowOverlay {

    enum class Mode {
        BLUE,
        GOLD_RED
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private var glowView: EdgeGlowView? = null
    private var wm: WindowManager? = null
    private val safetyHideRunnable = Runnable { hideInternal() }

    fun setActive(context: Context, active: Boolean, mode: Mode = Mode.GOLD_RED) {
        val appCtx = context.applicationContext
        mainHandler.post {
            mainHandler.removeCallbacks(safetyHideRunnable)
            if (!active) {
                hideInternal()
                return@post
            }
            mainHandler.postDelayed(safetyHideRunnable, 60_000L)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(appCtx)) {
                return@post
            }
            val existing = glowView
            if (existing != null) {
                existing.setMode(mode)
                return@post
            }
            val manager = appCtx.getSystemService(Context.WINDOW_SERVICE) as? WindowManager ?: return@post
            val overlayType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
            } else {
                @Suppress("DEPRECATION")
                WindowManager.LayoutParams.TYPE_PHONE
            }
            val params = WindowManager.LayoutParams(
                WindowManager.LayoutParams.MATCH_PARENT,
                WindowManager.LayoutParams.MATCH_PARENT,
                overlayType,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                    WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE or
                    WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or
                    WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
                PixelFormat.TRANSLUCENT
            ).apply {
                gravity = Gravity.TOP or Gravity.START
            }
            val view = EdgeGlowView(appCtx, mode)
            runCatching {
                manager.addView(view, params)
                wm = manager
                glowView = view
                view.startAnim()
            }
        }
    }

    private fun hideInternal() {
        val v = glowView ?: return
        v.stopAnim()
        runCatching { wm?.removeView(v) }
        glowView = null
        wm = null
    }

    private class EdgeGlowView(context: Context, private var mode: Mode) : View(context) {
        private val paint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE }
        private val rect = RectF()
        private var phase = 0f
        private var animator: ValueAnimator? = null

        fun setMode(newMode: Mode) {
            mode = newMode
            invalidate()
        }

        fun startAnim() {
            animator?.cancel()
            animator = ValueAnimator.ofFloat(0f, 1f).apply {
                duration = 1600L
                repeatCount = ValueAnimator.INFINITE
                repeatMode = ValueAnimator.REVERSE
                addUpdateListener {
                    phase = it.animatedValue as Float
                    invalidate()
                }
                start()
            }
        }

        fun stopAnim() {
            animator?.cancel()
            animator = null
        }

        override fun onDraw(canvas: Canvas) {
            super.onDraw(canvas)
            val d = resources.displayMetrics.density
            val outerStroke = (10f + 6f * phase) * d
            val innerStroke = (3.5f + 1.5f * phase) * d
            val colors = when (mode) {
                Mode.BLUE -> intArrayOf(
                    Color.argb(230, 0, 229, 255),
                    Color.argb(230, 41, 121, 255),
                    Color.argb(230, 0, 229, 255)
                )
                Mode.GOLD_RED -> intArrayOf(
                    Color.argb(235, 255, 196, 0),
                    Color.argb(235, 255, 45, 85),
                    Color.argb(235, 255, 196, 0)
                )
            }
            val shader = LinearGradient(
                0f, height * phase * 0.4f, width.toFloat(), height * (1f - phase * 0.3f),
                colors, null, Shader.TileMode.CLAMP
            )
            paint.shader = shader

            val inset = innerStroke / 2f
            rect.set(inset, inset, width - inset, height - inset)
            val corner = 26f * d

            paint.strokeWidth = outerStroke
            paint.alpha = (55 + 45 * phase).toInt()
            canvas.drawRoundRect(rect, corner, corner, paint)

            paint.strokeWidth = innerStroke
            paint.alpha = (180 + 70 * phase).toInt()
            canvas.drawRoundRect(rect, corner, corner, paint)
        }
    }
}
