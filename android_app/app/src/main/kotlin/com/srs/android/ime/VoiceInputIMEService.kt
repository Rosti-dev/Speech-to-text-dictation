package com.srs.android.ime

import android.Manifest
import android.animation.ObjectAnimator
import android.animation.PropertyValuesHolder
import android.content.Intent
import android.content.Context
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.inputmethodservice.InputMethodService
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import android.text.InputType
import android.view.KeyEvent
import android.view.LayoutInflater
import android.view.MotionEvent
import android.view.View
import android.view.animation.AccelerateDecelerateInterpolator
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.view.inputmethod.InputConnection
import android.widget.ImageButton
import android.widget.ImageView
import android.widget.TextView
import android.widget.Toast
import androidx.core.content.ContextCompat
import com.srs.android.MainActivity
import com.srs.android.R
import com.srs.android.SrsApplication
import com.srs.android.audio.AudioChunker
import com.srs.android.audio.AudioSourceSelector
import com.srs.android.audio.CallAudioRoute
import com.srs.android.audio.CallMicAccess
import com.srs.android.audio.RecordingPipeline
import com.srs.android.audio.RecordingService
import com.srs.android.audio.TranscriptNotifier
import com.srs.android.data.DebugLog
import com.srs.android.data.DestinationGate
import com.srs.android.data.HealthMonitor
import com.srs.android.data.LocaleHelper
import com.srs.android.data.TranscriptText
import com.srs.android.overlay.DictationCoordinator
import com.srs.android.overlay.FloatingBubbleService
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.math.abs

/**
 * The Futo-style voice input IME for the SpeechRecognitionSystem host.
 *
 * The candidate view presents a large microphone button while the IME is the
 * active keyboard. Tapping it starts a recording; tapping again stops and
 * submits to the host's /asr; the returned text is committed into the
 * currently focused editor via [currentInputConnection].
 *
 * The control bar carries the escape hatches needed to leave the IME: a
 * keyboard button that switches back to the user's normal keyboard, a chevron
 * that hides the keyboard, and quick toggles for the dictation target and the
 * streaming mode. The host-status dot surfaces /health reachability and a
 * duration timer shows how long the current dictation has been running.
 *
 * If the user has not paired the Android app with a host yet, we route to
 * [MainActivity] so they can. The IME then waits for the user to retraverse
 * back to their text field.
 *
 * Streaming vs. batch: the recording mode is picked from the user's settings
 * (`streaming` → STREAM, else `livePreview` → PREVIEW, else BATCH). Recordings
 * survive input-view re-creation (rotation): [onFinishInputView] only schedules
 * a grace finalize, cancelled if the input view returns first.
 */
class VoiceInputIMEService : InputMethodService() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    /**
     * Apply the user's app language to the keyboard as well. The keyboard is a
     * separate component with its own base context, so the Application-level
     * wrap does not reach it.
     */
    override fun attachBaseContext(newBase: Context) {
        super.attachBaseContext(LocaleHelper.wrap(newBase))
    }

    /** UI-thread handler for switch verification, grace finalize and key repeat. */
    private val handler = Handler(Looper.getMainLooper())

    private var pipeline: RecordingPipeline? = null
    private var healthMonitor: HealthMonitor? = null
    private var view: View? = null
    /** True while the input keyboard is on screen. */
    @Volatile private var inputViewVisible = false
    /** True when the one-row compact layout is inflated. */
    @Volatile private var compactMode = false
    /** 1 s duration redraw while capturing; stopped when idle. */
    private var durationTicker: Job? = null

    // Bound views from res/layout/ime_input_view.xml.
    private var statusText: TextView? = null
    private var previewText: TextView? = null
    private var durationText: TextView? = null
    private var micButton: ImageButton? = null
    private var cancelRecordingButton: ImageButton? = null
    private var hostPill: View? = null
    private var hostDot: View? = null
    private var targetChip: View? = null
    private var targetIcon: ImageView? = null
    private var targetLabel: TextView? = null
    private var streamChip: View? = null
    private var streamLabel: TextView? = null

    /** Subtle pulse shown while recording; cancelled when capture stops. */
    private var micPulse: ObjectAnimator? = null

    // Foreground-anchor bookkeeping (see the state collector in
    // [ensurePipeline]): the IME anchors each dictation in RecordingService
    // (mic-type FGS) so Android 14+ won't kill the capture when the user
    // backgrounds the phone mid-recording.
    private var serviceAnchored = false
    private var stopRequested = false
    private var sawActiveState = false

    /**
     * Auto-start fires once per keyboard appearance. After a session ends we
     * suppress re-starting for the SAME editor package (e.g. right after the
     * user stopped and sent a message); reopening the keyboard
     * (onFinishInputView) or moving to another app's field re-arms it.
     */
    @Volatile private var suppressAutoStartForPackage: String? = null

    /**
     * Accumulated display text for the 2-line preview. In STREAM mode the host
     * emits word deltas; we append them here so the preview shows the running
     * transcript. Reset at the start of every session and on view re-creation.
     */
    @Volatile private var sessionAccum = ""

    /**
     * Stop scheduled by [onFinishInputView] so a rotation/hide doesn't lose the
     * recording. Cancelled by [onStartInputView] if the keyboard comes straight
     * back (rotation), in which case the capture simply continues.
     */
    private var finishFinalize: Runnable? = null

    /**
     * Real editor identity. An InputConnection object is not a stable
     * identity: apps calling restartInput (Compose, WebView, RN) get a new
     * connection object for the SAME field. Delivery and recovery therefore
     * compare this epoch, and always commit through the live
     * currentInputConnection.
     */
    private val editorEpoch = EditorEpochTracker()
    private var deliveryEditorEpoch: Long = -1L
    /** EditorInfo shape (package/field/inputType/imeOptions) of the dictation field. */
    private var deliveryFingerprint: EditorFingerprint? = null
    private var deliverySessionId: String? = null

    /**
     * Where a parked keyboard dictation may be re-inserted once the host is
     * reachable again: only the same editor (epoch + fingerprint), the same
     * session, while the input view is still visible and within the short
     * window.
     */
    private data class RecoveryTarget(
        val requestId: String,
        val editorEpoch: Long,
        val fingerprint: EditorFingerprint?,
        val armedAtMs: Long,
    )
    private var recoveryTarget: RecoveryTarget? = null

    // --- Keep-open bookkeeping ---------------------------------------------
    // A keyboard-started capture keeps the keyboard on screen even if the
    // system hides the input view (for example a transient focus/post/keyboard
    // transition). Runs only when the hide was not our own hide button.
    private var selfHideRequested = false
    private val keepOpenHandler = Handler(Looper.getMainLooper())
    private var keepOpenAttempts = 0
    @Volatile private var keepOpenEpoch = 0
    private var lastKeepOpenAtMs = 0L

    // --- Space-bar drag bookkeeping (cursor movement) ----------------------
    private var spaceDownX = 0f
    private var spaceLastStepX = 0f
    private var spaceDragging = false

    /** Holds the backspace key down: initial pause, then steady repeat. */
    private val backspaceRepeat = object : Runnable {
        override fun run() {
            deleteBackward()
            handler.postDelayed(this, BACKSPACE_REPEAT_MS)
        }
    }

    override fun onCreate() {
        super.onCreate()
        instance = this
        alive = true
        // The IME has its own pipeline instance but also needs /health to be
        // polled for the candidate-view status, independently of the Activity's
        // ViewModel (which only exists while MainActivity is alive). We run a
        // lightweight monitor here so recording can be gated on reachability
        // even when the IME is foregrounded without the Activity.
        val app = SrsApplication.instance
        healthMonitor = HealthMonitor(
            api = app.api,
            token = { app.settings.loadToken() },
            host = { app.settings.host.value },
            port = { app.settings.port.value },
        )
        // We instantiate the pipeline lazily on first use.
        ensurePipeline()
        startControlCollectors()
    }

    private fun ensurePipeline() {
        if (pipeline != null) return
        val app = SrsApplication.instance
        val chunker = AudioChunker(app.chunkDir)
        pipeline = RecordingPipeline(
            recorder = app.recorder,
            chunker = chunker,
            api = app.api,
            token = { app.settings.loadToken() },
            language = { app.settings.language.value },
            debugLog = app.debugLog,
            chunkSecondsMillis = app.settings.chunkMillis.value.toLong(),
            pendingStore = app.pending,
            jobTarget = { app.settings.jobTarget((healthMonitor?.status?.value as? HealthMonitor.Status.Ok)?.addresses.orEmpty(), healthMonitor?.status?.value) },
            hostOutputAllowed = { hostOutputAllowed() },
            // Unknown (first check still running) = try now; known offline,
            // auth or server problem = park immediately.
            hostReady = {
                when (val s = healthMonitor?.status?.value) {
                    is HealthMonitor.Status.Ok -> s.ready
                    HealthMonitor.Status.Idle -> true
                    else -> false
                }
            },
            previewAllowed = { (healthMonitor?.status?.value as? HealthMonitor.Status.Ok)?.let { it.ready && !it.busy } == true },
            retryPriority = { inputViewVisible },
            retryTick = app.pendingRetryTicks,
            mediaFocus = app.mediaFocus,
            persistTranscript = { job, text -> app.persistJobTranscript(job, text) },
        )
        // Collect events so we can update the candidate view and commit final
        // transcript into the active editor.
        scope.launch {
            pipeline!!.events.collect { ev -> handlePipelineEvent(ev) }
        }
        // Foreground-anchor lifecycle + mic/duration UI sync. The anchor goes
        // up before recorder start (see [startRecordingSession]) and comes down
        // once the pipeline settles: IDLE after a stop/cancel, or ERROR when a
        // stop was requested or the recorder never captured anything.
        scope.launch {
            pipeline!!.state.collect { st -> handlePipelineState(st) }
        }
    }

    private fun pipelineCapturing(): Boolean {
        val st = pipeline?.state?.value
        return st == RecordingPipeline.State.RECORDING || st == RecordingPipeline.State.STREAMING
    }

    /**
     * Background recovery/retry/error events must not overwrite the status of a
     * live recording. While capturing, only events carrying the current session
     * id may update the visible status (they are logged regardless).
     */
    private fun shouldShowStatus(sessionId: String?): Boolean =
        !pipelineCapturing() || (sessionId != null && sessionId == deliverySessionId)

    private suspend fun handlePipelineEvent(ev: RecordingPipeline.Event) {
        val app = SrsApplication.instance
        when (ev) {
            is RecordingPipeline.Event.Preview -> {                // Display only - live preview is NEVER typed, and it must not
                // pollute sessionAccum (the delta accumulator), otherwise the
                // next partial would duplicate the already-displayed text.
                withContext(Dispatchers.Main) {
                    if (ev.sessionId == deliverySessionId && ev.sessionId == pipeline?.sessionId)
                        previewText?.text = ev.text
                }
            }
            is RecordingPipeline.Event.Transcribed -> {
                withContext(Dispatchers.Main) {
                    if (ev.sessionId != deliverySessionId || ev.sessionId != pipeline?.sessionId) return@withContext
                    val toHost = ev.destination == "host" // Frozen job target, never current Settings.
                    if (ev.destination == "notes") {
                        // Saved as a note by the persist path; never typed.
                        sessionAccum = if (ev.partial) sessionAccum + ev.text else ev.text
                        previewText?.text = sessionAccum
                        if (!ev.partial) statusText?.text = getString(R.string.ime_saved_to_notes)
                        return@withContext
                    }
                    if (!toHost) {
                        val current = EditorFingerprint.from(currentInputEditorInfo)
                        if (!ImeDeliveryPolicy.allowed(
                                deliveryEditorEpoch, editorEpoch.epoch,
                                deliveryFingerprint, current,
                                currentInputConnection != null,
                            )
                        ) {
                            statusText?.text = getString(R.string.ime_editor_changed_history)
                            app.debugLog.log(
                                DebugLog.Tag.COPY,
                                "IME delivery blocked",
                                "reason=editor_changed delivery_epoch=$deliveryEditorEpoch " +
                                    "editor_epoch=${editorEpoch.epoch} delivery=$deliveryFingerprint " +
                                    "current=$current connection=${currentInputConnection != null}",
                            )
                            return@withContext
                        }
                    }
                    if (!toHost && ev.text.isNotBlank()) {
                        val chunks = commitTranscribed(ev.text, ev.sessionId)
                        app.debugLog.log(
                            DebugLog.Tag.COPY,
                            if (chunks > 0) "IME inserted" else "IME commitText failed",
                            "len=${ev.text.length} chunks=$chunks",
                        )
                    }
                    if (ev.sessionId != deliverySessionId || ev.sessionId != pipeline?.sessionId) return@withContext
                    sessionAccum = if (ev.partial) sessionAccum + ev.text else ev.text
                    previewText?.text = sessionAccum
                    if (!ev.partial) statusText?.text = ev.text.take(120)
                }
            }
            is RecordingPipeline.Event.Parked -> {
                // A retryable phone dictation just parked: remember the exact
                // field it came from so recovery can re-insert into the same
                // editor while the keyboard is still visible.
                withContext(Dispatchers.Main) {
                    if (ev.sessionId == deliverySessionId && ev.retryable &&
                        ev.destination == "phone" &&
                        ImeDeliveryPolicy.allowed(
                            deliveryEditorEpoch, editorEpoch.epoch,
                            deliveryFingerprint,
                            EditorFingerprint.from(currentInputEditorInfo),
                            currentInputConnection != null,
                        )
                    ) {
                        recoveryTarget = RecoveryTarget(
                            ev.sessionId, deliveryEditorEpoch, deliveryFingerprint,
                            SystemClock.elapsedRealtime(),
                        )
                    }
                }
                app.debugLog.log(
                    DebugLog.Tag.APP,
                    "IME parked session",
                    "id=${ev.sessionId} dest=${ev.destination} retryable=${ev.retryable}",
                )
            }
            is RecordingPipeline.Event.Recovered -> {
                var inserted = false
                withContext(Dispatchers.Main) {
                    val target = recoveryTarget
                    val idleBetweenCaptures = pipeline?.sessionId == null &&
                        (pipeline?.state?.value == RecordingPipeline.State.IDLE ||
                            pipeline?.state?.value == RecordingPipeline.State.ERROR)
                    val withinWindow = target != null &&
                        SystemClock.elapsedRealtime() - target.armedAtMs <= RECOVERY_INSERT_WINDOW_MS
                    if (target != null && ev.sessionId != null && target.requestId == ev.sessionId &&
                        ev.destination == "phone" && ev.text.isNotBlank() && inputViewVisible &&
                        ImeDeliveryPolicy.allowed(
                            target.editorEpoch, editorEpoch.epoch,
                            target.fingerprint,
                            EditorFingerprint.from(currentInputEditorInfo),
                            currentInputConnection != null,
                        ) &&
                        withinWindow && idleBetweenCaptures
                    ) {
                        val chunks = commitRecoveredText(target.editorEpoch, target.fingerprint, ev.text)
                        if (chunks > 0) {
                            recoveryTarget = null
                            sessionAccum = ev.text
                            previewText?.text = ev.text
                            statusText?.text = ev.text.take(120)
                            inserted = true
                            app.debugLog.log(
                                DebugLog.Tag.COPY,
                                "IME recovered into field",
                                "len=${ev.text.length} chunks=$chunks",
                            )
                            return@withContext
                        }
                    }
                    // Not inserted: clear the target once its editor is gone.
                    if (recoveryTarget != null && recoveryTarget?.editorEpoch != editorEpoch.epoch) {
                        recoveryTarget = null
                    }
                    // Never auto-type old audio into a potentially unrelated field.
                    // A background recovery must not overwrite the status of a live
                    // recording (that produced a false "no speech" message).
                    if (shouldShowStatus(ev.sessionId)) {
                        statusText?.text = when {
                            ev.text.isBlank() -> "No speech detected in saved recording"
                            ev.destination == "host" -> "Sent a saved recording to PC"
                            else -> getString(R.string.ime_recovered_history)
                        }
                    }
                    // Make the completion visible even when the keyboard is
                    // hidden or the original field changed.
                    if (ev.destination == "phone" && ev.text.isNotBlank()) {
                        TranscriptNotifier.showTranscriptReady(applicationContext, ev.text)
                    }
                    // The queue may be empty now: let a hidden-keyboard poller
                    // stop instead of polling the host forever.
                    if (!inputViewVisible) stopHealthIfNoPending()
                }
                if (!inserted) {
                    app.debugLog.log(
                        DebugLog.Tag.ASR,
                        "recovered saved recording",
                        "len=${ev.text.length} shown=${shouldShowStatus(ev.sessionId)}",
                    )
                }
            }
            is RecordingPipeline.Event.Retrying -> {
                // Visible feedback while an upload (or a background pending
                // flush) is backing off and retrying. Background retries stay
                // out of the status line while the user is recording.
                if (shouldShowStatus(ev.sessionId)) {
                    withContext(Dispatchers.Main) {
                        statusText?.text = "${ev.message} (${ev.attempt}/${ev.maxAttempts})"
                    }
                }
            }
            is RecordingPipeline.Event.NoSpeech -> {
                if (ev.sessionId != deliverySessionId) return
                withContext(Dispatchers.Main) {
                    sessionAccum = ""
                    previewText?.text = ""
                    statusText?.text = if (ev.silent) {
                        getString(R.string.ime_no_speech_silent)
                    } else {
                        getString(R.string.ime_no_speech)
                    }
                }
                app.debugLog.log(
                    DebugLog.Tag.ASR,
                    "IME: no speech detected",
                    "silent=${ev.silent} peak_amplitude=${ev.peakAmplitude}",
                )
            }
            is RecordingPipeline.Event.Error -> {
                val msg = ev.message
                // Start-time refusals (busy recorder / update commit) never
                // reached a capture state, so release the anchor here too: the
                // busy branch emits Error without a state change.
                if (msg.contains("Another recording is already active", ignoreCase = true) ||
                    msg.contains("update is being installed", ignoreCase = true)
                ) {
                    withContext(Dispatchers.Main) { teardownRecordingAnchor() }
                }
                if (shouldShowStatus(ev.sessionId)) {
                    withContext(Dispatchers.Main) {
                        statusText?.text = if (msg.contains("Saved for retry", ignoreCase = true)) {
                            getString(R.string.ime_saved_for_retry)
                        } else {
                            "Error: ${msg.take(100)}"
                        }
                    }
                }
                app.debugLog.logError("IME: $msg")
            }
            is RecordingPipeline.Event.Uploaded -> {
                withContext(Dispatchers.Main) {
                    statusText?.text = "uploaded in ${ev.latencyMs}ms"
                }
            }
            is RecordingPipeline.Event.QualityReport -> {
                if (app.settings.sendingQuality.value) {
                    val json = org.json.JSONObject().apply {
                        put("language", ev.language)
                        put("audio_ms", ev.audioDurationMs)
                        put("transcribe_ms", ev.transcribeMs)
                        put("text_length", ev.textLength)
                        put("text_preview", ev.textPreview)
                        put("model", ev.model)
                        put("chunk_index", ev.chunkIndex)
                    }.toString()
                    app.logShipper?.enqueueQuality(json)
                }
            }
        }
    }

    private suspend fun handlePipelineState(st: RecordingPipeline.State) {
        // Keep the mic glyph and duration timer in sync with the pipeline even
        // across view re-creation (rotation) and grace finalize.
        withContext(Dispatchers.Main) {
            setMicRecording(
                st == RecordingPipeline.State.RECORDING ||
                    st == RecordingPipeline.State.STREAMING
            )
            // Prevent automatic screen sleep while capturing or finishing an
            // upload; clear it as soon as the pipeline settles.
            view?.keepScreenOn = st == RecordingPipeline.State.RECORDING ||
                st == RecordingPipeline.State.STREAMING ||
                st == RecordingPipeline.State.UPLOADING
            syncCancelButton(st)
            renderDuration()
            if (st == RecordingPipeline.State.UPLOADING) {
                statusText?.text = getString(R.string.ime_uploading)
            }
        }
        if (st == RecordingPipeline.State.RECORDING ||
            st == RecordingPipeline.State.STREAMING
        ) {
            startDurationTicker()
        } else {
            stopDurationTicker()
        }
        when (st) {
            RecordingPipeline.State.RECORDING,
            RecordingPipeline.State.STREAMING -> {
                sawActiveState = true
                // Keep health polling alive while the capture is active, even
                // if the keyboard hides during a grace finalize.
                healthMonitor?.start()
            }
            RecordingPipeline.State.IDLE -> {
                // One-shot auto-start: after a session ends, do not auto-start
                // again for the same app until the keyboard is closed/reopened
                // or the user moves to a different app's field.
                if (sawActiveState) {
                    suppressAutoStartForPackage = currentInputEditorInfo?.packageName
                }
                teardownRecordingAnchor()
                cancelKeepOpenAttempts()
                DictationCoordinator.release(DictationCoordinator.Owner.IME)
                if (!inputViewVisible) stopHealthIfNoPending()
            }
            RecordingPipeline.State.ERROR -> {
                if (stopRequested || !sawActiveState || !SrsApplication.instance.recorder.isActive()) {
                    teardownRecordingAnchor()
                }
                cancelKeepOpenAttempts()
                DictationCoordinator.release(DictationCoordinator.Owner.IME)
                if (!inputViewVisible) stopHealthIfNoPending()
            }
            else -> Unit
        }
    }

    /**
     * Stop the health poller once the keyboard is hidden, unless a retryable
     * saved job still needs the monitor to notice the host coming back.
     * Sidecar scanning happens on IO, never on the main thread.
     */
    private fun stopHealthIfNoPending() {
        scope.launch {
            val app = SrsApplication.instance
            val pending = runCatching {
                app.pending.hasRetryableForHost(app.settings.jobTarget().hostIdentity)
            }.getOrDefault(false)
            if (!pending) {
                withContext(Dispatchers.Main) {
                    if (!inputViewVisible) healthMonitor?.stop()
                }
            }
        }
    }

    /** 1 s timer redraw while capturing; never runs while idle. */
    private fun startDurationTicker() {
        if (durationTicker != null) return
        durationTicker = scope.launch {
            while (true) {
                withContext(Dispatchers.Main) { renderDuration() }
                delay(1000L)
            }
        }
    }

    private fun stopDurationTicker() {
        durationTicker?.cancel()
        durationTicker = null
    }

    /**
     * Watch the state the control bar renders: host reachability, dictation
     * target, streaming mode, keyboard height. Every UI write is bounced to the
     * Main thread. Launched once in [onCreate]; the render helpers are null-safe
     * so they can no-op until (or after) a view exists.
     */
    private fun startControlCollectors() {
        val app = SrsApplication.instance
        scope.launch {
            var previous: HealthMonitor.Status? = null
            healthMonitor?.status?.collect { st ->
                withContext(Dispatchers.Main) {
                    renderHostStatus(st)
                    // Keep the mic color truthful while recording: red when the
                    // upload will go through, amber while the host is down (the
                    // recording is still captured and parked for retry).
                    val pst = pipeline?.state?.value
                    if (pst == RecordingPipeline.State.RECORDING ||
                        pst == RecordingPipeline.State.STREAMING
                    ) {
                        setMicRecording(true)
                    }
                }
                // Remember the host's per-device remote-typing answer and stop
                // offering "To: PC" when it says no.
                if (st is HealthMonitor.Status.Ok) {
                    runCatching { app.settings.setRemoteOutputGranted(st.remoteOutputAllowed) }
                    if (!st.remoteOutputAllowed && app.settings.outputDestination.value == "host") {
                        runCatching { app.settings.setOutputDestination("phone") }
                    }
                    withContext(Dispatchers.Main) {
                        renderTargetChip(effectiveDestination(app.settings.outputDestination.value))
                    }
                }
                // The moment the host becomes READY (model loaded), flush
                // anything that failed while it was down. Ok(loading) is not
                // enough - an upload then would just wait out the cold start.
                val ready = (st as? HealthMonitor.Status.Ok)?.ready == true
                val wasReady = (previous as? HealthMonitor.Status.Ok)?.ready == true
                if (ready && !wasReady) {
                    withContext(Dispatchers.IO) { pipeline?.flushPending() }
                }
                previous = st
                // A hidden keyboard keeps polling only while retryable pending
                // audio needs the monitor; stop it once no owner leaves any.
                if (!inputViewVisible) stopHealthIfNoPending()
            }
        }
        scope.launch {
            app.settings.outputDestination.collect { dest ->
                withContext(Dispatchers.Main) {
                    val effective = effectiveDestination(dest)
                    renderTargetChip(effective)
                    // Also catches a destination changed outside the chip
                    // (for example in the app's Settings) while this
                    // keyboard's recording is still open. No-op when idle.
                    pipeline?.updateDestination(effective)
                }
            }
        }
        scope.launch {
            app.settings.streaming.collect { on ->
                withContext(Dispatchers.Main) { renderStreamChip(on) }
            }
        }
        scope.launch {
            app.settings.keyboardHeightFraction.collect { fraction ->
                withContext(Dispatchers.Main) { applyKeyboardHeight(fraction) }
            }
        }
        scope.launch {
            app.settings.compactKeyboard.collect { compact ->
                val changed = compactMode != compact
                compactMode = compact
                // Re-inflate so the change applies immediately when returning
                // from Settings, without waiting for the next keyboard open.
                if (changed) {
                    withContext(Dispatchers.Main) {
                        if (view != null) setInputView(onCreateInputView())
                    }
                }
            }
        }
        // 1s duration ticker is started only while RECORDING/STREAMING in
        // handlePipelineState; an always-on ticker would wake the CPU forever.
    }

    // --- Control rendering -------------------------------------------------

    private fun renderHostStatus(status: HealthMonitor.Status) {
        // Green = ready, amber = reachable but the model is still loading,
        // red = offline / server error / token problem, gray = checking.
        val colorRes = when {
            status is HealthMonitor.Status.Ok && status.ready -> R.color.health_ok
            status is HealthMonitor.Status.Ok -> R.color.health_warn
            status is HealthMonitor.Status.Idle -> R.color.health_idle
            else -> R.color.health_err
        }
        val labelRes = when {
            status is HealthMonitor.Status.Ok && status.ready -> R.string.ime_host_online
            status is HealthMonitor.Status.Ok -> R.string.ime_host_loading
            status is HealthMonitor.Status.Idle -> R.string.ime_host_checking
            status is HealthMonitor.Status.Unauthorized -> R.string.ime_pair_again
            status is HealthMonitor.Status.IdentityProblem -> R.string.ime_pair_again
            else -> R.string.ime_host_offline
        }
        hostDot?.backgroundTintList =
            ColorStateList.valueOf(ContextCompat.getColor(this, colorRes))
        // Dot-only bar: the label lives in the accessibility description.
        val label = if (status is HealthMonitor.Status.Ok) "Host ${status.label.lowercase()}" else getString(labelRes)
        hostPill?.contentDescription = label
        hostDot?.contentDescription = label
    }

    /** Host's live per-device answer, or the last remembered grant offline. */
    private fun hostOutputAllowed(): Boolean {
        val live = (healthMonitor?.status?.value as? HealthMonitor.Status.Ok)?.remoteOutputAllowed
        return DestinationGate.hostAllowed(live, SrsApplication.instance.settings.remoteOutputGranted.value)
    }

    /** Never show or target the PC while the host has not allowed it. */
    private fun effectiveDestination(dest: String): String =
        DestinationGate.effectiveDestination(dest, hostOutputAllowed())

    private fun renderTargetChip(destination: String) {
        targetIcon?.setImageResource(
            when (destination) {
                "notes" -> R.drawable.ic_note
                "host" -> R.drawable.ic_monitor
                else -> R.drawable.ic_phone
            }
        )
        targetLabel?.text = getString(
            when (destination) {
                "notes" -> R.string.ime_to_notes
                "host" -> R.string.ime_to_pc
                else -> R.string.ime_to_phone
            }
        )
    }

    private fun renderStreamChip(streaming: Boolean) {
        streamLabel?.text = getString(if (streaming) R.string.ime_stream else R.string.ime_batch)
    }

    /** Root keyboard height = screen fraction (clamped 0.15..0.55). */
    private fun applyKeyboardHeight(fraction: Float) {
        if (compactMode) {
            // Wrap the single row; the height slider applies to the full layout.
            view?.minimumHeight = 0
            return
        }
        val f = fraction.coerceIn(MIN_HEIGHT_FRACTION, MAX_HEIGHT_FRACTION)
        view?.minimumHeight = (resources.displayMetrics.heightPixels * f.toDouble()).toInt()
    }

    /** m:ss timer, seeded from [RecordingPipeline.startedAtMillis]; hidden when idle. */
    private fun renderDuration() {
        val tv = durationText ?: return
        val p = pipeline
        val st = p?.state?.value
        if (p == null || (st != RecordingPipeline.State.RECORDING &&
                st != RecordingPipeline.State.STREAMING)
        ) {
            tv.visibility = View.GONE
            tv.text = ""
            return
        }
        val started = p.startedAtMillis
        val elapsedMs = if (started > 0L) System.currentTimeMillis() - started else 0L
        val totalSec = (elapsedMs / 1000L).coerceAtLeast(0L)
        val mm = totalSec / 60L
        val ss = totalSec % 60L
        tv.text = "%d:%02d".format(mm, ss)
        tv.visibility = View.VISIBLE
    }

    /**
     * Mic state: teal idle, red recording, AMBER recording while the host is
     * not usable. Recording is NEVER blocked by an offline host - the audio is
     * captured and parked in the pending queue for automatic retry, and the
     * amber button tells the user that's what will happen.
     */
    private fun setMicRecording(recording: Boolean) {
        val mic = micButton ?: return
        mic.setImageResource(if (recording) R.drawable.ic_stop else R.drawable.ic_mic)
        val colorRes = when {
            !recording -> R.color.ime_mic_idle
            hostUsable() -> R.color.ime_mic_recording
            else -> R.color.ime_mic_recording_offline
        }
        mic.backgroundTintList = ColorStateList.valueOf(
            ContextCompat.getColor(this, colorRes)
        )
        mic.contentDescription =
            getString(if (recording) R.string.ime_stop_recording else R.string.ime_start_recording)
        if (recording) startMicPulse(mic) else stopMicPulse(mic)
    }

    /** True when the host can take an upload right now (model ready). */
    private fun hostUsable(): Boolean = when (val s = healthMonitor?.status?.value) {
        is HealthMonitor.Status.Ok -> s.ready
        HealthMonitor.Status.Idle -> false
        else -> false
    }

    /** Host reachable but its model has not finished loading yet. */
    private fun hostLoading(): Boolean =
        (healthMonitor?.status?.value as? HealthMonitor.Status.Ok)?.ready == false

    /** Re-seed the mic glyph and timer from the live pipeline state. */
    private fun syncMicFromState() {
        val st = pipeline?.state?.value
        setMicRecording(
            st == RecordingPipeline.State.RECORDING ||
                st == RecordingPipeline.State.STREAMING
        )
        view?.keepScreenOn = st == RecordingPipeline.State.RECORDING ||
            st == RecordingPipeline.State.STREAMING ||
            st == RecordingPipeline.State.UPLOADING
        syncCancelButton(st)
        renderDuration()
    }

    private fun syncCancelButton(state: RecordingPipeline.State?) {
        val capturing = state == RecordingPipeline.State.RECORDING || state == RecordingPipeline.State.STREAMING
        cancelRecordingButton?.visibility = if (capturing) View.VISIBLE else View.GONE
        cancelRecordingButton?.isEnabled = capturing
    }

    private fun startMicPulse(mic: View) {
        if (micPulse != null) return
        micPulse = ObjectAnimator.ofPropertyValuesHolder(
            mic,
            PropertyValuesHolder.ofFloat(View.SCALE_X, 1f, 1.05f, 1f),
            PropertyValuesHolder.ofFloat(View.SCALE_Y, 1f, 1.05f, 1f),
        ).apply {
            duration = 1100L
            repeatCount = ObjectAnimator.INFINITE
            interpolator = AccelerateDecelerateInterpolator()
            start()
        }
    }

    private fun stopMicPulse(mic: View) {
        micPulse?.cancel()
        micPulse = null
        mic.scaleX = 1f
        mic.scaleY = 1f
    }

    private fun dp(value: Int): Int =
        (value * resources.displayMetrics.density).toInt()

    private fun launchAppForPairing() {
        val pi = Intent(this, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        startActivity(pi)
        Toast.makeText(this, R.string.ime_pair_to_continue, Toast.LENGTH_LONG).show()
    }

    /**
     * CRITICAL escape hatch: get the user off this IME and back onto their
     * normal text keyboard.
     *
     * The destination is chosen here and never by the system: an explicit
     * "switch to this component" request is sent and the result is verified
     * against that component. `switchToPreviousInputMethod()` is only a last
     * resort, because on several OEMs (Samsung One UI is the reported one) it
     * advances to the NEXT keyboard instead of the previous one.
     *
     * Escalation is verification-driven: switchInputMethod, setInputMethod
     * with our token, switchToPreviousInputMethod, then the picker. Each step
     * is checked against the real active component, so an OEM that silently
     * ignores one spelling reaches the next one. The picker is the final
     * escape hatch, so the user is never trapped.
     */
    private fun switchAwayFromIme(compact: Boolean = compactMode) {
        val log = SrsApplication.instance.debugLog
        val imm = getSystemService(InputMethodManager::class.java)
        val others = imm?.enabledInputMethodList
            ?.filter { it.packageName != packageName }
            .orEmpty()
        log.log(
            DebugLog.Tag.APP,
            "IME: switch away requested",
            "compact=$compact self=$packageName others=${others.map { it.id }}",
        )
        if (others.isEmpty()) {
            Toast.makeText(this, R.string.ime_no_other_keyboard, Toast.LENGTH_LONG).show()
            openImeSettings()
            return
        }

        val rememberedId = SrsApplication.instance.imeMemory.lastOtherIme()
            .ifBlank { SrsApplication.instance.settings.lastOtherIme.value }
        val targetId = ImeSwitchTarget.choose(rememberedId, others.map { it.id })
        if (targetId == null) {
            // Several keyboards are enabled and none was ever recorded as the
            // one the user came from. Picking blindly is what sent people to
            // the wrong keyboard, so ask. The pick is remembered, so this
            // happens at most once per unrecognised setup.
            log.log(
                DebugLog.Tag.APP,
                "IME: no remembered keyboard",
                "show picker instead of guessing among ${others.size}",
            )
            showImePicker()
            return
        }
        log.log(
            DebugLog.Tag.APP,
            "IME: direct switch target",
            "id=$targetId remembered=${rememberedId.isNotBlank()}",
        )
        if (attemptSwitchInputMethod(targetId, log)) {
            scheduleSwitchVerify(targetId, STAGE_SWITCH_INPUT, compact, corrected = false)
        } else {
            // First spelling failed immediately; start the escalation now.
            verifySwitch(targetId, STAGE_SWITCH_INPUT, compact, corrected = false)
        }
    }

    /**
     * First spelling: [InputMethodService.switchInputMethod] is the documented
     * API for the active IME and needs no window token. It returns void and
     * silently does nothing when an OEM ignores it, so success is never
     * assumed: [verifySwitch] checks the real component and escalates.
     */
    private fun attemptSwitchInputMethod(targetId: String, log: DebugLog): Boolean = try {
        switchInputMethod(targetId)
        log.log(DebugLog.Tag.APP, "IME: switchInputMethod", "target=$targetId")
        true
    } catch (e: Exception) {
        log.logError("IME: switchInputMethod failed", e)
        false
    }

    /**
     * Second spelling: [InputMethodManager.setInputMethod] with this IME's own
     * window token. This is the path that worked on the Samsung phone in 1.1;
     * it is now actually reached whenever switchInputMethod did not change
     * the active component.
     */
    private fun attemptLegacySetInputMethod(
        imm: InputMethodManager?,
        targetId: String,
        log: DebugLog,
    ): Boolean {
        if (imm == null) {
            log.log(DebugLog.Tag.APP, "IME: setInputMethod skipped", "no InputMethodManager")
            return false
        }
        val token = window?.window?.attributes?.token
            ?: window?.window?.decorView?.windowToken
        if (token == null) {
            log.log(DebugLog.Tag.APP, "IME: setInputMethod skipped", "no window token")
            return false
        }
        return try {
            imm.setInputMethod(token, targetId)
            log.log(DebugLog.Tag.APP, "IME: setInputMethod", "target=$targetId")
            true
        } catch (e: Exception) {
            log.logError("IME: setInputMethod failed", e)
            false
        }
    }

    private fun tryPreviousSwitch(log: DebugLog): Boolean = try {
        val ok = switchToPreviousInputMethod()
        log.log(DebugLog.Tag.APP, "IME: switchToPreviousInputMethod", "ok=$ok")
        ok
    } catch (e: Exception) {
        log.logError("IME: switchToPreviousInputMethod failed", e)
        false
    }

    private fun scheduleSwitchVerify(
        targetId: String,
        stage: Int,
        compact: Boolean,
        corrected: Boolean,
    ) {
        handler.postDelayed(
            { verifySwitch(targetId, stage, compact, corrected) },
            SWITCH_VERIFY_DELAY_MS,
        )
    }

    /** True only for a well-formed component that is not this IME. */
    private fun isOtherKeyboard(current: String?): Boolean =
        ImeSwitchTarget.isOther(current, packageName)

    /**
     * Verify the keyboard against the intended component and escalate in
     * order until the user is on another keyboard:
     *   1. switchInputMethod (first spelling)
     *   2. setInputMethod with our window token (second spelling)
     *   3. switchToPreviousInputMethod (OEM fallback)
     *   4. the system keyboard picker (guaranteed escape)
     *
     * If the system lands on a different valid keyboard, it is corrected once
     * with the second spelling; after that an off-IME landing is accepted so
     * the user is never bounced between keyboards. A missing or malformed
     * default-IME setting is treated as "still here, keep escalating", never
     * as success.
     */
    private fun verifySwitch(
        targetId: String,
        stage: Int,
        compact: Boolean,
        corrected: Boolean,
    ) {
        val log = SrsApplication.instance.debugLog
        val current = currentInputMethodId()
        if (current != null && ImeSwitchTarget.matches(current, targetId)) {
            log.log(DebugLog.Tag.APP, "IME: switch confirmed", "current=$current")
            return
        }
        if (isOtherKeyboard(current)) {
            if (!corrected) {
                log.log(
                    DebugLog.Tag.APP,
                    "IME: switch landed elsewhere - correcting",
                    "current=$current target=$targetId",
                )
                val imm = getSystemService(InputMethodManager::class.java)
                if (attemptLegacySetInputMethod(imm, targetId, log)) {
                    scheduleSwitchVerify(targetId, STAGE_LEGACY, compact, corrected = true)
                } else {
                    log.log(DebugLog.Tag.APP, "IME: correction failed - showing picker")
                    showImePicker()
                }
                return
            }
            // Off this IME but not where we asked. Accept it rather than
            // bounce the user between keyboards.
            log.log(
                DebugLog.Tag.APP,
                "IME: switch ended on another keyboard",
                "current=$current",
            )
            return
        }

        // Still on this IME, or the setting is unreadable/malformed.
        when (stage) {
            STAGE_SWITCH_INPUT -> {
                log.log(
                    DebugLog.Tag.APP,
                    "IME: switchInputMethod did not take - trying setInputMethod",
                    "target=$targetId",
                )
                val imm = getSystemService(InputMethodManager::class.java)
                if (attemptLegacySetInputMethod(imm, targetId, log)) {
                    scheduleSwitchVerify(targetId, STAGE_LEGACY, compact, corrected)
                } else {
                    escalateToPrevious(targetId, compact, corrected)
                }
            }
            STAGE_LEGACY -> {
                log.log(
                    DebugLog.Tag.APP,
                    "IME: direct switches did not take - trying previous",
                    "compact=$compact target=$targetId",
                )
                escalateToPrevious(targetId, compact, corrected)
            }
            else -> {
                log.log(
                    DebugLog.Tag.APP,
                    "IME: previous switch did not take - showing picker",
                    "compact=$compact current=${current ?: "?"}",
                )
                showImePicker()
            }
        }
    }

    private fun escalateToPrevious(targetId: String, compact: Boolean, corrected: Boolean) {
        val log = SrsApplication.instance.debugLog
        if (tryPreviousSwitch(log)) {
            scheduleSwitchVerify(targetId, STAGE_PREVIOUS, compact, corrected)
        } else {
            log.log(DebugLog.Tag.APP, "IME: previous switch unavailable - showing picker")
            showImePicker()
        }
    }

    /** The system's current default IME, or null when it cannot be read. */
    private fun currentInputMethodId(): String? = try {
        Settings.Secure.getString(
            contentResolver, Settings.Secure.DEFAULT_INPUT_METHOD
        )?.takeIf { it.isNotBlank() }
    } catch (e: Exception) {
        null
    }

    /** Explicit user choice: the system keyboard picker. */
    private fun showImePicker() {
        val log = SrsApplication.instance.debugLog
        // Visible feedback for the compact-keyboard escape path; if the picker
        // is slow or suppressed the user still knows what is being asked.
        runCatching {
            Toast.makeText(this, R.string.ime_choose_keyboard, Toast.LENGTH_SHORT).show()
        }
        val imm = getSystemService(InputMethodManager::class.java)
        if (imm == null) {
            log.log(DebugLog.Tag.APP, "IME: showInputMethodPicker unavailable - opening settings")
            openImeSettings()
            return
        }
        try {
            imm.showInputMethodPicker()
            log.log(DebugLog.Tag.APP, "IME: showInputMethodPicker")
        } catch (e: Exception) {
            log.logError("IME: showInputMethodPicker failed", e)
            openImeSettings()
        }
    }

    private fun openImeSettings() {
        try {
            startActivity(
                Intent(Settings.ACTION_INPUT_METHOD_SETTINGS)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            )
        } catch (e: Exception) {
            SrsApplication.instance.debugLog.logError("IME: open IME settings failed", e)
        }
    }

    /**
     * Main-thread delivery with a fresh session/connection check per chunk.
     * Yield between pieces so a long transcript cannot trap the keyboard or
     * block editor changes. Final text is already durably available in History.
     */
    private suspend fun commitTranscribed(text: String, sessionId: String): Int {
        if (text.isBlank()) return 0
        val parts = withContext(Dispatchers.Default) { TranscriptText.chunks(text) }
        var written = 0
        for (part in parts) {
            // Fresh connection and editor check every chunk: a same-field
            // restartInput swaps the connection object while the editor stays
            // the same; a real field change is refused by epoch/fingerprint.
            val connection = currentInputConnection ?: return written
            if (sessionId != deliverySessionId || sessionId != pipeline?.sessionId) return written
            if (!ImeDeliveryPolicy.allowed(
                    deliveryEditorEpoch, editorEpoch.epoch,
                    deliveryFingerprint, EditorFingerprint.from(currentInputEditorInfo),
                    connectionAvailable = true,
                )
            ) return written
            if (!connection.commitText(part, 1)) return written
            written++
            delay(8)
        }
        val tail = currentInputConnection
        if (tail != null && sessionId == deliverySessionId && sessionId == pipeline?.sessionId &&
            ImeDeliveryPolicy.allowed(
                deliveryEditorEpoch, editorEpoch.epoch,
                deliveryFingerprint, EditorFingerprint.from(currentInputEditorInfo),
                connectionAvailable = true,
            ) && text.last() in ".!?" ) {
            tail.commitText(" ", 1)
        }
        return written
    }

    /**
     * Recovered keyboard dictation: chunked insert into the remembered field.
     * Unlike [commitTranscribed] it is tied to the editor epoch + fingerprint
     * and the idle-between-captures condition (sessionId == null), re-checked
     * per chunk through the live currentInputConnection so a new capture or a
     * real field change aborts the insert cleanly.
     */
    private suspend fun commitRecoveredText(
        expectedEpoch: Long,
        expectedFingerprint: EditorFingerprint?,
        text: String,
    ): Int {
        if (text.isBlank()) return 0
        val parts = withContext(Dispatchers.Default) { TranscriptText.chunks(text) }
        var written = 0
        for (part in parts) {
            val connection = currentInputConnection ?: return written
            if (pipeline?.sessionId != null || !inputViewVisible) return written
            if (!ImeDeliveryPolicy.allowed(
                    expectedEpoch, editorEpoch.epoch,
                    expectedFingerprint, EditorFingerprint.from(currentInputEditorInfo),
                    connectionAvailable = true,
                )
            ) return written
            if (!connection.commitText(part, 1)) return written
            written++
            delay(8)
        }
        val tail = currentInputConnection
        if (tail != null && pipeline?.sessionId == null && inputViewVisible &&
            ImeDeliveryPolicy.allowed(
                expectedEpoch, editorEpoch.epoch,
                expectedFingerprint, EditorFingerprint.from(currentInputEditorInfo),
                connectionAvailable = true,
            ) && text.last() in ".!?" ) {
            tail.commitText(" ", 1)
        }
        return written
    }

    /**
     * True when the dictation target is the host PC. In this mode the virtual
     * keys (space/backspace/enter) are remote-control keys for the PC instead
     * of local edits.
     */
    private fun isRemoteMode(): Boolean =
        DestinationGate.remoteKeysAllowed(
            SrsApplication.instance.settings.outputDestination.value,
            hostOutputAllowed(),
        )

    /** Fire-and-forget one virtual key at the host (remote mode). */
    private fun sendRemoteKey(key: String) {
        val app = SrsApplication.instance
        scope.launch {
            try {
                val ok = app.api.sendKey(
                    token = app.settings.loadToken(),
                    host = app.settings.host.value,
                    port = app.settings.port.value,
                    key = key,
                )
                if (!ok) {
                    app.debugLog.log(DebugLog.Tag.APP, "remote key rejected", "key=$key")
                }
            } catch (e: Exception) {
                if (e is kotlinx.coroutines.CancellationException) throw e
                app.debugLog.logError("remote key '$key' failed", e)
            }
        }
    }

    /** Backspace: remote key in host mode; else delete one unit, fall back to DEL. */
    private fun deleteBackward() {
        if (isRemoteMode()) {
            sendRemoteKey("backspace")
            return
        }
        val ic = currentInputConnection ?: return
        if (!ic.deleteSurroundingText(1, 0)) {
            ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DEL))
            ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_UP, KeyEvent.KEYCODE_DEL))
        }
    }

    private fun commitSpace() {
        if (isRemoteMode()) {
            sendRemoteKey("space")
            return
        }
        currentInputConnection?.commitText(" ", 1)
    }

    /**
     * Enter: remote key in host mode; locally prefer the editor's own action
     * (send/search/go) and fall back to a raw ENTER key event.
     */
    private fun commitEnter() {
        if (isRemoteMode()) {
            sendRemoteKey("enter")
            return
        }
        val ic = currentInputConnection ?: return
        val info = currentInputEditorInfo
        val action = info?.imeOptions?.and(EditorInfo.IME_MASK_ACTION)
            ?: EditorInfo.IME_ACTION_NONE
        val noEnterAction =
            (info?.imeOptions?.and(EditorInfo.IME_FLAG_NO_ENTER_ACTION) ?: 0) != 0
        if (!noEnterAction && action != EditorInfo.IME_ACTION_NONE &&
            action != EditorInfo.IME_ACTION_UNSPECIFIED
        ) {
            sendDefaultEditorAction(true)
        } else {
            ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_ENTER))
            ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_UP, KeyEvent.KEYCODE_ENTER))
        }
    }

    private fun sendDpadKey(keyCode: Int) {
        val ic = currentInputConnection ?: return
        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, keyCode))
        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_UP, keyCode))
    }

    override fun onCreateInputView(): View {
        val app = SrsApplication.instance
        compactMode = app.settings.compactKeyboard.value
        val layout = if (compactMode) R.layout.ime_compact_view else R.layout.ime_input_view
        val root = LayoutInflater.from(this).inflate(layout, null)
        view = root

        statusText = root.findViewById(R.id.imeStatusText)
        previewText = root.findViewById(R.id.imePreviewText)
        durationText = root.findViewById(R.id.imeDurationText)
        micButton = root.findViewById(R.id.imeMicButton)
        cancelRecordingButton = root.findViewById(R.id.imeCancelButton)
        hostPill = root.findViewById(R.id.imeHostPill)
        hostDot = root.findViewById(R.id.imeHostDot)
        targetChip = root.findViewById(R.id.imeTargetChip)
        targetIcon = root.findViewById(R.id.imeTargetIcon)
        targetLabel = root.findViewById(R.id.imeTargetLabel)
        streamChip = root.findViewById(R.id.imeStreamChip)
        streamLabel = root.findViewById(R.id.imeStreamLabel)
        // Streaming is no longer a user option: previews always run
        // display-only and the final transcript is one batch upload.
        streamChip?.visibility = View.GONE
        val micArea = root.findViewById<View>(R.id.imeMicArea)
        val mic = micButton!!

        // Configurable height: screen fraction clamped to a usable range. The
        // compact layout wraps its single row (~10% of the screen) instead.
        applyKeyboardHeight(app.settings.keyboardHeightFraction.value)

        // Size the circle to ~60% of the mic area's smaller side (96-220dp);
        // the low floor keeps a usable mic even at the smallest keyboard height.
        // A layout-change listener (not one-shot doOnLayout) lets the mic follow
        // live keyboard-height changes; the width==diameter guard stops loops.
        // The compact layout has no mic area: its mic is a fixed 46dp key.
        micArea?.addOnLayoutChangeListener { area, _, _, _, _, _, _, _, _ ->
            val minDim = minOf(area.width, area.height)
            val diameter = (minDim * 0.60f).toInt().coerceIn(dp(96), dp(220))
            val lp = mic.layoutParams
            if (lp.width != diameter) {
                lp.width = diameter
                lp.height = diameter
                mic.layoutParams = lp
                val inset = (diameter * 0.30f).toInt()
                mic.setPadding(inset, inset, inset, inset)
            }
        }

        // Escape hatches. Both layouts bind the same switch button; log the
        // layout so a compact-mode failure is visible in Diagnostics instead
        // of looking like an ignored tap.
        root.findViewById<ImageButton>(R.id.imeKeyboardButton)?.apply {
            isClickable = true
            isEnabled = true
            setOnClickListener {
                SrsApplication.instance.debugLog.log(
                    DebugLog.Tag.APP,
                    "IME: keyboard button tapped",
                    "compact=$compactMode layout=${if (compactMode) "compact" else "full"}",
                )
                switchAwayFromIme(compact = compactMode)
            }
            setOnLongClickListener {
                showImePicker()
                true
            }
        }
        root.findViewById<ImageButton>(R.id.imeHideButton)
            ?.setOnClickListener {
                selfHideRequested = true
                requestHideSelf(0)
            }
        root.findViewById<ImageButton>(R.id.imeSettingsButton)?.setOnClickListener {
            startActivity(
                Intent(this, MainActivity::class.java)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            )
        }
        root.findViewById<ImageButton>(R.id.imeHistoryButton)?.setOnClickListener {
            startActivity(
                Intent(this, MainActivity::class.java)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    .putExtra(MainActivity.EXTRA_OPEN_SCREEN, MainActivity.SCREEN_HISTORY)
            )
        }
        // A meeting started from the keyboard keeps running after the
        // keyboard is closed, because the recorder lives in the app process
        // and holds a microphone foreground service.
        root.findViewById<ImageButton>(R.id.imeMeetingButton)?.setOnClickListener {
            val meeting = app.meeting
            if (meeting.isActive) {
                meeting.stop()
                Toast.makeText(this, R.string.ime_meeting_stopped, Toast.LENGTH_SHORT).show()
            } else {
                if (meeting.start()) {
                    Toast.makeText(this, R.string.ime_meeting_started, Toast.LENGTH_SHORT).show()
                    selfHideRequested = true
                    requestHideSelf(0)
                } else {
                    Toast.makeText(this, R.string.ime_meeting_busy, Toast.LENGTH_SHORT).show()
                }
            }
        }

        mic.setOnClickListener { onMicTapped() }
        cancelRecordingButton?.setOnClickListener { onCancelRecordingTapped() }
        // Tapping the dot probes immediately. Do NOT paint it "checking" gray
        // first: the status flow only emits on a CHANGED value, so a probe that
        // confirms the same state would leave the dot stuck gray (reported).
        hostPill?.setOnClickListener {
            healthMonitor?.boost(true)
            healthMonitor?.checkNow()
        }
        targetChip?.setOnClickListener {
            val current = effectiveDestination(app.settings.outputDestination.value)
            // Cycle: phone -> host (only while allowed) -> notes -> phone.
            val next = when (current) {
                "host" -> "notes"
                "notes" -> "phone"
                else -> if (hostOutputAllowed()) {
                    "host"
                } else {
                    Toast.makeText(this, R.string.ime_remote_not_allowed, Toast.LENGTH_SHORT).show()
                    return@setOnClickListener
                }
            }
            // Apply to a recording already in progress before the preference
            // write: the user may tap Stop right after the chip, and the job
            // must not race the DataStore update. No-op when idle.
            pipeline?.updateDestination(next)
            scope.launch { app.settings.setOutputDestination(next) }
        }
        setupBottomRow(root)

        // Seed the controls from current process state; the collectors keep
        // them in sync afterwards (including externally-made changes).
        renderHostStatus(healthMonitor?.status?.value ?: HealthMonitor.Status.Idle)
        renderTargetChip(effectiveDestination(app.settings.outputDestination.value))
        renderStreamChip(app.settings.streaming.value)
        syncMicFromState()
        statusText?.text = getString(R.string.ime_ready)

        return root
    }

    /**
     * Bottom row gestures:
     *  - Backspace: tap deletes once; hold repeats after 400ms every 70ms.
     *  - Space: tap commits a space; hold + horizontal drag moves the cursor,
     *    one DPAD step per 24dp, only after the 16dp slop is exceeded.
     * Both keys stay active while recording, and all pending repeat callbacks
     * are cancelled on ACTION_UP/CANCEL (and in [onDestroy]).
     */
    private fun setupBottomRow(root: View) {
        val backspace = root.findViewById<ImageButton>(R.id.imeBackspaceButton)
        backspace.setOnTouchListener { v, e ->
            when (e.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    v.isPressed = true
                    deleteBackward()
                    handler.postDelayed(backspaceRepeat, BACKSPACE_HOLD_DELAY_MS)
                    true
                }
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    v.isPressed = false
                    handler.removeCallbacks(backspaceRepeat)
                    true
                }
                else -> true
            }
        }

        val space = root.findViewById<TextView>(R.id.imeSpaceButton)
        space.setOnTouchListener { v, e ->            when (e.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    v.isPressed = true
                    spaceDownX = e.rawX
                    spaceLastStepX = e.rawX
                    spaceDragging = false
                    true
                }
                MotionEvent.ACTION_MOVE -> {
                    if (!spaceDragging &&
                        abs(e.rawX - spaceDownX) > dp(SPACE_DRAG_SLOP_DP)
                    ) {
                        spaceDragging = true
                    }
                    if (spaceDragging) {
                        val step = dp(SPACE_CURSOR_STEP_DP)
                        var delta = e.rawX - spaceLastStepX
                        while (abs(delta) >= step) {
                            val dir = if (delta > 0) {
                                KeyEvent.KEYCODE_DPAD_RIGHT
                            } else {
                                KeyEvent.KEYCODE_DPAD_LEFT
                            }
                            sendDpadKey(dir)
                            val advance = if (delta > 0) step else -step
                            spaceLastStepX += advance
                            delta -= advance
                        }
                    }
                    true
                }
                MotionEvent.ACTION_UP -> {
                    v.isPressed = false
                    if (!spaceDragging) commitSpace()
                    spaceDragging = false
                    true
                }
                MotionEvent.ACTION_CANCEL -> {
                    v.isPressed = false
                    spaceDragging = false
                    true
                }
                else -> true
            }
        }

        val enter = root.findViewById<ImageButton>(R.id.imeEnterButton)
        enter.setOnClickListener { commitEnter() }
    }

    override fun onStartInput(attribute: EditorInfo?, restarting: Boolean) {
        // Track the real editor: restarting=true for the same package + field
        // keeps the epoch (same-field restartInput), anything else bumps it.
        editorEpoch.onStartInput(attribute?.packageName, attribute?.fieldId ?: 0, restarting)
        super.onStartInput(attribute, restarting)
    }

    override fun onStartInputView(info: EditorInfo?, restarting: Boolean) {
        super.onStartInputView(info, restarting)
        inputViewVisible = true
        keyboardVisible = true
        selfHideRequested = false
        // A different editor means the old field can never receive recovery.
        if (recoveryTarget != null && recoveryTarget?.editorEpoch != editorEpoch.epoch) {
            recoveryTarget = null
        }
        cancelKeepOpenAttempts()
        // The keyboard is visible: poll /health faster AND probe once right
        // now, so the status dot answers "would dictation work?" immediately
        // instead of showing a stale value from minutes ago. Polling is stopped
        // again when the keyboard hides (see onFinishInputView).
        healthMonitor?.start()
        healthMonitor?.boost(true)
        healthMonitor?.checkNow()
        // Rotation/hide → back again: keep the recording alive.
        cancelGraceFinalize()
        // Re-seed mic glyph/state/timer from the (possibly still-running)
        // pipeline before deciding whether to auto-start.
        syncMicFromState()
        // Host reachable but cold-loading: say so, so the delay is explained.
        if (hostLoading()) statusText?.text = getString(R.string.ime_host_loading)

        val app = SrsApplication.instance
        // If the floating bubble is enabled, bring it back when the process
        // was restarted while another app was in front. The keyboard is
        // visible here, so starting the microphone FGS is allowed.
        scope.launch {
            // Disk read, not the StateFlow placeholder: a cold process would
            // otherwise report the bubble as off on the first keyboard open.
            val bubbleOn = runCatching { app.settings.loadFloatingBubble() }.getOrDefault(false)
            if (bubbleOn) {
                withContext(Dispatchers.Main) {
                    if (inputViewVisible &&
                        FloatingBubbleService.canRun(this@VoiceInputIMEService)
                    ) {
                        FloatingBubbleService.start(this@VoiceInputIMEService)
                    }
                }
            }
        }
        val p = pipeline ?: return
        val hasMic = ContextCompat.checkSelfPermission(
            this, Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        // Auto-start only on a fresh editor: the IDLE check prevents a second
        // start when rotation re-fires onStartInputView mid-recording.
        if (app.settings.autoStart.value &&
            // Only a fresh keyboard open auto-starts - not a field switch
            // (restarting) and not immediately after a session in this app.
            !restarting &&
            info?.packageName != suppressAutoStartForPackage &&
            app.settings.isPairedNow() &&
            hasMic &&
            p.state.value == RecordingPipeline.State.IDLE &&
            isSafeToAutoStart(info)
        ) {
            startRecordingSession()
        }
    }

    /** Password/TYPE_NULL fields must never be auto-recorded. */
    private fun isSafeToAutoStart(info: EditorInfo?): Boolean {
        val type = info?.inputType ?: return false
        if (type == InputType.TYPE_NULL) return false
        if (type and InputType.TYPE_TEXT_VARIATION_PASSWORD != 0) return false
        return true
    }

    private fun onCancelRecordingTapped() {
        val p = pipeline ?: return
        if (!p.discardCurrentRecording()) {
            if (p.state.value == RecordingPipeline.State.UPLOADING)
                statusText?.text = getString(R.string.recording_cancel_unavailable)
            return
        }
        cancelGraceFinalize()
        deliveryEditorEpoch = -1L
        deliveryFingerprint = null
        deliverySessionId = null
        recoveryTarget = null
        suppressAutoStartForPackage = currentInputEditorInfo?.packageName
        sessionAccum = ""
        setPreview("")
        setMicRecording(false)
        syncCancelButton(p.state.value)
        renderDuration()
        teardownRecordingAnchor()
        statusText?.text = getString(R.string.recording_discarded)
    }

    private fun onMicTapped() {
        val p = pipeline ?: return
        when (p.state.value) {
            RecordingPipeline.State.IDLE,
            RecordingPipeline.State.ERROR -> startRecordingSession()
            RecordingPipeline.State.UPLOADING -> {
                // An upload is already in flight; re-stopping would reset the
                // button glyphs contradictorily. The foreground anchor stays up
                // until the pipeline settles.
                statusText?.text = getString(R.string.ime_working)
            }
            else -> {
                // Mark the session as ending; the state collector tears the
                // anchor down once the pipeline reaches IDLE (or ERROR after
                // this point). Upload is network, not mic, so the anchor may
                // briefly outlive recorder.stop() - that's fine.
                stopRequested = true
                p.stop()
                setMicRecording(false)
                statusText?.text = getString(R.string.ime_uploading)
            }
        }
    }

    /** All start gates + foreground anchor + recorder start (shared by tap/auto). */
    private fun startRecordingSession() {
        // Inspect pairing state synchronously; if no token, route to MainActivity.
        val app = SrsApplication.instance
        // A fresh capture supersedes any older parked session's insert target.
        recoveryTarget = null
        if (!app.settings.isPairedNow()) {
            launchAppForPairing()
            return
        }
        // If RECORD_AUDIO hasn't been granted, recording would just fail into a
        // cryptic MediaRecorder error. Route to MainActivity, which requests it.
        val hasMic = ContextCompat.checkSelfPermission(
            this, Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        if (!hasMic) {
            statusText?.text = getString(R.string.ime_mic_permission_needed)
            launchAppForPermission()
            return
        }
        // NOTE: an unreachable host must NOT block recording (user request):
        // we capture anyway, the pipeline parks the audio for retry, and the
        // mic shows AMBER while the host is unusable.
        val p = pipeline ?: return
        if (p.state.value != RecordingPipeline.State.IDLE &&
            p.state.value != RecordingPipeline.State.ERROR
        ) {
            return
        }
        if (app.meeting.isActive) {
            statusText?.text = getString(R.string.bubble_busy)
            return
        }
        // Shared dictation handoff: if the floating mic is capturing, stop its
        // recording instead of starting a second one. The tap does not also
        // start a keyboard capture; the bubble's transcript still arrives.
        val owner = DictationCoordinator.ownerOf()
        if (owner == DictationCoordinator.Owner.BUBBLE) {
            if (FloatingBubbleService.stopDictationFromBubble()) {
                statusText?.text = getString(R.string.ime_stopped_bubble)
                return
            }
            if (DictationCoordinator.ownerOf() == DictationCoordinator.Owner.BUBBLE) {
                // Bubble is still busy (for example uploading) and did not
                // release its claim.
                statusText?.text = getString(R.string.bubble_busy)
                return
            }
        } else if (owner == DictationCoordinator.Owner.IME) {
            // The pipeline is IDLE/ERROR here, so any leftover IME claim is stale.
            DictationCoordinator.release(DictationCoordinator.Owner.IME)
        }
        if (!DictationCoordinator.tryStart(DictationCoordinator.Owner.IME)) {
            statusText?.text = getString(R.string.bubble_busy)
            return
        }
        // Checked AFTER the handoff: the two capture pipelines share
        // app.recorder, so a coordinated bubble capture was already stopped
        // above. A remaining active/paused recorder is an uncoordinated
        // capture (app dictation on MainScreen/Notes) and still means busy;
        // release the claim we just took.
        if (app.recorder.isActive() || app.recorder.isPaused()) {
            DictationCoordinator.release(DictationCoordinator.Owner.IME)
            statusText?.text = getString(R.string.bubble_busy)
            return
        }
        // A fresh capture must not race leftover keep-open retries from the
        // previous session.
        cancelKeepOpenAttempts()
        // Anchor the session in the mic-type foreground service BEFORE the
        // recorder opens the mic, so an active dictation survives backgrounding
        // on Android 14+. If the anchor can't start (FGS-launch restriction,
        // denied POST_NOTIFICATIONS on API 33+ and OEM quirks), proceed anyway -
        // recording still works while the IME is foregrounded.
        stopRequested = false
        sawActiveState = false
        serviceAnchored = RecordingService.start(this, RecordingService.CALLER_IME)
        if (!serviceAnchored) {
            SrsApplication.instance.debugLog.log(
                DebugLog.Tag.RECORDER,
                "IME: foreground anchor start refused",
                "continuing unanchored",
            )
        }
        // Previews are display-only and the final transcript is one batch
        // upload; the old streaming/batch/preview user choice is gone.
        val mode = RecordingPipeline.Mode.PREVIEW
        sessionAccum = ""
        setPreview("")
        // Capture diagnostics: a system-wide mic mute produces a perfectly
        // decodable but silent recording (empty transcript, ~12.5 kbps Opus).
        val audioManager = runCatching {
            getSystemService(android.media.AudioManager::class.java)
        }.getOrNull()
        val micMuted = runCatching { audioManager?.isMicrophoneMute == true }.getOrDefault(false)
        val audioMode = runCatching { audioManager?.mode }.getOrNull()
        val inCall = AudioSourceSelector.isCallMode(audioMode ?: android.media.AudioManager.MODE_NORMAL)
        val activeRecordings = runCatching {
            audioManager?.activeRecordingConfigurations?.size
        }.getOrNull()
        val callExemption = CallMicAccess.isEnabled(this)
        SrsApplication.instance.debugLog.log(
            DebugLog.Tag.RECORDER,
            "IME mic preflight",
            "muted=$micMuted mode=$audioMode in_call=$inCall active_recordings=$activeRecordings " +
                "inputs=${CallAudioRoute.inputTypes(audioManager)} " +
                "call_route=${CallAudioRoute.communicationLabel(audioManager)} " +
                "call_exemption=$callExemption anchored=$serviceAnchored",
        )
        p.start(mode)
        // The busy branch emits Error without changing the state, so the
        // state collector will not run: release the anchor explicitly if the
        // pipeline did not actually enter a capture state.
        if (p.state.value == RecordingPipeline.State.IDLE ||
            p.state.value == RecordingPipeline.State.ERROR
        ) {
            teardownRecordingAnchor()
            DictationCoordinator.release(DictationCoordinator.Owner.IME)
            return
        }
        deliveryEditorEpoch = editorEpoch.epoch
        deliveryFingerprint = EditorFingerprint.from(currentInputEditorInfo)
        deliverySessionId = p.sessionId
        // Anything saved from a previous disconnect can go out now.
        p.flushPending()
        setMicRecording(true)
        statusText?.text = when {
            micMuted -> getString(R.string.ime_mic_muted)
            // Android gives an active voice/VoIP call priority and may deliver
            // silence to this app. With the accessibility-service exemption
            // enabled the call capture keeps working, so only warn when the
            // exemption is off. The recording proceeds either way; the peak
            // diagnostic and the empty-result message make a real block explicit.
            inCall && !callExemption -> getString(R.string.ime_call_active)
            hostUsable() && serviceAnchored -> getString(R.string.ime_recording)
            hostUsable() -> getString(R.string.ime_recording_unanchored)
            hostLoading() -> getString(R.string.ime_recording_host_loading)
            // Health has not answered yet: do not claim the host is offline.
            healthMonitor?.status?.value is HealthMonitor.Status.Idle ->
                getString(R.string.ime_recording)
            else -> getString(R.string.ime_recording_offline)
        }
    }

    private fun setPreview(text: String) {
        previewText?.text = text
    }

    private fun launchAppForPermission() {
        val pi = Intent(this, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        startActivity(pi)
        Toast.makeText(this, R.string.ime_return_to_keyboard, Toast.LENGTH_LONG).show()
    }

    /**
     * Release the IME's claim on the foreground anchor, if we hold one. The
     * service tracks callers, so this only removes the IME's own claim - an
     * in-app session keeps its anchor. RecordingService.stop never throws: it
     * removes the claim and hands the stop to the service in-process if the
     * intent cannot be queued. There is deliberately no stopService fallback:
     * stopping the service while a foreground promotion is still pending is a
     * crash path (ForegroundServiceDidNotStartInTimeException).
     */
    private fun teardownRecordingAnchor() {
        if (!serviceAnchored) return
        serviceAnchored = false
        stopRequested = false
        RecordingService.stop(this, RecordingService.CALLER_IME)
    }

    /**
     * Rotation/hide must not kill an in-flight dictation. Instead of cancelling,
     * schedule a short grace finalize: [pipeline.stop] preserves + uploads the
     * audio. If [onStartInputView] fires first (rotation) the finalize is
     * cancelled and the capture continues.
     */
    override fun onFinishInputView(finishingInput: Boolean) {
        // A keyboard dictation in progress keeps the keyboard open unless the
        // hide was our own hide button (or the meeting-start hide) or the
        // input is truly finishing. The re-show runs on the dedicated handler
        // so it never conflicts with the grace-finalize runnable.
        val recording = pipeline?.state?.value.let {
            it == RecordingPipeline.State.RECORDING || it == RecordingPipeline.State.STREAMING
        }
        val ownHide = selfHideRequested
        selfHideRequested = false
        inputViewVisible = false
        keyboardVisible = false
        if (!finishingInput && recording && !ownHide) {
            scheduleKeepOpenRetries()
        } else {
            cancelKeepOpenAttempts()
        }
        if (finishingInput) {
            deliveryEditorEpoch = -1L
            deliveryFingerprint = null
            deliverySessionId = null
            recoveryTarget = null
            editorEpoch.onFinishInput()
        }
        healthMonitor?.boost(false)
        // The keyboard is going away: re-arm one-shot auto-start for next time.
        suppressAutoStartForPackage = null
        val p = pipeline
        val st = p?.state?.value
        if (p != null &&
            (st == RecordingPipeline.State.RECORDING ||
                st == RecordingPipeline.State.STREAMING ||
                st == RecordingPipeline.State.UPLOADING)
        ) {
            cancelGraceFinalize()
            val runnable = Runnable {
                finishFinalize = null
                val current = p.state.value
                if (current == RecordingPipeline.State.RECORDING ||
                    current == RecordingPipeline.State.STREAMING ||
                    current == RecordingPipeline.State.UPLOADING
                ) {
                    SrsApplication.instance.debugLog.log(
                        DebugLog.Tag.APP, "IME: grace finalize stop()", "state=$current"
                    )
                    stopRequested = true
                    p.stop()
                    setMicRecording(false)
                    statusText?.text = getString(R.string.ime_uploading)
                }
            }
            finishFinalize = runnable
            handler.postDelayed(runnable, GRACE_FINALIZE_MS)
        }
        // Stop health polling when the keyboard hides and nothing is being
        // captured/uploaded, unless retryable pending audio still needs the
        // monitor alive. A running finalize keeps it alive until IDLE/ERROR.
        if (st == null || st == RecordingPipeline.State.IDLE || st == RecordingPipeline.State.ERROR) {
            stopHealthIfNoPending()
        }
        super.onFinishInputView(finishingInput)
    }

    override fun onFinishInput() {
        cancelKeepOpenAttempts()
        editorEpoch.onFinishInput()
        deliveryEditorEpoch = -1L
        deliveryFingerprint = null
        deliverySessionId = null
        recoveryTarget = null
        super.onFinishInput()
    }

    private fun cancelGraceFinalize() {
        finishFinalize?.let { handler.removeCallbacks(it) }
        finishFinalize = null
    }

    /**
     * Re-show the keyboard while a keyboard dictation is capturing: up to three
     * attempts at ~120 ms, ~370 ms and ~620 ms after an unexpected hide. Any
     * return to the IME (onStartInputView), input finish, destroy or pipeline
     * settle bumps the epoch and cancels the remaining attempts.
     */
    private fun scheduleKeepOpenRetries() {
        val now = SystemClock.uptimeMillis()
        if (lastKeepOpenAtMs != 0L && now - lastKeepOpenAtMs < KEEP_OPEN_MIN_INTERVAL_MS) {
            return
        }
        keepOpenEpoch++
        keepOpenAttempts = 0
        keepOpenHandler.removeCallbacksAndMessages(null)
        val epoch = keepOpenEpoch
        val attempt = object : Runnable {
            override fun run() {
                if (epoch != keepOpenEpoch) return
                // Service/window is gone: stop retrying.
                if (runCatching { window }.getOrNull() == null) return
                // Capture already settled or stopping (state collector / stop
                // request raced the hide): never re-open for a dead session.
                val current = pipeline?.state?.value
                val capturing = current == RecordingPipeline.State.RECORDING ||
                    current == RecordingPipeline.State.STREAMING
                if (!capturing || stopRequested) {
                    cancelKeepOpenAttempts()
                    return
                }
                if (currentInputStarted && currentInputConnection != null && !inputViewVisible) {
                    lastKeepOpenAtMs = SystemClock.uptimeMillis()
                    runCatching { requestShowSelf(0) }
                }
                keepOpenAttempts++
                if (keepOpenAttempts < KEEP_OPEN_MAX_ATTEMPTS) {
                    keepOpenHandler.postDelayed(this, KEEP_OPEN_RETRY_MS)
                }
            }
        }
        keepOpenHandler.postDelayed(attempt, KEEP_OPEN_FIRST_DELAY_MS)
    }

    /** Cancel pending keep-open retries; safe from any thread. */
    private fun cancelKeepOpenAttempts() {
        if (Looper.myLooper() != Looper.getMainLooper()) {
            keepOpenHandler.post { cancelKeepOpenAttempts() }
            return
        }
        keepOpenEpoch++
        keepOpenAttempts = 0
        keepOpenHandler.removeCallbacksAndMessages(null)
    }

    /**
     * Stop a live keyboard capture on behalf of the floating mic bubble.
     * Deliberately keeps deliverySessionId/editor epoch so the final
     * transcript is still typed into the current editor.
     */
    private fun stopDictationExternal(): Boolean {
        val p = pipeline ?: return false
        val st = p.state.value
        if (st != RecordingPipeline.State.RECORDING && st != RecordingPipeline.State.STREAMING) {
            if (st == RecordingPipeline.State.IDLE || st == RecordingPipeline.State.ERROR) {
                DictationCoordinator.release(DictationCoordinator.Owner.IME)
            }
            return false
        }
        stopRequested = true
        cancelGraceFinalize()
        p.stop()
        cancelKeepOpenAttempts()
        setMicRecording(false)
        statusText?.text = getString(R.string.ime_uploading)
        return true
    }

    override fun onDestroy() {
        keyboardVisible = false
        // Cancel every pending gesture/switch callback before tearing down.
        cancelGraceFinalize()
        cancelKeepOpenAttempts()
        stopDurationTicker()
        handler.removeCallbacks(backspaceRepeat)
        handler.removeCallbacksAndMessages(null)
        pipeline?.shutdown()
        DictationCoordinator.release(DictationCoordinator.Owner.IME)
        if (instance === this) {
            instance = null
            alive = false
        }
        // The scope (and with it the state collector) is about to die; tear
        // the foreground anchor down explicitly so it can never outlive the
        // IME as an orphan notification.
        teardownRecordingAnchor()
        micPulse?.cancel()
        micPulse = null
        healthMonitor?.shutdown()
        healthMonitor = null
        scope.coroutineContext[Job]?.cancel()
        super.onDestroy()
    }

    companion object {
        /** Live IME instance, used by the floating mic bubble to stop a capture. */
        @Volatile private var instance: VoiceInputIMEService? = null
        /** True while any IME instance is created (background job yields to it). */
        @Volatile private var alive = false
        fun isAlive(): Boolean = alive

        /** Window in which a recovered keyboard dictation may still be inserted. */
        const val RECOVERY_INSERT_WINDOW_MS = 3 * 60 * 1000L

        /**
         * Stop a live keyboard dictation on behalf of the floating bubble.
         * Returns true when a recording was actually stopped; a stale claim is
         * released and reported as false so the bubble can claim the mic.
         */
        fun stopDictationFromBubble(): Boolean {
            val svc = instance ?: run {
                DictationCoordinator.release(DictationCoordinator.Owner.IME)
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

        /**
         * Whether the IME input view (the keyboard window) is currently
         * visible. Visible IME window makes the app while-in-use eligible for
         * starting a microphone FGS on Android 14+.
         */
        @Volatile private var keyboardVisible = false
        fun isKeyboardVisible(): Boolean = keyboardVisible

        /** Keep-open re-show attempt schedule and loop guard. */
        private const val KEEP_OPEN_FIRST_DELAY_MS = 120L
        private const val KEEP_OPEN_RETRY_MS = 250L
        private const val KEEP_OPEN_MAX_ATTEMPTS = 3
        private const val KEEP_OPEN_MIN_INTERVAL_MS = 1500L

        /** Delay before verifying a switch actually happened. */
        const val SWITCH_VERIFY_DELAY_MS = 700L
        /** Switch escalation stages: which spelling was tried last. */
        private const val STAGE_SWITCH_INPUT = 0
        private const val STAGE_LEGACY = 1
        private const val STAGE_PREVIOUS = 2
        /** Grace period before finalizing a recording after the view hides. */
        const val GRACE_FINALIZE_MS = 1200L
        /** Backspace: pause before auto-repeat starts. */
        const val BACKSPACE_HOLD_DELAY_MS = 400L
        /** Backspace: auto-repeat interval. */
        const val BACKSPACE_REPEAT_MS = 70L
        /** Space drag: movement needed to distinguish a tap from a drag. */
        const val SPACE_DRAG_SLOP_DP = 16
        /** Space drag: horizontal movement per cursor step. */
        const val SPACE_CURSOR_STEP_DP = 24
        /** Keyboard height clamp (fraction of screen height). */
        const val MIN_HEIGHT_FRACTION = 0.15f
        const val MAX_HEIGHT_FRACTION = 0.55f
    }
}
