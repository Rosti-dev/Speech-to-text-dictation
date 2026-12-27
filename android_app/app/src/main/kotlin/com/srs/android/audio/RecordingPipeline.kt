package com.srs.android.audio

import com.srs.android.data.AsrResponse
import com.srs.android.data.AsrRetryPolicy
import com.srs.android.data.AudioJob
import com.srs.android.data.DebugLog
import com.srs.android.data.DestinationGate
import com.srs.android.data.JobTarget
import com.srs.android.data.PendingStore
import com.srs.android.data.SrsApi
import com.srs.android.data.TranscriptText
import java.util.UUID
import java.io.File
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

/** Continuous recording with disposable previews and one durable final job. */
class RecordingPipeline(
    private val recorder: RecordingSource,
    private val chunker: AudioChunker,
    private val api: SrsApi,
    private val token: () -> String,
    private val language: () -> String,
    private val pendingStore: PendingStore,
    private val jobTarget: () -> JobTarget,
    /**
     * Whether PC output is allowed right now (fail closed). Host-destination
     * jobs are never uploaded while this returns false.
     */
    private val hostOutputAllowed: () -> Boolean = { false },
    private val hostReady: () -> Boolean = { true },
    private val previewAllowed: () -> Boolean = hostReady,
    private val debugLog: DebugLog? = null,
    private val chunkSecondsMillis: Long = DEFAULT_CHUNK_MILLIS,
    /**
     * Periodic parked-job recovery while this pipeline is alive. The keyboard
     * and app pipelines keep it on; the floating bubble turns it off so an
     * enabled bubble does no wakeups while idle.
     */
    private val recoverPending: Boolean = true,
    /** Session-level "pause media while recording" focus, optional for tests. */
    private val mediaFocus: MediaFocusController? = null,
    private val persistTranscript: suspend (AudioJob, String) -> Unit,
) {
    companion object {
        const val DEFAULT_CHUNK_MILLIS = 4_000L
        const val AUDIO_BITRATE_BPS = 32_000L
    }

    enum class Mode { BATCH, PREVIEW, STREAM }
    enum class State { IDLE, RECORDING, UPLOADING, STREAMING, ERROR }

    sealed interface Event {
        data class Preview(val text: String, val sessionId: String) : Event
        data class Transcribed(val text: String, val partial: Boolean, val sessionId: String, val destination: String) : Event
        /** Recovery is History-only: never paste into an unrelated current field. */
        data class Recovered(val text: String, val destination: String, val sessionId: String? = null) : Event
        data class Retrying(val attempt: Int, val maxAttempts: Int, val message: String, val sessionId: String? = null) : Event
        data class Error(val message: String, val sessionId: String? = null) : Event
        data class Uploaded(val response: AsrResponse, val latencyMs: Long, val chunkIndex: Int) : Event
        data class QualityReport(val audioDurationMs: Long, val transcribeMs: Long, val chunkIndex: Int,
            val language: String, val model: String, val textLength: Int, val textPreview: String) : Event
        /**
         * A final upload succeeded (HTTP 200) but the host returned no words.
         * [silent] is true when the recorder never saw any microphone level,
         * i.e. the capture itself was silent (muted/blocked mic, privacy
         * switch) rather than the model rejecting real speech.
         */
        data class NoSpeech(val silent: Boolean, val peakAmplitude: Int, val sessionId: String) : Event
    }

    private val scope = CoroutineScope(Dispatchers.IO + SupervisorJob())
    private val focusOwner = "pipeline:${UUID.randomUUID()}"
    private val _state = MutableStateFlow(State.IDLE)
    val state = _state.asStateFlow()
    private val _liveText = MutableStateFlow("")
    val liveText = _liveText.asStateFlow()
    private val _events = MutableSharedFlow<Event>(extraBufferCapacity = 32)
    val events = _events.asSharedFlow()
    private val generation = AtomicInteger()
    private var loop: Job? = null
    private var finalizeJob: Job? = null
    @Volatile private var stopping = false
    @Volatile private var current: PendingStore.PendingItem? = null
    private var mode = Mode.BATCH
    private var emitted = ""
    private var lastPreview = ""
    private var previewBlocked = false
    @Volatile private var ownsRecorder = false
    @Volatile private var peakAmplitude = 0
    private var amplitudeJob: Job? = null
    @Volatile var startedAtMillis: Long = 0
        private set
    val sessionId: String? get() = current?.requestId

    init {
        // Also recover while only the keyboard is alive. The dispatcher guard,
        // not this timer, owns each POST/history completion sequence.
        if (recoverPending) {
            scope.launch {
                while (true) {
                    delay(60_000L)
                    flushPending()
                }
            }
        }
    }

    @Synchronized
    fun start(mode: Mode) {
        if (_state.value != State.IDLE && _state.value != State.ERROR) return
        if (recorder.isActive()) {
            _events.tryEmit(Event.Error("Another recording is already active"))
            return
        }
        // Drop stale snapshots from an earlier crashed session. Only one
        // pipeline can own the recorder at a time, so this cannot delete a
        // live snapshot.
        chunker.clean()
        val item = try { pendingStore.beginRecording(jobTarget()) } catch (e: Exception) {
            _state.value = State.ERROR
            _events.tryEmit(Event.Error(e.message ?: "Could not save recording metadata"))
            return
        }
        current = item
        this.mode = mode
        stopping = false
        emitted = ""
        lastPreview = ""
        previewBlocked = false
        peakAmplitude = 0
        amplitudeJob?.cancel()
        amplitudeJob = null
        _liveText.value = ""
        startedAtMillis = item.createdAtMs
        val gen = generation.incrementAndGet()
        _state.value = if (mode == Mode.BATCH) State.RECORDING else State.STREAMING
        loop = scope.launch {
            try {
                synchronized(this@RecordingPipeline) {
                    if (stopping || gen != generation.get()) return@launch
                    recorder.start(item.file)
                    ownsRecorder = true
                    mediaFocus?.acquire(focusOwner)
                    startAmplitudeTracking(gen)
                }
                if (mode == Mode.BATCH) {
                    // No periodic work in batch mode: stop() cancels this
                    // coroutine. Do not wake the CPU every 100 ms.
                    awaitCancellation()
                } else {
                    while (!stopping && gen == generation.get()) {
                        delay(chunkSecondsMillis)
                        if (!stopping && gen == generation.get()) tickSnapshot(item, gen)
                    }
                }
            } catch (e: CancellationException) { throw e
            } catch (e: Exception) {
                mediaFocus?.release(focusOwner)
                val alreadyActive = e is IllegalStateException &&
                    e.message?.contains("already active", ignoreCase = true) == true
                if (alreadyActive) {
                    // Lost the start race against the other pipeline (IME vs
                    // app). Remove the empty job instead of parking it for
                    // endless retries.
                    runCatching { pendingStore.discardRecording(item.requestId) }
                    runCatching { pendingStore.cleanDiscardedAudio(item.requestId) }
                    if (gen == generation.get()) {
                        _events.tryEmit(Event.Error("Another recording is already active", item.requestId))
                        _state.value = State.ERROR
                    }
                    return@launch
                }
                val updateInstalling = e.message?.contains(
                    "update is being installed",
                    ignoreCase = true,
                ) == true
                if (updateInstalling) {
                    // InstallGate refused the capture because a self-update is
                    // committing: discard the empty job instead of parking it.
                    runCatching { pendingStore.discardRecording(item.requestId) }
                    runCatching { pendingStore.cleanDiscardedAudio(item.requestId) }
                    if (gen == generation.get()) {
                        _events.tryEmit(
                            Event.Error("A VoxNote update is being installed", item.requestId)
                        )
                        _state.value = State.ERROR
                    }
                    return@launch
                }
                runCatching { pendingStore.park(item.requestId, e.message) }
                if (gen != generation.get()) return@launch
                _events.tryEmit(Event.Error(e.message ?: "Recording failed; audio retained", item.requestId))
                _state.value = State.ERROR
            }
        }
    }

    fun start(streamingMode: Boolean) = start(if (streamingMode) Mode.STREAM else Mode.BATCH)

    /**
     * Poll the recorder's peak level while capturing. MediaRecorder resets
     * `maxAmplitude` on every read, so a 250 ms poll accumulates a true peak.
     * This is diagnostics only - it never gates or alters the recording.
     */
    private fun startAmplitudeTracking(gen: Int) {
        amplitudeJob?.cancel()
        amplitudeJob = scope.launch {
            while (!stopping && gen == generation.get()) {
                val amp = recorder.maxAmplitude()
                if (amp > peakAmplitude) peakAmplitude = amp
                delay(250L)
            }
        }
    }

    /**
     * User Cancel, distinct from lifecycle cancellation/recovery. Available only
     * before Stop starts the final upload; accepted host work cannot be canceled.
     * Already-committed STREAM text is not retracted.
     */
    @Synchronized
    fun discardCurrentRecording(): Boolean {
        if (_state.value != State.RECORDING && _state.value != State.STREAMING) return false
        val item = current ?: return false
        try {
            if (!pendingStore.discardRecording(item.requestId)) return false
        } catch (e: Exception) {
            _events.tryEmit(Event.Error("Could not cancel safely - recording kept; try again", item.requestId))
            debugLog?.logError("Could not persist recording discard", e)
            return false
        }
        stopping = true
        generation.incrementAndGet()
        loop?.cancel()
        amplitudeJob?.cancel()
        amplitudeJob = null
        mediaFocus?.release(focusOwner)
        if (ownsRecorder) {
            recorder.stopQuiet()
            ownsRecorder = false
        }
        current = null
        startedAtMillis = 0
        emitted = ""
        lastPreview = ""
        _liveText.value = ""
        _state.value = State.IDLE
        runCatching { pendingStore.cleanDiscardedAudio(item.requestId) }
            .onFailure { debugLog?.logError("Canceled recording cleanup deferred", it) }
        return true
    }

    @Synchronized
    fun stop() {
        if (stopping || current == null || _state.value == State.IDLE || _state.value == State.ERROR) return
        stopping = true
        // Capture is ending now; let paused media resume immediately rather
        // than waiting for the final upload to finish.
        mediaFocus?.release(focusOwner)
        val item = current ?: return
        val gen = generation.get()
        val recordingLoop = loop
        recordingLoop?.cancel() // Local preview cancellation does not cancel accepted host work.
        _state.value = State.UPLOADING
        finalizeJob = scope.launch {
            try {
                recordingLoop?.join()
                if (ownsRecorder) {
                    recorder.stop()
                    ownsRecorder = false
                }
                amplitudeJob?.cancel()
                amplitudeJob = null
                pendingStore.sealRecording(item.requestId)
                finalize(item, gen)
            } catch (e: CancellationException) { throw e
            } catch (e: Exception) {
                if (gen == generation.get()) {
                    runCatching { pendingStore.park(item.requestId, e.message) }
                    _events.tryEmit(Event.Error("Audio retained: ${e.message}", item.requestId))
                    _state.value = State.ERROR
                }
            } finally {
                if (gen == generation.get()) {
                    startedAtMillis = 0
                    if (_state.value != State.ERROR) _state.value = State.IDLE
                }
            }
        }
    }

    /**
     * Apply a destination change to the recording that is still being captured.
     *
     * The destination is frozen when capture stops, not when it starts: a
     * toggle before Stop changes where the final upload is delivered, while a
     * job that is already uploading or parked keeps the destination it had at
     * Stop so retries stay faithful. A toggle after Stop is a no-op (the
     * keyboard's chip can still be visible while the upload runs).
     */
    @Synchronized
    fun updateDestination(destination: String) {
        if (stopping) return
        if (_state.value != State.RECORDING && _state.value != State.STREAMING) return
        // Never retarget to the PC while the host has not allowed it.
        if (destination == "host" && !hostOutputAllowed()) return
        val item = current ?: return
        try {
            if (!pendingStore.setRecordingDestination(item.requestId, destination)) return
            current = pendingStore.get(item.requestId) ?: item
        } catch (e: Exception) {
            // A destination toggle must never take the keyboard down.
            debugLog?.logError("Could not update destination while recording", e)
            return
        }
        debugLog?.log(
            DebugLog.Tag.APP,
            "destination changed while recording",
            "id=${item.requestId} dest=$destination",
        )
    }

    /** Lifecycle cancellation retains audio; user Cancel uses [discardCurrentRecording]. */
    @Synchronized
    fun cancel() {
        stopping = true
        generation.incrementAndGet()
        loop?.cancel()
        finalizeJob?.cancel()
        amplitudeJob?.cancel()
        amplitudeJob = null
        mediaFocus?.release(focusOwner)
        if (ownsRecorder) {
            recorder.stopQuiet()
            ownsRecorder = false
        }
        current?.let { runCatching { pendingStore.park(it.requestId) } }
        current = null
        startedAtMillis = 0
        _liveText.value = ""
        _state.value = State.IDLE
    }

    private suspend fun tickSnapshot(item: PendingStore.PendingItem, gen: Int) {
        // Finals/parked work take priority. A pending preview is never replaced
        // by more growing snapshots during this recording generation.
        if (previewBlocked || !previewAllowed()) return
        if (pendingStore.list().any { it.job.response != null || (it.job.automaticRetry &&
                it.job.target.hostIdentity == item.job.target.hostIdentity &&
                it.job.nextAttemptAtMs <= System.currentTimeMillis() &&
                DestinationGate.hostUploadAllowed(it.job.target.destination, hostOutputAllowed())) }) return
        if (!PendingStore.sweepLock.compareAndSet(false, true)) return
        var snapshot: File? = null
        try {
            val snap = chunker.nextSnapshot().also { snapshot = it }
            if (!recorder.snapshotTo(snap)) return
            val requestId = UUID.randomUUID().toString() // Different range, different ID; never the final ID.
            var response: AsrResponse? = null
            for (attempt in 1..AsrRetryPolicy.MAX_ATTEMPTS) {
                try {
                    response = api.transcribe(token(), item.job.target.host, item.job.target.port, snap,
                        outputDestination = "phone", textFilters = item.job.target.textFilters, requestId = requestId)
                    break
                } catch (e: CancellationException) { throw e
                } catch (e: Exception) {
                    val wait = AsrRetryPolicy.delayMillis(e, attempt, System.currentTimeMillis())
                    if (!AsrRetryPolicy.retryable(e) || attempt == AsrRetryPolicy.MAX_ATTEMPTS || wait > AsrRetryPolicy.MAX_FOREGROUND_WAIT_MS) {
                        if (gen == generation.get()) previewBlocked = true
                        return
                    }
                    delay(wait)
                }
            }
            if (stopping || gen != generation.get()) return
            val text = TranscriptText.clean(response?.text ?: return, item.job.target.textFilters)
            onSnapshotText(text, item, gen)
        } catch (e: CancellationException) { throw e
        } catch (e: Exception) {
            if (gen == generation.get()) previewBlocked = true
            debugLog?.logError("Preview stopped; full recording retained", e)
            _events.tryEmit(Event.Error("Preview unavailable - full recording continues", item.requestId))
        } finally {
            runCatching { snapshot?.delete() } // Disposable preview only; full audio is already durable.
            PendingStore.sweepLock.set(false)
        }
    }

    @Synchronized
    private fun onSnapshotText(text: String, item: PendingStore.PendingItem, gen: Int) {
        if (stopping || gen != generation.get()) return
        if (text.isNotBlank()) _liveText.value = text
        if (text.isNotBlank() && text != lastPreview) {
            lastPreview = text
            _events.tryEmit(Event.Preview(text, item.requestId))
        }
        // Previews are display-only. The transcript that is inserted, or typed
        // on the PC, comes from the single final batch upload and never from
        // streamed deltas: the streaming option is gone for accuracy.
    }

    private suspend fun finalize(item: PendingStore.PendingItem, gen: Int) {
        if (gen != generation.get()) return
        if (!item.file.exists() || item.file.length() == 0L) {
            pendingStore.park(item.requestId, "No usable audio captured - retained for review")
            _events.tryEmit(Event.Error("No usable audio captured - recording retained for review", item.requestId))
            return
        }
        // Capture diagnostics belong to the audio, not to the upload: record
        // them even when the host is offline and the job is parked for retry.
        val peak = peakAmplitude
        val audioBytes = item.sizeBytes
        val captureMs = (System.currentTimeMillis() - startedAtMillis).coerceAtLeast(1L)
        val approxBps = audioBytes * 8_000L / captureMs
        debugLog?.log(
            DebugLog.Tag.RECORDER,
            "final audio captured",
            "peak_amplitude=$peak bytes=$audioBytes approx_bitrate=${approxBps}bps source=${recorder.captureSource()}",
        )
        runCatching { pendingStore.notePeakAmplitude(item.requestId, peak) }
        if (!hostReady()) {
            pendingStore.park(item.requestId)
            _events.tryEmit(Event.Error("Saved for retry - host is not ready", item.requestId))
            return
        }
        val started = System.currentTimeMillis()
        val outcome = process(item)
        if (gen != generation.get()) return
        when (outcome) {
            is PendingStore.Outcome.Completed -> {
                val text = outcome.response.text
                _liveText.value = text
                _events.tryEmit(Event.Uploaded(outcome.response, System.currentTimeMillis() - started, 1))
                if (text.isBlank()) {
                    // HTTP 200 with no words is a confirmed no-speech result,
                    // not a transport failure. The job layer has already
                    // completed and removed the audio, so it cannot be retried
                    // forever (the pre-rewrite app left such files stuck).
                    debugLog?.log(
                        DebugLog.Tag.ASR,
                        "no speech detected",
                        "silent=$peak<=0 peak_amplitude=$peak approx_bitrate=${approxBps}bps",
                    )
                    _events.tryEmit(
                        Event.NoSpeech(silent = peak <= 0, peakAmplitude = peak, sessionId = item.requestId)
                    )
                } else {
                    // The destination may have been toggled while recording,
                    // so use the value the upload actually used, not the
                    // snapshot taken at start.
                    val destination = outcome.job.target.destination
                    val remainder = if (mode == Mode.STREAM && destination != "host")
                        TranscriptText.remainder(text, outcome.job.emittedPrefix) else text
                    if (!remainder.isNullOrBlank())
                        _events.tryEmit(Event.Transcribed(remainder, false, item.requestId, destination))
                    _events.tryEmit(Event.Preview(text, item.requestId))
                }
                _events.tryEmit(Event.QualityReport((audioBytes * 8_000L) / AUDIO_BITRATE_BPS,
                    System.currentTimeMillis() - started, 1, language(), outcome.response.model ?: "unknown", text.length, text.take(80)))
            }
            is PendingStore.Outcome.Retained -> {
                pendingStore.park(item.requestId, outcome.message)
                _events.tryEmit(Event.Error(outcome.message, item.requestId))
            }
            PendingStore.Outcome.HostNotAllowed -> {
                val message = PendingStore.Outcome.HostNotAllowed.message
                pendingStore.park(item.requestId, message)
                _events.tryEmit(Event.Error(message, item.requestId))
            }
            PendingStore.Outcome.Busy -> {
                pendingStore.park(item.requestId)
                _events.tryEmit(Event.Error("Saved for retry - another audio job is processing", item.requestId))
            }
            PendingStore.Outcome.AlreadyCompleted -> Unit
        }
    }

    private suspend fun process(item: PendingStore.PendingItem) = pendingStore.process(item, api, token(), jobTarget(),
        allowHostOutput = hostOutputAllowed(),
        persist = persistTranscript, onRetry = { attempt, message ->
            _events.tryEmit(Event.Retrying(attempt, AsrRetryPolicy.MAX_ATTEMPTS, message, item.requestId))
        })

    fun flushPending() {
        if (!hostReady()) return
        scope.launch {
            try {
                pendingStore.migrateIfNeeded(jobTarget())
                for (item in pendingStore.list()) {
                    if (item.job.response == null) {
                        // Respect saved Retry-After and permanent/auth rejection.
                        if (!item.job.automaticRetry ||
                                item.job.nextAttemptAtMs > System.currentTimeMillis() ||
                                item.job.target.hostIdentity != jobTarget().hostIdentity) continue
                        // A denied PC job stays parked; never let it starve
                        // later phone/notes jobs in the same sweep.
                        if (!DestinationGate.hostUploadAllowed(item.job.target.destination, hostOutputAllowed())) continue
                    }
                    when (val outcome = process(item)) {
                        is PendingStore.Outcome.Completed -> _events.tryEmit(Event.Recovered(outcome.response.text, item.destination, item.requestId))
                        PendingStore.Outcome.AlreadyCompleted -> Unit
                        PendingStore.Outcome.HostNotAllowed -> continue
                        else -> break
                    }
                }
            } catch (e: CancellationException) { throw e
            } catch (e: Exception) {
                _events.tryEmit(Event.Error("Saved audio retained: ${e.message}", null))
            }
        }
    }

    fun shutdown() {
        cancel()
        scope.cancel()
    }
}

typealias Mode = RecordingPipeline.Mode
