package com.example.bro

import android.app.Service
import android.content.Intent
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.view.Gravity
import android.view.LayoutInflater
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.widget.ImageView
import android.widget.TextView
import com.example.bro.bridge.BrainSyncManager
import com.example.bro.bridge.BridgeConfig
import com.example.bro.bridge.BridgeDatabase
import com.example.bro.bridge.LocalSpeechController
import com.example.bro.bridge.PhoneDirectGeminiAgent
import com.example.bro.bridge.RemoteAgentRouter
import com.example.bro.bridge.TurnSyncRepository
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import java.util.UUID

class OverlayService : Service() {

    private lateinit var windowManager: WindowManager
    private lateinit var bubble: View
    private lateinit var bubbleParams: WindowManager.LayoutParams
    private var statusBadge: TextView? = null
    private var statusParams: WindowManager.LayoutParams? = null
    private var closeTarget: TextView? = null
    private var closeParams: WindowManager.LayoutParams? = null

    private val mainHandler = Handler(Looper.getMainLooper())
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)

    private lateinit var config: BridgeConfig
    private lateinit var speech: LocalSpeechController
    private lateinit var db: BridgeDatabase
    private lateinit var syncRepo: TurnSyncRepository
    private lateinit var router: RemoteAgentRouter

    private var isListening = false
    private var isProcessing = false
    private var isDockedFlat = false
    private var dockedOnRight = false
    private var tapCount = 0

    private val singleTapRunnable = Runnable {
        if (tapCount == 1) {
            onSingleTapBubble()
        } else if (tapCount >= 2) {
            openMainApp()
        }
        tapCount = 0
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        windowManager = getSystemService(WINDOW_SERVICE) as WindowManager

        config = BridgeConfig(applicationContext)
        speech = LocalSpeechController(applicationContext)
        speech.applyLocale(config.ttsLocale)
        db = BridgeDatabase.get(applicationContext)
        syncRepo = TurnSyncRepository(db.turnDao(), config)
        val brainSync = BrainSyncManager(applicationContext, config)
        val phoneDirect = PhoneDirectGeminiAgent(applicationContext, brainSync)
        router = RemoteAgentRouter(
            config = config,
            wsClient = null,
            brainSync = brainSync,
            phoneDirectAgent = phoneDirect,
            appContext = applicationContext
        )

        bubble = LayoutInflater.from(this).inflate(R.layout.bubble_layout, null)
        val overlayType =
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
            else
                @Suppress("DEPRECATION")
                WindowManager.LayoutParams.TYPE_PHONE

        bubbleParams = WindowManager.LayoutParams(
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.WRAP_CONTENT,
            overlayType,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = 40
            y = 320
        }

        try {
            windowManager.addView(bubble, bubbleParams)
            setupStatusBadge(overlayType)
            setupCloseTarget(overlayType)
            setupBubble()
            observeBroLiveOverlayState()
        } catch (e: Exception) {
            e.printStackTrace()
            stopSelf()
        }
    }

    private fun observeBroLiveOverlayState() {
        scope.launch {
            com.example.bro.bridge.BroLiveService.isRunning.collect { running ->
                if (running) {
                    setBubbleActiveVisual(true)
                    setStatusPill("B.R.O. Live · AEC")
                } else {
                    setBubbleActiveVisual(false)
                    if (!isListening && !isProcessing) {
                        setStatusPill(null)
                    }
                }
            }
        }
        scope.launch {
            com.example.bro.bridge.BroLiveService.isModelSpeaking.collect { speaking ->
                if (com.example.bro.bridge.BroLiveService.isRunning.value) {
                    setStatusPill(if (speaking) "Speaking..." else "Listening (AEC)...")
                }
            }
        }
    }

    private fun setupStatusBadge(overlayType: Int) {
        val tv = TextView(this).apply {
            text = ""
            setTextColor(Color.WHITE)
            textSize = 11f
            setPadding(24, 12, 24, 12)
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#E6111827"))
                cornerRadius = 32f
                setStroke(2, Color.parseColor("#6638BDF8"))
            }
            visibility = View.GONE
        }
        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.WRAP_CONTENT,
            overlayType,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = bubbleParams.x + 150
            y = bubbleParams.y + 18
        }
        runCatching {
            windowManager.addView(tv, params)
            statusBadge = tv
            statusParams = params
        }
    }

    private fun setupCloseTarget(overlayType: Int) {
        val density = resources.displayMetrics.density
        val sizePx = (58 * density).toInt()
        val tv = TextView(this).apply {
            text = "✕"
            gravity = Gravity.CENTER
            setTextColor(Color.WHITE)
            textSize = 20f
            background = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                setColor(Color.parseColor("#CC1F2937"))
                setStroke((2 * density).toInt(), Color.parseColor("#99FFFFFF"))
            }
            visibility = View.GONE
        }
        val params = WindowManager.LayoutParams(
            sizePx,
            sizePx,
            overlayType,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL
            y = (56 * density).toInt()
        }
        runCatching {
            windowManager.addView(tv, params)
            closeTarget = tv
            closeParams = params
        }
    }

    private fun isOverCloseTarget(rawX: Float, rawY: Float): Boolean {
        val target = closeTarget ?: return false
        if (target.visibility != View.VISIBLE || target.width == 0) return false
        val loc = IntArray(2)
        target.getLocationOnScreen(loc)
        val cx = loc[0] + target.width / 2f
        val cy = loc[1] + target.height / 2f
        val hitRadius = target.width * 1.15f
        val dx = rawX - cx
        val dy = rawY - cy
        return (dx * dx + dy * dy) <= (hitRadius * hitRadius)
    }

    private fun updateCloseTargetVisual(hovered: Boolean) {
        val target = closeTarget ?: return
        val density = resources.displayMetrics.density
        target.scaleX = if (hovered) 1.2f else 1.0f
        target.scaleY = if (hovered) 1.2f else 1.0f
        (target.background as? GradientDrawable)?.apply {
            setColor(Color.parseColor(if (hovered) "#E6DC2626" else "#CC1F2937"))
            setStroke((2 * density).toInt(), Color.parseColor(if (hovered) "#FFFFFFFF" else "#99FFFFFF"))
        }
        bubble.alpha = if (hovered) 0.65f else 1.0f
    }

    private fun setStatusPill(text: String?, autoHideMs: Long = 0L) {
        mainHandler.post {
            val tv = statusBadge ?: return@post
            if (text.isNullOrBlank()) {
                tv.visibility = View.GONE
            } else {
                tv.text = text
                tv.visibility = View.VISIBLE
                statusParams?.let { sp ->
                    sp.x = bubbleParams.x + 150
                    sp.y = bubbleParams.y + 18
                    runCatching { windowManager.updateViewLayout(tv, sp) }
                }
                if (autoHideMs > 0L) {
                    mainHandler.postDelayed({
                        if (!isListening && !isProcessing) tv.visibility = View.GONE
                    }, autoHideMs)
                }
            }
        }
    }

    private fun setBubbleActiveVisual(active: Boolean) {
        val icon = bubble.findViewById<ImageView>(R.id.bubbleIcon) ?: return
        icon.alpha = if (active) 0.78f else 1.0f
        icon.scaleX = if (active) 1.12f else 1.0f
        icon.scaleY = if (active) 1.12f else 1.0f
    }

    private fun applyDockVisual(flat: Boolean, onRight: Boolean) {
        isDockedFlat = flat
        dockedOnRight = onRight
        val dm = resources.displayMetrics
        val density = dm.density
        val screenW = dm.widthPixels
        val icon = bubble.findViewById<ImageView>(R.id.bubbleIcon)
        if (flat) {
            // Samsung Edge-Panel-style slim flush tab with zero gap/buffer
            val tabW = (10 * density).toInt()
            val tabH = (72 * density).toInt()
            val innerR = 8 * density
            bubbleParams.width = tabW
            bubbleParams.height = tabH
            bubbleParams.x = if (onRight) screenW - tabW else 0
            bubble.scaleX = 1.0f
            bubble.scaleY = 1.0f
            bubble.alpha = 0.82f
            icon?.visibility = View.GONE
            bubble.background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                setColor(Color.parseColor("#CC00E5FF"))
                setStroke((1 * density).toInt(), Color.parseColor("#99FFFFFF"))
                cornerRadii = if (onRight) {
                    floatArrayOf(innerR, innerR, 0f, 0f, 0f, 0f, innerR, innerR)
                } else {
                    floatArrayOf(0f, 0f, innerR, innerR, innerR, innerR, 0f, 0f)
                }
            }
        } else {
            bubbleParams.width = WindowManager.LayoutParams.WRAP_CONTENT
            bubbleParams.height = WindowManager.LayoutParams.WRAP_CONTENT
            bubble.scaleX = 1.0f
            bubble.scaleY = 1.0f
            bubble.alpha = 1.0f
            bubble.background = null
            icon?.visibility = View.VISIBLE
            val bubbleEstW = (58 * density).toInt()
            bubbleParams.x = if (onRight) (screenW - bubbleEstW - (6 * density).toInt()).coerceAtLeast(0) else (6 * density).toInt()
        }
        runCatching { windowManager.updateViewLayout(bubble, bubbleParams) }
    }

    private fun onSingleTapBubble() {
        if (isDockedFlat) {
            applyDockVisual(flat = false, onRight = dockedOnRight)
            return
        }
        if (com.example.bro.bridge.BroLiveService.isRunning.value) {
            com.example.bro.bridge.BroLiveService.stop(this)
            setBubbleActiveVisual(false)
            setStatusPill(null)
            return
        }
        val hasMic = androidx.core.content.ContextCompat.checkSelfPermission(
            this,
            android.Manifest.permission.RECORD_AUDIO
        ) == android.content.pm.PackageManager.PERMISSION_GRANTED
        if (!hasMic) {
            setStatusPill("Mic permission required")
            return
        }
        isListening = false
        speech.stopVadLoop()
        speech.cancelListening()
        speech.stopSpeaking()
        val targetBase = if (config.routeMode == com.example.bro.bridge.BridgeRouteMode.ROUTE_PC) config.pcUrl else config.piUrl
        val targetAgent = if (config.routeMode == com.example.bro.bridge.BridgeRouteMode.ROUTE_PC) "pc_worker" else "pi_bro"
        setBubbleActiveVisual(true)
        setStatusPill("Connecting B.R.O. Live...")
        com.example.bro.bridge.BroLiveService.start(
            context = this,
            baseHttpUrl = targetBase,
            token = config.pcAgentToken,
            sessionId = config.sessionId,
            targetAgent = targetAgent
        )
    }

    private fun dispatchVoiceQuery(text: String) {
        isProcessing = true
        setStatusPill("Thinking...")
        scope.launch {
            try {
                val turnId = UUID.randomUUID().toString()
                val sessionId = config.sessionId
                syncRepo.recordTurn(turnId, sessionId, "phone_s24", "pi_bro", "user", text, 0)
                val res = router.sendChat(
                    message = text,
                    turnId = turnId,
                    sessionId = sessionId,
                    routeMode = config.routeMode
                )
                val replyText = if (res.ok) res.reply.ifBlank { "Done." } else (res.error ?: "Unable to reach B.R.O.")
                syncRepo.recordTurn(
                    turnId = "$turnId-reply",
                    sessionId = sessionId,
                    sourceAgent = res.targetAgent,
                    targetAgent = "phone_s24",
                    role = "assistant",
                    text = replyText,
                    syncedToPi = if (res.targetAgent == "pi_bro") 1 else 0
                )
                syncRepo.flushPendingTurns(sessionId)
                setStatusPill("Speaking...", autoHideMs = 4500L)
                speech.speak(replyText)
            } catch (exc: Exception) {
                setStatusPill("Error: ${exc.message?.take(30)}", autoHideMs = 2500L)
            } finally {
                isProcessing = false
            }
        }
    }

    private fun openMainApp() {
        mainHandler.removeCallbacks(singleTapRunnable)
        if (isListening) {
            isListening = false
            speech.cancelListening()
        }
        setBubbleActiveVisual(false)
        setStatusPill(null)
        val intent = Intent(this, MainActivity::class.java).apply {
            addFlags(
                Intent.FLAG_ACTIVITY_NEW_TASK or
                    Intent.FLAG_ACTIVITY_SINGLE_TOP or
                    Intent.FLAG_ACTIVITY_REORDER_TO_FRONT
            )
        }
        startActivity(intent)
    }

    private fun setupBubble() {
        bubble.setOnTouchListener(object : View.OnTouchListener {
            private var initialX = 0
            private var initialY = 0
            private var initialTouchX = 0f
            private var initialTouchY = 0f
            private var moved = false
            private var hoveringClose = false

            override fun onTouch(v: View?, event: MotionEvent): Boolean {
                when (event.action) {
                    MotionEvent.ACTION_DOWN -> {
                        moved = false
                        hoveringClose = false
                        initialX = bubbleParams.x
                        initialY = bubbleParams.y
                        initialTouchX = event.rawX
                        initialTouchY = event.rawY
                        return true
                    }
                    MotionEvent.ACTION_MOVE -> {
                        val dx = (event.rawX - initialTouchX).toInt()
                        val dy = (event.rawY - initialTouchY).toInt()
                        if (kotlin.math.abs(dx) > 12 || kotlin.math.abs(dy) > 12) {
                            moved = true
                            closeTarget?.visibility = View.VISIBLE
                        }
                        bubbleParams.x = initialX + dx
                        bubbleParams.y = initialY + dy
                        runCatching { windowManager.updateViewLayout(bubble, bubbleParams) }
                        statusParams?.let { sp ->
                            sp.x = bubbleParams.x + 150
                            sp.y = bubbleParams.y + 18
                            statusBadge?.let { tv ->
                                runCatching { windowManager.updateViewLayout(tv, sp) }
                            }
                        }
                        if (moved) {
                            val over = isOverCloseTarget(event.rawX, event.rawY)
                            if (over != hoveringClose) {
                                hoveringClose = over
                                updateCloseTargetVisual(over)
                            }
                        }
                        return true
                    }
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                        val shouldClose = moved && (hoveringClose || isOverCloseTarget(event.rawX, event.rawY))
                        hoveringClose = false
                        updateCloseTargetVisual(false)
                        closeTarget?.visibility = View.GONE
                        if (shouldClose) {
                            stopSelf()
                            return true
                        }
                        if (moved && event.action == MotionEvent.ACTION_UP) {
                            val dm = resources.displayMetrics
                            val edgeThreshold = (52 * dm.density).toInt()
                            val nearLeft = event.rawX < edgeThreshold
                            val nearRight = event.rawX > (dm.widthPixels - edgeThreshold)
                            if (nearLeft || nearRight) {
                                applyDockVisual(flat = true, onRight = nearRight)
                            } else if (isDockedFlat) {
                                applyDockVisual(flat = false, onRight = event.rawX > dm.widthPixels / 2f)
                            }
                        }
                        if (!moved && event.action == MotionEvent.ACTION_UP) {
                            tapCount += 1
                            mainHandler.removeCallbacks(singleTapRunnable)
                            if (tapCount >= 2) {
                                tapCount = 0
                                openMainApp()
                            } else {
                                mainHandler.postDelayed(singleTapRunnable, 300L)
                            }
                        }
                        return true
                    }
                }
                return false
            }
        })
    }

    override fun onDestroy() {
        super.onDestroy()
        mainHandler.removeCallbacksAndMessages(null)
        runCatching { speech.destroy() }
        scope.cancel()
        runCatching { if (::bubble.isInitialized) windowManager.removeView(bubble) }
        runCatching { statusBadge?.let { windowManager.removeView(it) } }
        runCatching { closeTarget?.let { windowManager.removeView(it) } }
    }
}
