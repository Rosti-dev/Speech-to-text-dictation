package com.srs.android.audio

import com.srs.android.data.AsrResponse
import com.srs.android.data.AsrRetryPolicy
import com.srs.android.data.AudioJob
import com.srs.android.data.DebugLog
import com.srs.android.data.DestinationGate
import com.srs.android.data.JobTarget
import com.srs.android.data.PendingStore
import com.srs.android.data.PendingSweepPolicy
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
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.emptyFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull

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
    /** True while the user is actively waiting (keyboard visible) for a retry. */
    private val retryPriority: () -> Boolean = { true },
    /** Wakes the recovery worker when another path parks/schedules a job. */
    private val retryTick: Flow<Unit> = emptyFlow(),
    /** Session-level "pause media while recording" focus, optional for tests. */
    private val mediaFocus: MediaFocusController? = null,
    private val persistTranscript: suspend (AudioJob, String) -> Unit,
) {
    companion object {
        const val DEFAULT_CHUNK_MILLIS = 4_000L
        const val AUDIO_BITRATE_BPS = 32_000L
        /** Pipelines with the live recovery worker currently registered. */
        private val activeRecoveryPipelines = AtomicInteger(0)
        fun activeRecoveryCount(): Int = activeRecoveryPipelines.get()

        private const val HOST_WAIT_FAST_MS = 2_000L
        private const val HOST_WAIT_SLOW_START_MS = 10_000L
        private const val HOST_WAIT_SLOW_MAX_MS = 60_000L
        private const val BUSY_RETRY_MS = 1_000L
        private const val RETRY_WAIT_MIN_MS = 1_000L
        private const val RETRY_WAIT_MAX_MS = 60_000L
        private const val SWEEP_ERROR_WAIT_MS = 5_000L
        private const val LOCAL_BACKOFF_START_MS = 5_000L
        private const val LOCAL_BACKOFF_MAX_MS = 60_000L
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
        /**
         * The current session ended with its audio parked for retry (or held
         * for a denied PC target). [retryable] tells the keyboard whether it
         * may re-insert recovered text into the original field.
         */
        data class Parked(val sessionId: String, val destination: String, val retryable: Boolean) : Event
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
    private val sweepSignal = Channel<Unit>(Channel.CONFLATED)
    private val recoveryCounted = java.util.concurrent.atomic.AtomicBoolean(false)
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
        if (recoverPending) {
            if (recoveryCounted.compareAndSet(false, true)) activeRecoveryPipelines.incrementAndGet()
            // Single lifecycle worker: the process-wide sweepLock guard (not
            // this worker) owns each POST/history completion sequence.
            scope.launch { runRecoveryWorker() }
            // External triggers: a job parked by any path (PendingStore
            // callback via SrsApplication.pendingRetryTicks) re-evaluates now.
            scope.launch { retryTick.collect { sweepSignal.trySend(Unit) } }
            sweepSignal.trySend(Unit)
            debugLog?.log(DebugLog.Tag.APP, "pending sweep worker armed", "count=${activeRecoveryPipelines.get()}")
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
                    clearCurrentIf(item.requestId)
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
        if (recoverPending) flushPending()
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
            clearCurrentIf(item.requestId)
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
            // Park without notifying first so the Parked event is enqueued
            // before the sweep worker / JobService can fire (ordering race:
            // the IME must arm its field target before Recovered arrives).
            pendingStore.park(item.requestId, notify = false)
            val destination = destinationOf(item)
            clearCurrentIf(item.requestId)
            _events.tryEmit(Event.Error("Saved for retry - host is not ready", item.requestId))
            _events.tryEmit(Event.Parked(item.requestId, destination, retryable = true))
            pendingStore.park(item.requestId)
            flushPending()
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
                if (text.isBlank()) clearCurrentIf(item.requestId)
            }
            is PendingStore.Outcome.Retained -> {
                pendingStore.park(item.requestId, outcome.message, notify = false)
                val retryable = runCatching {
                    pendingStore.get(item.requestId)?.job?.automaticRetry == true
                }.getOrDefault(false)
                val destination = destinationOf(item)
                clearCurrentIf(item.requestId)
                _events.tryEmit(Event.Error(outcome.message, item.requestId))
                _events.tryEmit(Event.Parked(item.requestId, destination, retryable))
                pendingStore.park(item.requestId)
                flushPending()
            }
            PendingStore.Outcome.HostNotAllowed -> {
                val message = PendingStore.Outcome.HostNotAllowed.message
                pendingStore.park(item.requestId, message, notify = false)
                val destination = destinationOf(item)
                clearCurrentIf(item.requestId)
                _events.tryEmit(Event.Error(message, item.requestId))
                _events.tryEmit(Event.Parked(item.requestId, destination, retryable = false))
                pendingStore.park(item.requestId)
                flushPending()
            }
            PendingStore.Outcome.Busy -> {
                pendingStore.park(item.requestId, notify = false)
                val destination = destinationOf(item)
                clearCurrentIf(item.requestId)
                _events.tryEmit(Event.Error("Saved for retry - another audio job is processing", item.requestId))
                _events.tryEmit(Event.Parked(item.requestId, destination, retryable = true))
                pendingStore.park(item.requestId)
                flushPending()
            }
            PendingStore.Outcome.AlreadyCompleted -> clearCurrentIf(item.requestId)
        }
    }

    /** Latest saved destination for [item], falling back to the snapshot. */
    private fun destinationOf(item: PendingStore.PendingItem): String =
        runCatching { pendingStore.get(item.requestId)?.job?.target?.destination }.getOrNull()
            ?: item.destination

    /**
     * A parked/errored session is finished as a live capture: clearing
     * [current] makes [sessionId] null while idle so background recovery can
     * safely insert into the keyboard field once the host is back. The
     * successful-transcript path keeps it until the Transcribed event has
     * been delivered (the IME verifies session equality against it).
     */
    @Synchronized
    private fun clearCurrentIf(id: String) {
        if (current?.requestId == id) current = null
    }

    private suspend fun process(item: PendingStore.PendingItem) = pendingStore.process(item, api, token(), jobTarget(),
        allowHostOutput = hostOutputAllowed(),
        persist = persistTranscript, onRetry = { attempt, message ->
            _events.tryEmit(Event.Retrying(attempt, AsrRetryPolicy.MAX_ATTEMPTS, message, item.requestId))
        })

    fun flushPending() {
        if (recoverPending) {
            // Immediate; CONFLATED keeps a single pending wake while the
            // worker is mid-sweep, so ready-transition triggers are never lost.
            sweepSignal.trySend(Unit)
            return
        }
        // One-shot path for pipelines that do not own the recovery worker
        // (tests, notes, floating bubble).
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

    /**
     * Single lifecycle loop for parked-job recovery. Purely event/timer
     * driven (never exits while the pipeline is alive), waits on the
     * conflated [sweepSignal] so external triggers wake it early, and always
     * re-evaluates host readiness, pairing and due times on every pass.
     *
     * Stored-response jobs only need local persistence: they are finalized
     * before (and independent of) pairing, host readiness and PC output
     * gates. Upload work (response == null) respects those gates. A Retained
     * outcome with no server delay backs off locally per job instead of
     * blocking the jobs queued behind it.
     */
    private suspend fun runRecoveryWorker() {
        // Legacy sidecars (pending_*.ogg) are migrated once per pipeline life.
        runCatching { pendingStore.migrateIfNeeded(jobTarget()) }
        var slowHostDelay = HOST_WAIT_SLOW_START_MS
        var localBackoffMs = LOCAL_BACKOFF_START_MS
        val localBackoffUntil = mutableMapOf<String, Long>()
        while (true) {
            var waitMs: Long? = null
            var processed = 0
            var sleepOnSignal = false
            try {
                val route = jobTarget()
                val allowHost = hostOutputAllowed()
                val paired = PendingSweepPolicy.isPaired(token(), route)
                val items = pendingStore.list()
                val ids = items.map { it.requestId }.toSet()
                localBackoffUntil.keys.retainAll(ids)
                if (localBackoffUntil.isEmpty()) localBackoffMs = LOCAL_BACKOFF_START_MS

                // 1. Stored responses: local persistence only, never gated.
                val stored = items.filter {
                    it.job.response != null && it.job.state != "complete" && it.job.state != "discarded"
                }
                var storedBusy = false
                for (item in stored) {
                    val freshNow = System.currentTimeMillis()
                    if (localBackoffUntil[item.requestId]?.let { it > freshNow } == true) continue
                    val outcome = process(item)
                    processed++
                    when (outcome) {
                        is PendingStore.Outcome.Completed -> {
                            localBackoffUntil.remove(item.requestId)
                            debugLog?.log(DebugLog.Tag.ASR, "pending sweep stored response recovered",
                                "id=${item.requestId} dest=${item.destination} len=${outcome.response.text.length}")
                            _events.tryEmit(Event.Recovered(outcome.response.text, item.destination, item.requestId))
                        }
                        PendingStore.Outcome.AlreadyCompleted -> continue
                        PendingStore.Outcome.HostNotAllowed -> continue
                        PendingStore.Outcome.Busy -> {
                            storedBusy = true
                            break
                        }
                        is PendingStore.Outcome.Retained -> {
                            if (outcome.retryAtMs > freshNow) {
                                waitMs = (outcome.retryAtMs - freshNow)
                                    .coerceIn(RETRY_WAIT_MIN_MS, RETRY_WAIT_MAX_MS)
                                debugLog?.log(DebugLog.Tag.APP, "pending sweep stored retained",
                                    "id=${item.requestId} wait_ms=$waitMs retry_at=${outcome.retryAtMs}")
                                break
                            }
                            localBackoffUntil[item.requestId] = freshNow + localBackoffMs
                            localBackoffMs = (localBackoffMs * 2).coerceAtMost(LOCAL_BACKOFF_MAX_MS)
                            debugLog?.log(DebugLog.Tag.APP, "pending sweep stored retained locally",
                                "id=${item.requestId} backoff_ms=$localBackoffMs")
                        }
                    }
                }

                if (storedBusy) {
                    debugLog?.log(DebugLog.Tag.APP, "pending sweep busy on stored response; retrying",
                        "wait_ms=$BUSY_RETRY_MS")
                    waitMs = BUSY_RETRY_MS
                } else if (waitMs == null) {
                    // 2. Upload work (response == null): pairing/health/PC gate.
                    val eligible = items.filter {
                        it.job.response == null &&
                            PendingSweepPolicy.isEligible(it.job, route, allowHost, includeLong = true)
                    }
                    if (eligible.isEmpty()) {
                        if (processed == 0) sleepOnSignal = true
                        debugLog?.log(DebugLog.Tag.APP, "pending sweep idle", "items=${items.size}")
                    } else if (!paired) {
                        // Pairing changes re-arm via new recording/flush/health triggers.
                        sleepOnSignal = true
                        debugLog?.log(DebugLog.Tag.APP, "pending sweep waiting for pairing",
                            "eligible=${eligible.size} identity=${route.hostIdentity.take(8)}")
                    } else if (!hostReady()) {
                        val priority = retryPriority()
                        val wait = if (priority) HOST_WAIT_FAST_MS else slowHostDelay
                        debugLog?.log(DebugLog.Tag.APP, "pending sweep waiting for host",
                            "wait_ms=$wait priority=$priority eligible=${eligible.size}")
                        waitMs = wait
                        if (!priority) {
                            slowHostDelay = (slowHostDelay * 2).coerceAtMost(HOST_WAIT_SLOW_MAX_MS)
                        }
                    } else {
                        slowHostDelay = HOST_WAIT_SLOW_START_MS
                        val now = System.currentTimeMillis()
                        val due = eligible.filter {
                            localBackoffUntil[it.requestId]?.let { until -> until > now } != true &&
                                PendingSweepPolicy.shouldAttempt(it.job, route, allowHost, paired = true,
                                    includeLong = true, now = now)
                        }
                        if (due.isEmpty()) {
                            val nextDue = PendingSweepPolicy.nextDueAt(
                                items.map { it.job }, route, allowHost, includeLong = true, now = now
                            )
                            waitMs = nextDue?.let {
                                (it - now).coerceIn(RETRY_WAIT_MIN_MS, RETRY_WAIT_MAX_MS)
                            }
                            debugLog?.log(DebugLog.Tag.APP, "pending sweep waiting for retry",
                                "wait_ms=$waitMs next_in_ms=${nextDue?.let { it - now }} eligible=${eligible.size}")
                        } else {
                            for (item in due) {
                                val freshNow = System.currentTimeMillis()
                                // Guard: a candidate that stopped matching mid-sweep must
                                // not spin the loop.
                                if (localBackoffUntil[item.requestId]?.let { it > freshNow } == true) continue
                                if (!PendingSweepPolicy.shouldAttempt(item.job, route, allowHost, paired = true,
                                        includeLong = true, now = freshNow)) continue
                                val outcome = process(item)
                                processed++
                                when (outcome) {
                                    is PendingStore.Outcome.Completed -> {
                                        slowHostDelay = HOST_WAIT_SLOW_START_MS
                                        localBackoffUntil.remove(item.requestId)
                                        debugLog?.log(DebugLog.Tag.ASR, "pending sweep recovered",
                                            "id=${item.requestId} dest=${item.destination} len=${outcome.response.text.length}")
                                        _events.tryEmit(Event.Recovered(outcome.response.text, item.destination, item.requestId))
                                    }
                                    PendingStore.Outcome.AlreadyCompleted -> continue
                                    PendingStore.Outcome.HostNotAllowed -> continue
                                    PendingStore.Outcome.Busy -> {
                                        debugLog?.log(DebugLog.Tag.APP, "pending sweep busy; retrying",
                                            "id=${item.requestId} wait_ms=$BUSY_RETRY_MS")
                                        waitMs = BUSY_RETRY_MS
                                        break
                                    }
                                    is PendingStore.Outcome.Retained -> {
                                        if (outcome.retryAtMs > freshNow) {
                                            // Host asked to wait: do not hammer, do not
                                            // let later jobs jump the Retry-After.
                                            val wait = (outcome.retryAtMs - freshNow)
                                                .coerceIn(RETRY_WAIT_MIN_MS, RETRY_WAIT_MAX_MS)
                                            debugLog?.log(DebugLog.Tag.APP, "pending sweep retained",
                                                "id=${item.requestId} wait_ms=$wait retry_at=${outcome.retryAtMs}")
                                            waitMs = wait
                                            break
                                        }
                                        // No server delay (local persist failure, incomplete
                                        // import): back off just this job and keep going.
                                        localBackoffUntil[item.requestId] = freshNow + localBackoffMs
                                        localBackoffMs = (localBackoffMs * 2).coerceAtMost(LOCAL_BACKOFF_MAX_MS)
                                        debugLog?.log(DebugLog.Tag.APP, "pending sweep retained locally",
                                            "id=${item.requestId} backoff_ms=$localBackoffMs")
                                        continue
                                    }
                                }
                            }
                        }
                    }
                }
                if (waitMs == null && processed > 0) {
                    // More work may be due: re-evaluate immediately. The next
                    // pass either finds it or falls through to a timer/signal.
                    continue
                }
                // Any locally backed-off job keeps the worker waking for its
                // own retry (clamped 1..60 s).
                val upcoming = localBackoffUntil.values.minOrNull()?.let {
                    (it - System.currentTimeMillis()).coerceIn(RETRY_WAIT_MIN_MS, RETRY_WAIT_MAX_MS)
                }
                if (waitMs == null && !sleepOnSignal && upcoming == null) {
                    // All candidates were skipped by re-evaluation: never spin.
                    waitMs = RETRY_WAIT_MIN_MS
                }
                if (upcoming != null) {
                    waitMs = if (waitMs == null) upcoming else minOf(waitMs, upcoming)
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                debugLog?.logError("pending sweep failed; audio retained", e)
                waitMs = SWEEP_ERROR_WAIT_MS
            }
            val wait = waitMs
            if (wait != null) waitSweepSignal(wait) else awaitSweepSignal()
        }
    }

    private suspend fun awaitSweepSignal() {
        sweepSignal.receive()
    }

    private suspend fun waitSweepSignal(ms: Long) {
        withTimeoutOrNull(ms.coerceAtLeast(1L)) { sweepSignal.receive() }
    }

    fun shutdown() {
        cancel()
        scope.cancel()
        if (recoverPending && recoveryCounted.compareAndSet(true, false)) {
            activeRecoveryPipelines.decrementAndGet()
        }
    }
}

typealias Mode = RecordingPipeline.Mode
