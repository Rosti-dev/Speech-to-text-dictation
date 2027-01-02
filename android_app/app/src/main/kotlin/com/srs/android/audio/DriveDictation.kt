package com.srs.android.audio

import android.Manifest
import android.content.pm.PackageManager
import android.os.Handler
import android.os.Looper
import androidx.core.content.ContextCompat
import com.srs.android.R
import com.srs.android.SrsApplication
import com.srs.android.data.DebugLog
import java.util.concurrent.atomic.AtomicBoolean
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Hands-free "drive dictation" driven by the Android Auto media surface
 * ([com.srs.android.media.VoxNoteMediaService]) or a media-button play/pause
 * once VoxNote's media session is active.
 *
 * Selecting "Dictate to Notes" starts a Notes-targeted recording; selecting it
 * again (or pause/stop) ends it and uploads; the transcript is saved to Notes
 * through [SrsApplication.persistJobTranscript]. While the host is unreachable
 * the normal pending queue keeps the job and retries it in the background, so
 * a dead spot never loses the note. Drive dictation never types into a field.
 *
 * Android 14+: a microphone foreground service cannot start while the app is
 * in the background. Since Android Auto is in front while driving, drive
 * dictation needs an existing while-in-use eligibility: the VoxNote floating
 * microphone bubble enabled (visible overlay) or VoxNote open on the phone.
 * Without it the car shows [R.string.drive_title_open_app] and nothing is
 * recorded (no silent, unanchored capture).
 */
object DriveDictation {
    enum class State { IDLE, RECORDING, UPLOADING }

    data class Status(
        val state: State = State.IDLE,
        val titleRes: Int? = null,
        val titleArg: String? = null,
    )

    private val main = Handler(Looper.getMainLooper())
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val ioScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val busy = AtomicBoolean(false)

    @Volatile private var pipeline: RecordingPipeline? = null
    private var eventsStarted = false
    @Volatile private var sessionId: String? = null
    @Volatile private var driveActive = false

    @Volatile private var status = Status()
    @Volatile private var listener: ((Status) -> Unit)? = null

    /** Media service registers here to mirror [Status] into the car UI. */
    fun setListener(l: ((Status) -> Unit)?) {
        listener = l
        if (l != null) main.post { l(status) }
    }

    fun status(): Status = status

    private fun post(s: Status) {
        status = s
        main.post { listener?.invoke(s) }
    }

    /** Android Auto playable item selected: start when idle, stop when recording. */
    fun onPlayToggle(app: SrsApplication) {
        if (busy.get()) return
        when (status.state) {
            State.IDLE -> requestStart(app)
            State.RECORDING -> stop(app)
            State.UPLOADING -> Unit
        }
    }

    /** MediaSession play (transport button): start only, never toggles off. */
    fun onPlay(app: SrsApplication) {
        if (busy.get()) return
        if (status.state == State.IDLE) requestStart(app)
    }

    fun onStopRequest(app: SrsApplication) {
        if (status.state == State.RECORDING) stop(app)
    }

    /** The media browser service is going away; never leave a capture running. */
    fun onCarSurfaceDestroyed(app: SrsApplication) {
        if (status.state == State.RECORDING) stop(app)
    }

    private fun requestStart(app: SrsApplication) {
        if (!busy.compareAndSet(false, true)) return
        ioScope.launch {
            try {
                startBlocking(app)
            } catch (e: Exception) {
                app.debugLog.logError("drive dictation start failed", e)
                driveActive = false
                RecordingService.stop(app, RecordingService.CALLER_DRIVE)
                post(Status(State.IDLE, R.string.drive_title_failed, e.message?.take(60) ?: "error"))
            } finally {
                busy.set(false)
            }
        }
    }

    private suspend fun startBlocking(app: SrsApplication) {
        // Cold process: wait briefly for DataStore before pairing/target checks.
        withTimeoutOrNull(2_000L) { app.settings.host.first { it.isNotBlank() } }
        if (!app.settings.isPairedNow()) {
            post(Status(State.IDLE, R.string.drive_title_unpaired))
            return
        }
        if (ContextCompat.checkSelfPermission(app, Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            post(Status(State.IDLE, R.string.ime_mic_permission_needed))
            return
        }
        if (app.recorder.isActive() || app.recorder.isPaused() ||
            app.meeting.isActive || app.callRecorder.isCallActive()
        ) {
            post(Status(State.IDLE, R.string.drive_title_busy))
            return
        }
        val p = ensurePipeline(app)
        if (p.state.value != RecordingPipeline.State.IDLE &&
            p.state.value != RecordingPipeline.State.ERROR
        ) {
            post(Status(State.IDLE, R.string.drive_title_busy))
            return
        }
        // Microphone foreground anchor. Android 14+ refuses a while-in-use FGS
        // start from the background, and an unanchored background capture
        // would be silenced (empty transcript). Refuse loudly instead.
        val eligible = RecordingService.canStartMicForegroundNow()
        val anchored = eligible &&
            RecordingService.start(
                app,
                RecordingService.CALLER_DRIVE,
                app.getString(R.string.drive_title_recording),
                app.getString(R.string.drive_item_dictate),
            )
        app.debugLog.log(
            DebugLog.Tag.RECORDER,
            "drive dictation start request",
            "eligible=$eligible anchored=$anchored paired=${app.settings.isPairedNow()}",
        )
        if (!anchored) {
            post(Status(State.IDLE, R.string.drive_title_open_app))
            return
        }
        driveActive = true
        p.start(RecordingPipeline.Mode.BATCH)
        sessionId = p.sessionId
        if (p.state.value == RecordingPipeline.State.RECORDING) {
            post(Status(State.RECORDING, R.string.drive_title_recording))
        }
    }

    private fun stop(app: SrsApplication) {
        val p = pipeline ?: return
        if (p.state.value == RecordingPipeline.State.RECORDING ||
            p.state.value == RecordingPipeline.State.STREAMING
        ) {
            post(Status(State.UPLOADING, R.string.drive_title_uploading))
            // Stop only: the upload continues under the same foreground anchor.
            p.stop()
        }
    }

    private fun ensurePipeline(app: SrsApplication): RecordingPipeline {
        pipeline?.let { return it }
        synchronized(this) {
            pipeline?.let { return it }
            val p = RecordingPipeline(
                recorder = app.recorder,
                chunker = AudioChunker(app.chunkDir),
                api = app.api,
                token = { app.settings.loadToken() },
                language = { app.settings.language.value },
                pendingStore = app.pending,
                jobTarget = { app.settings.jobTarget().copy(destination = "notes") },
                hostOutputAllowed = { false },
                // Try immediately; an unreachable host parks the job and the
                // pending queue retries it later instead of losing the note.
                hostReady = { true },
                previewAllowed = { false },
                debugLog = app.debugLog,
                recoverPending = false,
                mediaFocus = app.mediaFocus,
                persistTranscript = { job, text -> app.persistJobTranscript(job, text) },
            )
            pipeline = p
            if (!eventsStarted) {
                eventsStarted = true
                scope.launch {
                    p.events.collect { ev -> handleEvent(app, ev) }
                }
            }
        }
        return pipeline!!
    }

    private fun handleEvent(app: SrsApplication, ev: RecordingPipeline.Event) {
        if (!driveActive) return
        when (ev) {
            is RecordingPipeline.Event.Transcribed -> {
                if (ev.sessionId != sessionId) return
                finish(app, Status(State.IDLE, R.string.drive_title_saved, ev.text.take(60)), "saved")
            }
            is RecordingPipeline.Event.NoSpeech -> {
                if (ev.sessionId != sessionId) return
                finish(app, Status(State.IDLE, R.string.drive_title_nospeech), "nospeech")
            }
            is RecordingPipeline.Event.Parked -> {
                // finalize emits Error then Parked for the same session; the
                // Error branch already ended the session (Pending title).
                if (ev.sessionId == sessionId && !ev.retryable) {
                    finish(app, Status(State.IDLE, R.string.drive_title_failed, "not retryable"), "parked")
                }
            }
            is RecordingPipeline.Event.Error -> {
                if (ev.sessionId != null && sessionId != null && ev.sessionId != sessionId) return
                val msg = ev.message
                val next = when {
                    msg.contains("Another recording is already active", ignoreCase = true) ->
                        Status(State.IDLE, R.string.drive_title_busy)
                    msg.contains("update is being installed", ignoreCase = true) ->
                        Status(State.IDLE, R.string.drive_title_failed, msg.take(60))
                    // Everything else (host unreachable, retained audio, another
                    // job processing) is parked by the pipeline for retry.
                    else -> Status(State.IDLE, R.string.drive_title_pending)
                }
                finish(app, next, "error")
            }
            else -> Unit
        }
    }

    private fun finish(app: SrsApplication, s: Status, reason: String) {
        if (!driveActive) return
        // Only end the drive session for its own events.
        driveActive = false
        sessionId = null
        RecordingService.stop(app, RecordingService.CALLER_DRIVE)
        app.debugLog.log(DebugLog.Tag.APP, "drive dictation finished", "reason=$reason")
        post(s)
    }
}
