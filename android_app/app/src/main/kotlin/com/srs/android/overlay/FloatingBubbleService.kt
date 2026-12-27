package com.srs.android.overlay

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.res.Configuration
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.Rect
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.Icon
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.Settings
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.WindowInsets
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.Toast
import androidx.core.content.ContextCompat
import com.srs.android.MainActivity
import com.srs.android.R
import com.srs.android.SrsApplication
import com.srs.android.audio.AudioChunker
import com.srs.android.audio.CallMicAccess
import com.srs.android.audio.CallMicrophoneAccessibilityService
import com.srs.android.audio.RecordingPipeline
import com.srs.android.ime.VoiceInputIMEService
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.math.hypot

/**
 * Opt-in draggable microphone circle over all apps.
 *
 * Battery model:
 *  - Off by default. While enabled it is one idle foreground service with a
 *    static 56dp overlay window and a low-priority notification. It does no
 *    polling, no animation, no network checks and no disk work while idle.
 *  - A dictation is one BATCH capture: no preview snapshots, one upload after
 *    tapping stop. Periodic pending-job recovery is disabled for this pipeline
 *    so an enabled bubble never wakes up just to scan the queue.
 *
 * The service itself is a microphone foreground service, started only from a
 * visible VoxNote screen while the user turns the bubble on. That is what lets
 * AudioRecorder run later when the bubble is tapped over another app without
 * tripping Android 14's background while-in-use FGS restriction.
 */
class FloatingBubbleService : Service() {

    private enum class Ui { IDLE, RECORDING, WORKING, DONE }

    private lateinit var app: SrsApplication
    private lateinit var windowManager: WindowManager
    private val handler = Handler(Looper.getMainLooper())
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private var pipeline: RecordingPipeline? = null
    private var bubbleView: FrameLayout? = null
    private var bubbleIcon: ImageView? = null
    private var layoutParams: WindowManager.LayoutParams? = null
    private var uiState = Ui.IDLE
    private var dismissArmed = false
    private var dragEpoch = 0
    private var discardToastShown = false
    private var doneReset: Runnable? = null
    private var foregroundStarted = false
    private var failedStart = false

    override fun onCreate() {
        super.onCreate()
        instance = this
        app = SrsApplication.instance
        windowManager = getSystemService(WindowManager::class.java)
        ensureForeground()
        if (!foregroundStarted || !canRun(this)) {
            failStart()
            return
        }
        ensurePipeline()
        scope.launch {
            pipeline?.state?.collect { state -> onPipelineState(state) }
        }
        scope.launch {
            pipeline?.events?.collect { event -> onPipelineEvent(event) }
        }
        if (!buildBubbleView()) {
            failStart()
            return
        }
        updateNotification()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_DISABLE) {
            // Persist "off" before stopping so a quick restart cannot see the
            // old preference and resurrect the bubble.
            scope.launch {
                runCatching { app.settings.setFloatingBubble(false) }
                stopSelf()
            }
            return START_NOT_STICKY
        }
        if (failedStart) return START_NOT_STICKY
        // Every legitimate start persists the preference before starting, so a
        // stored "off" here means the user turned the bubble off while this
        // start request was still in flight. Stop instead of resurrecting it.
        scope.launch {
            val wanted = runCatching { app.settings.loadFloatingBubble() }.getOrDefault(false)
            if (!wanted) stopSelf()
        }
        // Every startForegroundService() request (including repeated ones
        // while this service is already running, from onResume or the IME)
        // must be answered by a startForeground() call.
        ensureForeground()
        if (!foregroundStarted || !canRun(this)) {
            failStart()
            return START_NOT_STICKY
        }
        if (bubbleView == null && !buildBubbleView()) {
            failStart()
            return START_NOT_STICKY
        }
        updateNotification()
        return START_NOT_STICKY
    }

    /** Startup failed after startForegroundService(): report, clear the pref, stop. */
    private fun failStart() {
        if (failedStart) return
        failedStart = true
        app.debugLog.log(com.srs.android.data.DebugLog.Tag.ERROR, "bubble start failed", "stopping and clearing preference")
        runCatching {
            Toast.makeText(applicationContext, R.string.bubble_start_failed, Toast.LENGTH_LONG).show()
        }
        app.disableFloatingBubble()
        stopSelf()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        // Invalidate an in-flight drag so stale bounds cannot arm dismissal,
        // and drop any armed dismiss highlight before re-rendering.
        dragEpoch++
        dismissArmed = false
        renderBubble()
        // Rotation or a display-size change must never leave the circle at an
        // old coordinate that is now off-screen and impossible to grab.
        val lp = layoutParams ?: return
        val view = bubbleView ?: return
        val bounds = usableBounds()
        val x = clampXHalf(lp.x, bounds, lp.width)
        val y = clampY(lp.y, bounds, lp.height)
        if (x != lp.x || y != lp.y) {
            lp.x = x
            lp.y = y
            runCatching { windowManager.updateViewLayout(view, lp) }
        }
    }

    override fun onDestroy() {
        isShowing = false
        isRecording = false
        dismissArmed = false
        cancelDoneReset()
        bubbleView?.let { view ->
            runCatching { windowManager.removeViewImmediate(view) }
        }
        bubbleView = null
        bubbleIcon = null
        layoutParams = null
        pipeline?.let { p ->
            // Turning the bubble off mid-capture is an explicit cancel: do
            // not leave that partial recording for a later background recovery
            // to transcribe. An upload already underway is preserved/parked by
            // shutdown() instead.
            val state = p.state.value
            if (state == RecordingPipeline.State.RECORDING ||
                state == RecordingPipeline.State.STREAMING
            ) {
                val discarded = runCatching { p.discardCurrentRecording() }.getOrDefault(false)
                if (discarded && !discardToastShown) {
                    runCatching {
                        Toast.makeText(
                            applicationContext,
                            R.string.bubble_discarded,
                            Toast.LENGTH_SHORT,
                        ).show()
                    }
                }
            }
            p.shutdown()
        }
        pipeline = null
        DictationCoordinator.release(DictationCoordinator.Owner.BUBBLE)
        if (instance === this) instance = null
        if (foregroundStarted) {
            runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
            foregroundStarted = false
        }
        scope.cancel()
        super.onDestroy()
    }

    // --- Foreground anchor + notification ----------------------------------

    private fun ensureForeground() {
        createChannel()
        try {
            startForeground(
                NOTIF_ID,
                buildNotification(),
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
            )
            foregroundStarted = true
        } catch (e: Exception) {
            app.debugLog.logError("bubble foreground start failed", e)
            foregroundStarted = false
        }
    }

    private fun createChannel() {
        val nm = getSystemService(NotificationManager::class.java) ?: return
        if (nm.getNotificationChannel(CHANNEL_ID) != null) return
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.bubble_notif_channel),
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = getString(R.string.bubble_notif_channel)
            setShowBadge(false)
            enableVibration(false)
            setSound(null, null)
        }
        nm.createNotificationChannel(channel)
    }

    private fun buildNotification(): Notification {
        val titleRes: Int
        val textRes: Int
        when (uiState) {
            Ui.RECORDING -> {
                titleRes = R.string.bubble_notif_title_recording
                textRes = R.string.bubble_notif_text_recording
            }
            Ui.WORKING -> {
                titleRes = R.string.bubble_notif_title_working
                textRes = R.string.bubble_notif_text_working
            }
            else -> {
                titleRes = R.string.bubble_notif_title_idle
                textRes = R.string.bubble_notif_text_idle
            }
        }
        val openApp = PendingIntent.getActivity(
            this,
            NOTIF_OPEN_REQUEST,
            Intent(this, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val turnOff = PendingIntent.getService(
            this,
            NOTIF_DISABLE_REQUEST,
            Intent(this, FloatingBubbleService::class.java).setAction(ACTION_DISABLE),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val builder = Notification.Builder(this, CHANNEL_ID)
            .setContentTitle(getString(titleRes))
            .setContentText(getString(textRes))
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setShowWhen(false)
            .setCategory(Notification.CATEGORY_SERVICE)
            .setPriority(Notification.PRIORITY_LOW)
            .setContentIntent(openApp)
            .addAction(
                Notification.Action.Builder(
                    Icon.createWithResource(this, R.drawable.ic_cancel),
                    getString(R.string.bubble_notif_turn_off),
                    turnOff,
                ).build()
            )
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            builder.setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
        }
        return builder.build()
    }

    private fun updateNotification() {
        if (!foregroundStarted) return
        runCatching {
            getSystemService(NotificationManager::class.java)?.notify(NOTIF_ID, buildNotification())
        }
    }

    // --- Pipeline -----------------------------------------------------------

    private fun bubbleTarget() =
        // The bubble is for dictating into the current field, so it always
        // targets this phone even if the keyboard destination is PC or Notes.
        app.settings.jobTarget().copy(destination = "phone", routeAliases = emptyList())

    private fun ensurePipeline() {
        if (pipeline != null) return
        pipeline = RecordingPipeline(
            recorder = app.recorder,
            chunker = AudioChunker(app.chunkDir),
            api = app.api,
            token = { app.settings.loadToken() },
            language = { app.settings.language.value },
            pendingStore = app.pending,
            jobTarget = { bubbleTarget() },
            // The bubble always targets the phone, never the PC.
            hostOutputAllowed = { false },
            // Never block a capture on health and never poll health while the
            // bubble is idle. One final upload is tried after stop; if the
            // host is unreachable the durable queue keeps the audio.
            hostReady = { true },
            previewAllowed = { false },
            debugLog = app.debugLog,
            recoverPending = false,
            mediaFocus = app.mediaFocus,
            persistTranscript = { job, text -> app.persistJobTranscript(job, text) },
        )
    }

    private fun onPipelineState(state: RecordingPipeline.State) {
        when (state) {
            RecordingPipeline.State.RECORDING,
            RecordingPipeline.State.STREAMING -> {
                cancelDoneReset()
                setUi(Ui.RECORDING)
                isRecording = true
            }
            RecordingPipeline.State.UPLOADING -> {
                cancelDoneReset()
                setUi(Ui.WORKING)
                isRecording = true
            }
            RecordingPipeline.State.ERROR -> {
                cancelDoneReset()
                setUi(Ui.IDLE)
                isRecording = false
                DictationCoordinator.release(DictationCoordinator.Owner.BUBBLE)
            }
            RecordingPipeline.State.IDLE -> {
                isRecording = false
                // Do not wipe the brief green "inserted" confirmation.
                if (uiState != Ui.DONE) setUi(Ui.IDLE)
                DictationCoordinator.release(DictationCoordinator.Owner.BUBBLE)
            }
        }
    }

    private fun onPipelineEvent(event: RecordingPipeline.Event) {
        when (event) {
            is RecordingPipeline.Event.Transcribed -> {
                if (!event.partial) completeTranscript(event.text)
            }
            is RecordingPipeline.Event.NoSpeech -> {
                toast(if (event.silent) R.string.ime_no_speech_silent else R.string.ime_no_speech)
            }
            is RecordingPipeline.Event.Error -> {
                app.debugLog.log(
                    com.srs.android.data.DebugLog.Tag.APP,
                    "bubble dictation error",
                    event.message.take(200),
                )
                toast(event.message)
            }
            else -> Unit
        }
    }

    private fun completeTranscript(text: String) {
        if (text.isBlank()) return
        val inserted = runCatching {
            CallMicrophoneAccessibilityService.insertText(text)
        }.getOrDefault(false)
        if (inserted) {
            showDone()
        } else {
            // The pipeline persisted the transcript to History before emitting
            // Transcribed. Background clipboard writes are denied on Android
            // 10+ when the app is not focused and not the default IME, so do
            // not promise a copy; point at History instead.
            toast(R.string.bubble_insert_failed)
            setUi(Ui.IDLE)
            app.debugLog.log(
                com.srs.android.data.DebugLog.Tag.APP,
                "bubble transcript kept in History; insert unavailable",
                "len=${text.length}",
            )
        }
    }

    private fun showDone() {
        cancelDoneReset()
        setUi(Ui.DONE)
        val reset = Runnable {
            doneReset = null
            if (uiState == Ui.DONE) setUi(Ui.IDLE)
        }
        doneReset = reset
        handler.postDelayed(reset, DONE_VISIBLE_MS)
    }

    private fun cancelDoneReset() {
        doneReset?.let { handler.removeCallbacks(it) }
        doneReset = null
    }

    private fun toggleDictation() {
        val p = pipeline ?: return
        when (p.state.value) {
            RecordingPipeline.State.RECORDING,
            RecordingPipeline.State.STREAMING -> p.stop()
            RecordingPipeline.State.UPLOADING -> toast(R.string.ime_working)
            RecordingPipeline.State.IDLE,
            RecordingPipeline.State.ERROR -> startDictation(p)
        }
    }

    private fun startDictation(p: RecordingPipeline) {
        if (!hasMicPermission(this)) {
            toast(R.string.settings_bubble_needs_mic)
            return
        }
        if (!app.settings.isPairedNow()) {
            toast(R.string.ime_pair_to_continue)
            return
        }
        if (app.meeting.isActive) {
            toast(R.string.bubble_busy)
            return
        }
        // Read the host from disk, not from the StateFlow placeholder, so a
        // freshly restarted process never reports "unpaired" incorrectly.
        scope.launch {
            val host = runCatching { app.settings.loadHost() }.getOrDefault("")
            if (host.isBlank()) {
                toast(R.string.ime_pair_to_continue)
                return@launch
            }
            if (app.meeting.isActive) {
                toast(R.string.bubble_busy)
                return@launch
            }
            val state = p.state.value
            if (state != RecordingPipeline.State.IDLE && state != RecordingPipeline.State.ERROR) return@launch
            // Shared dictation handoff: if the keyboard is capturing, stop its
            // recording instead of refusing with "busy". The keyboard keeps
            // the delivery connection so its transcript still gets typed.
            val owner = DictationCoordinator.ownerOf()
            if (owner == DictationCoordinator.Owner.IME) {
                if (VoiceInputIMEService.stopDictationFromBubble()) {
                    setUi(Ui.IDLE)
                    return@launch
                }
                if (DictationCoordinator.ownerOf() != null) {
                    // Keyboard is still busy (for example uploading) and did
                    // not release its claim.
                    toast(R.string.bubble_busy)
                    return@launch
                }
            } else if (owner == DictationCoordinator.Owner.BUBBLE) {
                // Pipeline is IDLE/ERROR here, so our own leftover claim is stale.
                DictationCoordinator.release(DictationCoordinator.Owner.BUBBLE)
            }
            if (!DictationCoordinator.tryStart(DictationCoordinator.Owner.BUBBLE)) {
                toast(R.string.bubble_busy)
                return@launch
            }
            // Checked AFTER the handoff: the two pipelines share app.recorder,
            // so a coordinated keyboard capture was already stopped above. A
            // remaining active/paused recorder is an uncoordinated capture and
            // still means busy; release the claim we just took.
            if (app.recorder.isActive() || app.recorder.isPaused()) {
                DictationCoordinator.release(DictationCoordinator.Owner.BUBBLE)
                toast(R.string.bubble_busy)
                return@launch
            }
            // Insertion uses the accessibility service when available; without
            // it the transcript is still saved in History (see completeTranscript).
            app.debugLog.log(
                com.srs.android.data.DebugLog.Tag.APP,
                "bubble dictation start",
                "accessibility_enabled=${CallMicAccess.isEnabled(this@FloatingBubbleService)}" +
                    " accessibility_bound=${CallMicrophoneAccessibilityService.isBound()}",
            )
            cancelDoneReset()
            p.start(RecordingPipeline.Mode.BATCH)
            val started = p.state.value
            if (started != RecordingPipeline.State.RECORDING &&
                started != RecordingPipeline.State.STREAMING
            ) {
                // Start refused synchronously (busy recorder / update commit):
                // the state never changes, so release the claim here.
                DictationCoordinator.release(DictationCoordinator.Owner.BUBBLE)
            }
        }
    }

    /**
     * Called when the keyboard wants the mic while this bubble is recording.
     * Returns true only when a live capture was actually stopped; a stale
     * claim (pipeline idle/errored) is released and reported as false.
     */
    private fun stopDictationExternal(): Boolean {
        val p = pipeline ?: return false
        val st = p.state.value
        if (st != RecordingPipeline.State.RECORDING && st != RecordingPipeline.State.STREAMING) {
            if (st == RecordingPipeline.State.IDLE || st == RecordingPipeline.State.ERROR) {
                DictationCoordinator.release(DictationCoordinator.Owner.BUBBLE)
            }
            return false
        }
        p.stop()
        return true
    }

    // --- Overlay window -----------------------------------------------------

    private fun buildBubbleView(): Boolean {
        if (bubbleView != null) return true
        val size = dp(BUBBLE_DP)
        val icon = ImageView(this).apply {
            layoutParams = FrameLayout.LayoutParams(dp(26), dp(26), Gravity.CENTER)
            importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
        }
        val root = FrameLayout(this).apply {
            elevation = dp(8).toFloat()
            importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_YES
            setOnClickListener { toggleDictation() }
        }
        root.addView(icon)
        bubbleIcon = icon

        val bounds = usableBounds()
        val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
        val savedX = prefs.getInt(PREF_X, Int.MIN_VALUE)
        val savedY = prefs.getInt(PREF_Y, Int.MIN_VALUE)
        val defaultX = bounds.right - size - dp(12)
        val defaultY = bounds.top + ((bounds.height()) * 0.38f).toInt()
        val lp = WindowManager.LayoutParams(
            size,
            size,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT,
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = clampXHalf(if (savedX == Int.MIN_VALUE) defaultX else savedX, bounds, size)
            y = clampY(if (savedY == Int.MIN_VALUE) defaultY else savedY, bounds, size)
        }
        layoutParams = lp
        installTouch(root)
        return try {
            windowManager.addView(root, lp)
            isShowing = true
            bubbleView = root
            renderBubble()
            true
        } catch (e: Exception) {
            app.debugLog.logError("bubble window failed", e)
            bubbleView = null
            bubbleIcon = null
            layoutParams = null
            false
        }
    }

    private fun installTouch(root: View) {
        val slop = ViewConfiguration.get(this).scaledTouchSlop
        var activePointer = -1
        var downX = 0f
        var downY = 0f
        var startX = 0
        var startY = 0
        var dragging = false
        var bounds = usableBounds()
        var dragEpochAtDown = -1
        root.setOnTouchListener { view, event ->
            val lp = layoutParams
            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    activePointer = event.getPointerId(0)
                    downX = event.rawX
                    downY = event.rawY
                    startX = lp?.x ?: 0
                    startY = lp?.y ?: 0
                    dragging = false
                    dismissArmed = false
                    bounds = usableBounds()
                    dragEpochAtDown = dragEpoch
                    true
                }
                MotionEvent.ACTION_POINTER_DOWN -> {
                    // Keep following the original active pointer.
                    true
                }
                MotionEvent.ACTION_MOVE -> {
                    if (activePointer == -1 || dragEpochAtDown != dragEpoch) {
                        // Configuration changed mid-gesture: discard the drag
                        // rather than using stale bounds.
                        if (dismissArmed) {
                            dismissArmed = false
                            renderBubble()
                        }
                        dragging = false
                        activePointer = -1
                        return@setOnTouchListener true
                    }
                    if (lp == null) return@setOnTouchListener true
                    val index = event.findPointerIndex(activePointer)
                    if (index < 0) return@setOnTouchListener true
                    val dx = event.getRawX(index) - downX
                    val dy = event.getRawY(index) - downY
                    if (!dragging && hypot(dx, dy) > slop) dragging = true
                    if (dragging) {
                        lp.x = clampXHalf(startX + dx.toInt(), bounds, lp.width)
                        lp.y = clampY(startY + dy.toInt(), bounds, lp.height)
                        runCatching { windowManager.updateViewLayout(view, lp) }
                        val armed = BubbleDismiss.isArmed(
                            lp.y,
                            lp.height,
                            bounds.bottom,
                            dp(DISMISS_ZONE_DP),
                        )
                        if (armed != dismissArmed) {
                            dismissArmed = armed
                            renderBubble()
                        }
                    }
                    true
                }
                MotionEvent.ACTION_POINTER_UP -> {
                    val actionIndex = event.actionIndex
                    val lifted = event.getPointerId(actionIndex)
                    if (lifted == activePointer) {
                        val newIndex = if (actionIndex == 0) 1 else 0
                        if (newIndex < event.pointerCount && dragEpochAtDown == dragEpoch) {
                            // Hand the gesture to another finger without jumping.
                            activePointer = event.getPointerId(newIndex)
                            downX = event.getRawX(newIndex)
                            downY = event.getRawY(newIndex)
                            startX = lp?.x ?: 0
                            startY = lp?.y ?: 0
                        } else {
                            if (dismissArmed) {
                                dismissArmed = false
                                renderBubble()
                            }
                            dragging = false
                            activePointer = -1
                        }
                    }
                    true
                }
                MotionEvent.ACTION_UP -> {
                    if (dragEpochAtDown != dragEpoch || activePointer == -1) {
                        if (dismissArmed) {
                            dismissArmed = false
                            renderBubble()
                        }
                        dragging = false
                        activePointer = -1
                        return@setOnTouchListener true
                    }
                    if (dragging && dismissArmed) {
                        dismissByDrag()
                    } else if (dragging && lp != null) {
                        // Snap to the half-hidden edge rest position when the
                        // bubble was dropped in an outer edge region; otherwise
                        // keep it fully inside the usable bounds.
                        lp.x = BubbleGeometry.snapX(lp.x, lp.width, bounds.left, bounds.right)
                        runCatching { windowManager.updateViewLayout(view, lp) }
                        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                            .putInt(PREF_X, lp.x)
                            .putInt(PREF_Y, lp.y)
                            .apply()
                    } else {
                        view.performClick()
                    }
                    if (dismissArmed) {
                        dismissArmed = false
                        renderBubble()
                    }
                    dragging = false
                    activePointer = -1
                    true
                }
                MotionEvent.ACTION_CANCEL -> {
                    if (dismissArmed) {
                        dismissArmed = false
                        renderBubble()
                    }
                    dragging = false
                    activePointer = -1
                    true
                }
                else -> true
            }
        }
    }

    private fun isCaptureActive(): Boolean {
        val state = pipeline?.state?.value
        return state == RecordingPipeline.State.RECORDING ||
            state == RecordingPipeline.State.STREAMING
    }

    private fun dismissByDrag() {
        dismissArmed = false
        if (isCaptureActive()) {
            discardToastShown = true
            toast(R.string.bubble_discarded)
        } else {
            toast(R.string.bubble_turned_off)
        }
        scope.launch {
            runCatching { app.settings.setFloatingBubble(false) }
            stopSelf()
        }
    }

    private fun renderBubble() {
        val root = bubbleView ?: return
        val icon = bubbleIcon ?: return
        val bgColor: Int
        val iconRes: Int
        val descriptionRes: Int
        if (dismissArmed) {
            bgColor = COLOR_DISMISS
            iconRes = R.drawable.ic_cancel
            descriptionRes = R.string.bubble_cd_dismiss
        } else {
            when (uiState) {
                Ui.IDLE -> {
                    bgColor = COLOR_IDLE
                    iconRes = R.drawable.ic_mic
                    descriptionRes = R.string.bubble_cd_idle
                }
                Ui.RECORDING -> {
                    bgColor = COLOR_RECORDING
                    iconRes = R.drawable.ic_stop
                    descriptionRes = R.string.bubble_cd_recording
                }
                Ui.WORKING -> {
                    bgColor = COLOR_WORKING
                    iconRes = R.drawable.ic_mic
                    descriptionRes = R.string.bubble_cd_working
                }
                Ui.DONE -> {
                    bgColor = COLOR_DONE
                    iconRes = R.drawable.ic_check
                    descriptionRes = R.string.bubble_cd_done
                }
            }
        }
        root.background = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(bgColor)
            setStroke(dp(2), Color.argb(90, 255, 255, 255))
        }
        icon.setImageResource(iconRes)
        root.contentDescription = getString(descriptionRes)
    }

    private fun setUi(state: Ui) {
        if (uiState == state) return
        uiState = state
        isRecording = state == Ui.RECORDING || state == Ui.WORKING
        renderBubble()
        updateNotification()
    }

    private fun usableBounds(): Rect {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val metrics = windowManager.currentWindowMetrics
            val b = metrics.bounds
            val insets = metrics.windowInsets.getInsetsIgnoringVisibility(
                WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout()
            )
            return Rect(
                b.left + insets.left,
                b.top + insets.top,
                b.right - insets.right,
                b.bottom - insets.bottom,
            )
        }
        @Suppress("DEPRECATION")
        val real = android.util.DisplayMetrics()
        @Suppress("DEPRECATION")
        windowManager.defaultDisplay.getRealMetrics(real)
        val top = systemDimen("status_bar_height")
        val bottom = systemDimen("navigation_bar_height")
        return Rect(0, top, real.widthPixels, real.heightPixels - bottom)
    }

    private fun systemDimen(name: String): Int {
        val id = resources.getIdentifier(name, "dimen", "android")
        return if (id > 0) resources.getDimensionPixelSize(id) else 0
    }

    /** Horizontal clamp with half-hidden edge allowance (drag, restore, rotation). */
    private fun clampXHalf(x: Int, bounds: Rect, size: Int): Int =
        BubbleGeometry.clampX(x, size, bounds.left, bounds.right)

    private fun clampY(y: Int, bounds: Rect, size: Int): Int =
        y.coerceIn(bounds.top, maxOf(bounds.top, bounds.bottom - size))

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    private fun toast(resId: Int) {
        Toast.makeText(applicationContext, getString(resId), Toast.LENGTH_SHORT).show()
    }

    private fun toast(message: String) {
        Toast.makeText(applicationContext, message, Toast.LENGTH_SHORT).show()
    }

    companion object {
        /** Live service instance, used by the keyboard to stop a bubble capture. */
        @Volatile private var instance: FloatingBubbleService? = null

        /**
         * Stop a live bubble capture on behalf of the keyboard. Returns true
         * when a recording was actually stopped; a stale claim is released and
         * reported as false so the caller can claim the mic itself.
         */
        fun stopDictationFromBubble(): Boolean {
            val svc = instance ?: run {
                DictationCoordinator.release(DictationCoordinator.Owner.BUBBLE)
                return false
            }
            if (Looper.myLooper() == Looper.getMainLooper()) {
                return svc.stopDictationExternal()
            }
            val latch = CountDownLatch(1)
            var result = false
            Handler(Looper.getMainLooper()).post {
                result = svc.stopDictationExternal()
                latch.countDown()
            }
            return try {
                latch.await(1, TimeUnit.SECONDS)
                result
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                false
            }
        }

        /** Whether the bubble overlay window is currently attached (visible). */
        @Volatile var isShowing: Boolean = false
            private set

        /** True while the bubble's pipeline is recording or uploading a dictation. */
        @Volatile var isRecording: Boolean = false
            private set

        private const val NOTIF_ID = 4711
        private const val CHANNEL_ID = "voxnote_bubble"
        private const val ACTION_DISABLE = "com.srs.android.bubble.DISABLE"
        private const val NOTIF_OPEN_REQUEST = 4712
        private const val NOTIF_DISABLE_REQUEST = 4713
        private const val PREFS = "srs_bubble"
        private const val PREF_X = "x"
        private const val PREF_Y = "y"
        private const val BUBBLE_DP = 56
        private const val DISMISS_ZONE_DP = 16
        private const val DONE_VISIBLE_MS = 1000L

        private val COLOR_IDLE = 0xFF2BB3C0.toInt()
        private val COLOR_RECORDING = 0xFFE5484D.toInt()
        private val COLOR_WORKING = 0xFF1C2748.toInt()
        private val COLOR_DONE = 0xFF3FB950.toInt()
        private val COLOR_DISMISS = 0xFFE5484D.toInt()

        fun hasMicPermission(context: Context): Boolean =
            ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) ==
                PackageManager.PERMISSION_GRANTED

        fun hasOverlayPermission(context: Context): Boolean =
            Settings.canDrawOverlays(context)

        /** Both permissions needed before the overlay foreground service may start. */
        fun canRun(context: Context): Boolean =
            hasMicPermission(context) && hasOverlayPermission(context)

        /**
         * Start the bubble. Call only while a VoxNote Activity or the visible
         * keyboard is in the foreground: the service is a microphone FGS and
         * Android 14+ rejects starting one from the background.
         */
        fun start(context: Context): Boolean {
            if (!canRun(context)) return false
            return runCatching {
                ContextCompat.startForegroundService(
                    context,
                    Intent(context, FloatingBubbleService::class.java),
                )
                true
            }.onFailure {
                SrsApplication.instance.debugLog.logError("bubble start failed", it)
            }.getOrDefault(false)
        }

        fun stop(context: Context) {
            runCatching { context.stopService(Intent(context, FloatingBubbleService::class.java)) }
        }
    }
}
