package com.srs.android.audio

import android.os.Handler
import android.os.Looper
import com.srs.android.R
import com.srs.android.SrsApplication
import com.srs.android.data.DebugLog
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch

/**
 * Hands-free "drive dictation" driven by the Android Auto media surface
 * ([com.srs.android.media.VoxNoteMediaService]) or any media-button play/pause
 * once VoxNote's media session is active.
 *
 * One play toggles a Notes-targeted recording: play starts capture, the next
 * play (or pause/stop) ends it and uploads; the transcript is saved to Notes
 * through [SrsApplication.persistJobTranscript]. While the host is unreachable
 * the normal pending queue keeps the job and retries it in the background, so
 * a dead spot never loses the note. Drive dictation never types into a field;
 * it is purely "record, transcribe, save as a note".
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
    private var pipeline: RecordingPipeline? = null
    private var eventsStarted = false
    private var sessionId: String? = null
    private var driveActive = false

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

    /** Android Auto playable item selected (or the session's play button). */
    @Synchronized
    fun onPlayToggle(app: SrsApplication) {
        when (status.state) {
            State.IDLE -> start(app)
            State.RECORDING -> stop(app)
            State.UPLOADING -> Unit
        }
    }

    @Synchronized
    fun onStopRequest(app: SrsApplication) {
        if (status.state == State.RECORDING) stop(app)
    }

    private fun ensurePipeline(app: SrsApplication): RecordingPipeline {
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
            // Always try: an unreachable host parks the job and the pending
            // queue retries it later instead of losing the note.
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
                p.events.collect { ev ->
                    if (!driveActive) return@collect
                    when (ev) {
                        is RecordingPipeline.Event.Transcribed -> {
                            if (ev.sessionId != sessionId) return@collect
                            finish(app, Status(State.IDLE, R.string.drive_title_saved, ev.text.take(60)), "saved")
                        }
                        is RecordingPipeline.Event.NoSpeech -> {
                            if (ev.sessionId != sessionId) return@collect
                            finish(app, Status(State.IDLE, R.string.drive_title_nospeech), "nospeech")
                        }
                        is RecordingPipeline.Event.Error -> {
                            if (ev.sessionId != null && sessionId != null && ev.sessionId != sessionId) {
                                return@collect
                            }
                            val msg = ev.message
                            val parked = msg.contains("Saved for retry", ignoreCase = true) ||
                                msg.contains("Audio retained", ignoreCase = true) ||
                                msg.contains("another audio job", ignoreCase = true)
                            finish(
                                app,
                                if (parked) Status(State.IDLE, R.string.drive_title_pending)
                                else Status(State.IDLE, R.string.drive_title_failed, msg.take(60)),
                                if (parked) "parked" else "error",
                            )
                        }
                        else -> Unit
                    }
                }
            }
        }
        return p
    }

    private fun start(app: SrsApplication) {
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
        driveActive = true
        // Microphone foreground anchor. On Android 14+ a background start may
        // be refused; RecordingService catches that, the pipeline then fails
        // to capture and its Error event surfaces "Dictation failed".
        val anchored = RecordingService.start(
            app,
            RecordingService.CALLER_DRIVE,
            app.getString(R.string.drive_title_recording),
            app.getString(R.string.drive_item_dictate),
        )
        app.debugLog.log(DebugLog.Tag.RECORDER, "drive dictation start", "anchored=$anchored")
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
            p.stop()
        }
    }

    private fun finish(app: SrsApplication, s: Status, reason: String) {
        if (!driveActive) return
        driveActive = false
        sessionId = null
        RecordingService.stop(app, RecordingService.CALLER_DRIVE)
        app.debugLog.log(DebugLog.Tag.APP, "drive dictation finished", "reason=$reason")
        post(s)
    }
}
