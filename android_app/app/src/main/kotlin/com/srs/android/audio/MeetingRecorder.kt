package com.srs.android.audio

import com.srs.android.data.AudioJob
import com.srs.android.data.DebugLog
import com.srs.android.data.JobTarget
import com.srs.android.data.PendingStore
import com.srs.android.data.SrsApi
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import java.util.concurrent.atomic.AtomicInteger

/**
 * Long-form meeting recorder (the "Plaud" mode of this app).
 *
 * Why it is NOT the normal [RecordingPipeline]: a meeting is minutes to hours
 * long and must survive the Activity being destroyed (screen off, app
 * rotated, the user switching away). The pipeline is scoped to a composition
 * and to one dictation. This recorder is scoped to the PROCESS and is owned by
 * the Application, so the capture continues while the UI is gone. The
 * foreground service (mic type) keeps the process alive in that case.
 *
 * Segments: a multi-hour file is a bad upload (host timeouts, one huge
 * request, nothing to show if it fails). The meeting is therefore cut into
 * segments (default 5 minutes). Every segment is a durable pending job with
 * its own request id and is uploaded independently with the long-timeout
 * client. A crash or a network failure loses at most one segment, and the
 * parts that already made it to the host stay usable.
 *
 * The recording is never blocked by the host being offline: segments are
 * parked in [PendingStore] and the normal retry machinery sends them later.
 */
class MeetingRecorder(
    private val recorder: AudioRecorder,
    private val pendingStore: PendingStore,
    private val api: SrsApi,
    private val token: () -> String,
    private val jobTarget: () -> JobTarget,
    /**
     * Whether PC output is allowed right now (fail closed). Host-destination
     * segments are never uploaded while this returns false.
     */
    private val hostOutputAllowed: () -> Boolean = { false },
    private val hostReady: () -> Boolean = { true },
    private val persistTranscript: suspend (AudioJob, String) -> Unit,
    private val debugLog: DebugLog? = null,
    private val segmentMillis: () -> Long = { DEFAULT_SEGMENT_MILLIS },
    /**
     * Called when the capture starts (true) and ends (false). The Application
     * uses it to claim and release the foreground-service anchor, which is
     * what keeps the capture alive with the screen off.
     */
    private val onRecordingChanged: (Boolean) -> Unit = {},
    /** Session-level pause-media focus (skipped automatically in call mode). */
    private val mediaFocus: MediaFocusController? = null,
    /**
     * Called when a recording is thrown away (user discard/abort, including
     * Finishing). For calls the Application uses this to tombstone the call,
     * delete retained audio/meta and remove its call note.
     */
    private val onRecordingDiscarded: (meetingId: String, wasCall: Boolean) -> Unit = { _, _ -> },
    /** Called when the ticker could not open the next segment. */
    private val onRecordingFailed: (meetingId: String, wasCall: Boolean) -> Unit = { _, _ -> },
) {
    companion object {
        /** Default segment length: long enough for context, short enough to retry. */
        const val DEFAULT_SEGMENT_MILLIS = 5 * 60 * 1000L

        /** How often the level meter and the elapsed timer refresh. */
        private const val TICK_MILLIS = 250L
    }

    sealed interface Status {
        data object Idle : Status
        data object Recording : Status
        data object Paused : Status
        data object Finishing : Status
        data class Failed(val message: String) : Status
    }

    sealed interface Event {
        /** A segment was captured and uploaded. [text] may be empty. */
        data class SegmentDone(val index: Int, val text: String) : Event
        data class Error(val message: String) : Event
        /** The meeting ended; the transcript is final. */
        data object Finished : Event
    }

    private val scope = CoroutineScope(Dispatchers.IO + SupervisorJob())
    private val generation = AtomicInteger()

    private val _status = MutableStateFlow<Status>(Status.Idle)
    val status = _status.asStateFlow()
    private val _elapsedMs = MutableStateFlow(0L)
    val elapsedMs = _elapsedMs.asStateFlow()
    /** Microphone level for the meter, 0..100. */
    private val _level = MutableStateFlow(0)
    val level = _level.asStateFlow()
    private val _segmentCount = MutableStateFlow(0)
    val segmentCount = _segmentCount.asStateFlow()
    /** Transcript of the segments that were already transcribed. */
    private val _transcript = MutableStateFlow("")
    val transcript = _transcript.asStateFlow()
    private val _events = MutableSharedFlow<Event>(extraBufferCapacity = 32)
    val events = _events.asSharedFlow()

    /** Stable id shared by all segments of one meeting. */
    @Volatile var meetingId: String? = null
        private set

    private var current: PendingStore.PendingItem? = null
    private var segmentIndex = 0
    private var segmentStartedAtMs = 0L
    private var ticker: Job? = null
    private var uploads = mutableListOf<Job>()

    val isActive: Boolean get() = _status.value is Status.Recording || _status.value is Status.Paused

    // --- control -----------------------------------------------------------

    /**
     * Start a meeting. Returns false when another recording already owns the
     * microphone (the keyboard or a dictation in the app).
     */
    @Synchronized
    fun start(asCall: Boolean = false, callId: String? = null): Boolean {
        if (isActive) return false
        if (recorder.isActive()) {
            _events.tryEmit(Event.Error("Another recording is already active"))
            _status.value = Status.Failed("Another recording is already active")
            return false
        }
        callRecording = asCall
        val gen = generation.incrementAndGet()
        // A previous meeting left this true; without the reset the new
        // ticker would exit on its first iteration.
        stopping = false
        meetingId = callId?.trim()?.takeIf { it.isNotEmpty() } ?: java.util.UUID.randomUUID().toString()
        segmentIndex = 0
        startedAtMs = System.currentTimeMillis()
        _segmentCount.value = 0
        _elapsedMs.value = 0L
        _transcript.value = ""
        uploads = mutableListOf()
        if (!openSegment(gen)) {
            _status.value = Status.Failed("Could not start the recording")
            return false
        }
        mediaFocus?.acquire(focusOwner())
        _status.value = Status.Recording
        startTicker(gen)
        onRecordingChanged(true)
        debugLog?.log(
            DebugLog.Tag.RECORDER,
            if (asCall) "call recording started" else "meeting started",
            "meeting=${meetingId} call=$asCall",
        )
        return true
    }

    /** Pause the capture. The current segment is sealed and uploaded as it is. */
    @Synchronized
    fun pause() {
        if (_status.value !is Status.Recording) return
        recorder.pause()
        _status.value = Status.Paused
        debugLog?.log(DebugLog.Tag.RECORDER, "meeting paused", "meeting=${meetingId}")
    }

    /** Resume after [pause]. The same segment continues: the paused stretch
     *  is simply not part of the useful audio, and stopping a paused
     *  MediaRecorder is unreliable on some devices. */
    @Synchronized
    fun resume() {
        if (_status.value !is Status.Paused) return
        recorder.resume()
        _status.value = Status.Recording
        debugLog?.log(DebugLog.Tag.RECORDER, "meeting resumed", "meeting=${meetingId}")
    }

    /**
     * Stop the meeting. The last segment is sealed and uploaded; already
     * uploaded segments stay in History.
     */
    @Synchronized
    fun stop() {
        if (!isActive) return
        val gen = generation.get()
        val wasCall = callRecording
        stopping = true
        ticker?.cancel()
        ticker = null
        closeSegment(gen, upload = true)
        _status.value = Status.Finishing
        mediaFocus?.release(focusOwner())
        val pending = uploads.toList()
        // Meetings release the foreground anchor right away as before. Calls
        // keep it until uploads finish so the notification's Abort action stays
        // available while the last segment is uploading.
        if (!wasCall) onRecordingChanged(false)
        scope.launch {
            var emitFinished = false
            try {
                pending.forEach { runCatching { it.join() } }
                synchronized(this@MeetingRecorder) {
                    // Compare-and-transition under the recorder lock: a newer
                    // recording generation may already have started while the
                    // old uploads were draining.
                    if (gen == generation.get() && _status.value is Status.Finishing) {
                        _status.value = Status.Idle
                        _level.value = 0
                        if (wasCall) onRecordingChanged(false)
                        emitFinished = true
                    }
                }
            } catch (e: CancellationException) {
                throw e
            } finally {
                // No state/anchor writes outside the guarded block above.
            }
            if (emitFinished) _events.tryEmit(Event.Finished)
        }
        debugLog?.log(
            DebugLog.Tag.RECORDER,
            if (wasCall) "call recording stopped" else "meeting stopped",
            "meeting=${meetingId} segments=$segmentIndex",
        )
    }

    /** Throw the whole meeting/call away while recording, paused or finishing. */
    @Synchronized
    fun discard(): Boolean = abortInternal("discarded")

    /** Explicit call abort (notification/delete). Same cleanup as discard. */
    @Synchronized
    fun abort(): Boolean = abortInternal("aborted")

    private fun abortInternal(reason: String): Boolean {
        val status = _status.value
        if (!isActive && status !is Status.Finishing) return false
        generation.incrementAndGet()
        stopping = true
        ticker?.cancel()
        ticker = null
        val item = current
        current = null
        if (item != null) {
            runCatching { pendingStore.discardRecording(item.requestId) }
            runCatching { pendingStore.cleanDiscardedAudio(item.requestId) }
        }
        val id = meetingId
        val wasCall = callRecording
        // Also drop every queued/in-flight segment of this recording.
        id?.let { runCatching { pendingStore.discardMeeting(it) } }
        mediaFocus?.release(focusOwner())
        runCatching { recorder.stopQuiet() }
        uploads.forEach { it.cancel() }
        uploads.clear()
        onRecordingChanged(false)
        _status.value = Status.Idle
        _level.value = 0
        _elapsedMs.value = 0L
        _transcript.value = ""
        _segmentCount.value = 0
        debugLog?.log(DebugLog.Tag.RECORDER, "meeting $reason", "meeting=$id call=$wasCall")
        if (id != null) runCatching { onRecordingDiscarded(id, wasCall) }
        return true
    }

    /** Lifecycle cancellation keeps the audio: segments stay durable. */
    @Synchronized
    fun cancel() {
        if (!isActive) return
        stopping = true
        ticker?.cancel()
        ticker = null
        closeSegment(generation.get(), upload = true)
        mediaFocus?.release(focusOwner())
        onRecordingChanged(false)
        _status.value = Status.Idle
    }

    @Volatile private var stopping = false

    /** True while the current recording belongs to a phone / VoIP call. */
    @Volatile private var callRecording = false

    /** True when the active recording (or the last one) is a call. */
    val isCallRecording: Boolean get() = callRecording

    // --- internals ---------------------------------------------------------

    /**
     * Open the next segment: a fresh durable pending job plus a recorder
     * start. Returns false when the microphone could not be opened.
     */
    private fun openSegment(gen: Int): Boolean {
        // Never open a new segment for a generation that was stopped/aborted
        // while the ticker was rotating.
        if (stopping || gen != generation.get()) return false
        val id = meetingId ?: java.util.UUID.randomUUID().toString()
        meetingId = id
        // A call transcript must never be pasted on the PC: calls always use
        // phone output, whatever the dictation destination is set to.
        val baseTarget = jobTarget()
        val target = if (callRecording) baseTarget.copy(destination = "phone") else baseTarget
        val item = try {
            pendingStore.beginRecording(
                target,
                displayName = if (callRecording) "Call segment ${segmentIndex + 1}"
                else "Meeting segment ${segmentIndex + 1}",
                source = if (callRecording) PendingStore.SOURCE_CALL
                else PendingStore.SOURCE_MEETING,
                meetingId = id,
                segmentIndex = segmentIndex,
            )
        } catch (e: Exception) {
            _events.tryEmit(Event.Error(e.message ?: "Could not save recording metadata"))
            debugLog?.logError("Meeting segment metadata failed", e)
            return false
        }
        try {
            recorder.start(item.file)
        } catch (e: Exception) {
            runCatching { pendingStore.discardRecording(item.requestId) }
            runCatching { pendingStore.cleanDiscardedAudio(item.requestId) }
            _events.tryEmit(Event.Error(e.message ?: "Could not start the recording"))
            debugLog?.logError("Meeting segment start failed", e)
            return false
        }
        current = item
        segmentStartedAtMs = System.currentTimeMillis()
        segmentIndex++
        _segmentCount.value = segmentIndex
        return true
    }

    /**
     * Close the current segment: stop the recorder, seal the file, hand it to
     * the uploader. The capture is not blocked by the upload.
     */
    private fun closeSegment(gen: Int, upload: Boolean) {
        val item = current ?: return
        current = null
        // MediaRecorder.stop() is unreliable on a paused recorder on some
        // devices. A resume-then-stop finalises the container cleanly.
        if (recorder.isPaused()) runCatching { recorder.resume() }
        runCatching { recorder.stop() }
        runCatching { pendingStore.sealRecording(item.requestId) }
        if (!upload) return
        val job = scope.launch { uploadSegment(item, gen) }
        uploads.add(job)
    }

    private suspend fun uploadSegment(item: PendingStore.PendingItem, gen: Int) {
        try {
            if (!item.file.exists() || item.file.length() == 0L) {
                pendingStore.park(item.requestId, "No audio captured in this segment - retained for review")
                return
            }
            if (!hostReady()) {
                pendingStore.park(item.requestId)
                _events.tryEmit(Event.Error("Segment saved - the host is not ready yet"))
                return
            }
            val outcome = pendingStore.process(
                item, api, token(), jobTarget(),
                allowHostOutput = hostOutputAllowed(),
                persist = persistTranscript,
                onRetry = { attempt, message ->
                    _events.tryEmit(Event.Error("Segment retry ${attempt}: $message"))
                },
            )
            when (outcome) {
                is PendingStore.Outcome.Completed -> {
                    val text = outcome.response.text
                    // A discarded meeting must not repopulate the transcript
                    // with a segment that was already in flight.
                    if (gen == generation.get() && text.isNotBlank()) {
                        _transcript.value = listOf(_transcript.value, text)
                            .filter { it.isNotBlank() }
                            .joinToString("\n")
                    }
                    _events.tryEmit(
                        Event.SegmentDone(item.job.segmentIndex?.plus(1) ?: segmentIndex, text)
                    )
                }
                is PendingStore.Outcome.Retained -> {
                    pendingStore.park(item.requestId, outcome.message)
                    _events.tryEmit(Event.Error(outcome.message))
                }
                PendingStore.Outcome.HostNotAllowed -> {
                    val message = PendingStore.Outcome.HostNotAllowed.message
                    pendingStore.park(item.requestId, message)
                    _events.tryEmit(Event.Error(message))
                }
                PendingStore.Outcome.Busy -> pendingStore.park(item.requestId)
                PendingStore.Outcome.AlreadyCompleted -> Unit
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            runCatching { pendingStore.park(item.requestId, e.message) }
            _events.tryEmit(Event.Error("Segment saved - ${e.message}"))
            debugLog?.logError("Meeting segment upload failed", e)
        }
    }

    /** Timer, level meter and segment rotation. */
    private fun startTicker(gen: Int) {
        ticker?.cancel()
        ticker = scope.launch {
            var sinceSegment = 0L
            while (!stopping && gen == generation.get()) {
                delay(TICK_MILLIS)
                val amp = recorder.maxAmplitude()
                _level.value = ((amp / 32767f) * 100f).toInt().coerceIn(0, 100)
                _elapsedMs.value = System.currentTimeMillis() - startedAtMs
                sinceSegment += TICK_MILLIS
                val limit = segmentMillis().coerceAtLeast(30_000L)
                if (sinceSegment >= limit) {
                    // Rotation, stop, abort and discard all take the recorder
                    // lock, so a rotation can never reopen the mic after stop.
                    if (!rotateSegment(gen)) break
                    sinceSegment = 0
                }
            }
        }
    }

    /**
     * Close the current segment and open the next one atomically with respect
     * to stop()/abort()/discard()/cancel(). Returns false if the generation is
     * no longer current or the next segment could not be opened.
     */
    @Synchronized
    private fun rotateSegment(gen: Int): Boolean {
        if (stopping || gen != generation.get()) return false
        if (_status.value !is Status.Recording) return false
        if (current == null) return false
        closeSegment(gen, upload = true)
        if (!openSegment(gen)) {
            if (stopping || gen != generation.get()) return false
            _status.value = Status.Failed("The recording stopped unexpectedly")
            mediaFocus?.release(focusOwner())
            onRecordingChanged(false)
            val id = meetingId
            val wasCall = callRecording
            if (id != null) runCatching { onRecordingFailed(id, wasCall) }
            return false
        }
        return true
    }

    /** Start of the meeting, used for the elapsed timer. */
    @Volatile private var startedAtMs = 0L

    private fun focusOwner(): String = "meeting:${meetingId ?: "none"}"
}
