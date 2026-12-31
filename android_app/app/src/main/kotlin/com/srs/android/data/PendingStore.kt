package com.srs.android.data

import android.content.Context
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.nio.file.AtomicMoveNotSupportedException
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json

/** Immutable retry scope. Only trusted address aliases may replace the saved route. */
@Serializable
data class JobTarget(
    val hostIdentity: String,
    val host: String,
    val port: Int,
    val destination: String,
    val textFilters: Boolean,
    val routeAliases: List<String> = emptyList(),
)

@Serializable
data class AudioJob(
    val schemaVersion: Int = 1,
    val requestId: String,
    val createdAtMs: Long,
    val audioName: String,
    val displayName: String,
    val format: String,
    val target: JobTarget,
    val state: String = "pending",
    val response: AsrResponse? = null,
    val emittedPrefix: String = "",
    val nextAttemptAtMs: Long = 0,
    val automaticRetry: Boolean = true,
    val error: String? = null,
    val legacySource: String? = null,
    val audioComplete: Boolean = true,
    /**
     * Highest MediaRecorder amplitude seen during capture (0..32767).
     * 0 means the microphone delivered digital silence for the whole
     * recording - the signature of a muted/blocked mic, not of a model miss.
     */
    val peakAmplitude: Int? = null,
    /**
     * "recording" = captured by the app, "import" = picked by the user,
     * "meeting" = a segment of a long meeting recording.
     * `null` marks a job written before this field existed: a non-ogg
     * container was always an import, an ogg one is treated as a recording.
     */
    val source: String? = null,
    /**
     * Id shared by all segments of one meeting. Null for a normal recording.
     * Used to group the segments of a meeting in History.
     */
    val meetingId: String? = null,
    /** 0-based position of this segment inside its meeting. */
    val segmentIndex: Int? = null,
)

/** How one job is uploaded: timeouts and multipart content type. */
data class UploadPlan(val longTimeout: Boolean, val mediaType: String)

/** Audio + sidecar in filesDir, published before the first POST. No eviction. */
class PendingStore(
    val dir: File,
    private val legacyDir: File? = null,
    private val maxStoredBytes: Long = 2L * 1024 * 1024 * 1024,
    /**
     * Called once per SOURCE_CALL job before upload (first attempt, retry,
     * manual retry and crash recovery all pass through [process]), while the
     * original audio file still exists. Used to retain the call recording in
     * its own folder before the pending file is deleted on completion.
     */
    private val retainCallAudio: (suspend (AudioJob, java.io.File) -> Unit)? = null,
    /**
     * Fired after a retryable job is parked or an upload ends in a retryable
     * Retained outcome. Never invoked while the store lock is held and never
     * allowed to throw; callers use it to re-arm live sweeps and the
     * background retry job.
     */
    private val onRetryablePending: (() -> Unit)? = null,
) {
    constructor(
        app: Context,
        retainCallAudio: (suspend (AudioJob, java.io.File) -> Unit)? = null,
        onRetryablePending: (() -> Unit)? = null,
    ) : this(
        File(app.filesDir, "pending"),
        File(app.cacheDir, "pending"),
        2L * 1024 * 1024 * 1024,
        retainCallAudio,
        onRetryablePending,
    )

    data class PendingItem(val file: File, val job: AudioJob) {
        val requestId: String get() = job.requestId
        val createdAtMs: Long get() = job.createdAtMs
        val destination: String get() = job.target.destination
        val sizeBytes: Long get() = file.length()
        val estimatedDurationMs: Long? get() = if (job.format == "ogg") sizeBytes / 4L else null
    }

    sealed interface Outcome {
        data class Completed(val job: AudioJob, val response: AsrResponse) : Outcome
        data class Retained(val message: String, val retryAtMs: Long = 0) : Outcome
        data object Busy : Outcome
        data object AlreadyCompleted : Outcome
        /** The host has not whitelisted PC output for this device; nothing was sent. */
        data object HostNotAllowed : Outcome {
            val message: String get() = "PC output is not allowed for this device - recording retained"
        }
    }

    companion object {
        /** A single process-wide dispatcher, including final/import/manual paths. */
        val sweepLock = AtomicBoolean(false)

        const val SOURCE_RECORDING = "recording"
        const val SOURCE_IMPORT = "import"
        /** A segment of a long meeting recording. */
        const val SOURCE_MEETING = "meeting"
        /** A segment of an automatically captured phone / VoIP call. */
        const val SOURCE_CALL = "call"

        /**
         * Upload plan for a job. Imports always use the long-timeout client
         * (a picked file may be a long recording), independent of container.
         * Meeting segments do too: a five minute segment can take minutes to
         * upload and transcribe. Legacy jobs without a `source` are imports
         * unless they are ogg.
         */
        fun uploadPlan(job: AudioJob): UploadPlan {
            val isImport = job.source == SOURCE_IMPORT ||
                (job.source == null && job.format != "ogg")
            val isMeeting = job.source == SOURCE_MEETING || job.source == SOURCE_CALL
            return UploadPlan(
                longTimeout = isImport || isMeeting,
                mediaType = if (isImport) AudioFormats.mediaTypeFor(job.format) else "audio/ogg",
            )
        }
    }

    private val json = Json { ignoreUnknownKeys = true; encodeDefaults = true }
    private val importLock = Any()
    private val migrationLock = Any()
    private val _problems = MutableStateFlow<List<String>>(emptyList())
    val problems = _problems.asStateFlow()

    init {
        if (!dir.isDirectory && !dir.mkdirs()) report("Could not open saved-audio directory")
        // This store is a process singleton. An interrupted recording remains
        // recoverable after restart, never cleaned as a cache chunk.
        metadataFiles().forEach { file ->
            try {
                val job = read(file)
                if (job.state == "recording") write(job.copy(state = "pending"))
                if (job.state == "importing") {
                    if (audio(job).isFile) write(job.copy(state = "pending", audioComplete = true))
                    else {
                        val partial = File(dir, "${job.audioName}.part")
                        write(job.copy(state = "pending", audioName = if (partial.exists()) partial.name else job.audioName,
                            automaticRetry = false, error = "Import interrupted - original source retained"))
                    }
                }
                if (job.state == "discarded") cleanDiscardedAudio(job.requestId)
            } catch (e: Exception) { report("Could not recover ${file.name}: ${e.message}") }
        }
        dir.listFiles { f -> f.isFile && f.name.startsWith("job_") && f.extension != "json" && f.extension != "tmp" }
            ?.filter { !File(dir, "${it.name.substringBefore('.')}.json").exists() }
            ?.forEach { report("Unmatched local audio retained for recovery: ${it.name}") }
    }

    @Synchronized
    fun beginRecording(
        target: JobTarget,
        displayName: String = "Voice recording",
        source: String = SOURCE_RECORDING,
        meetingId: String? = null,
        segmentIndex: Int? = null,
    ): PendingItem {
        admit()
        val id = UUID.randomUUID().toString()
        val job = AudioJob(requestId = id, createdAtMs = System.currentTimeMillis(),
            audioName = "job_$id.ogg", displayName = displayName, format = "ogg",
            target = target, state = "recording", source = source,
            meetingId = meetingId, segmentIndex = segmentIndex)
        write(job)
        val file = audio(job)
        if (!file.createNewFile()) throw IOException("Recording file already exists")
        return PendingItem(file, job)
    }

    /**
     * Preserve the original container (mp4/mkv/ogg/…). [extension] wins over
     * the file name, which itself wins over the MIME type. A failed copy never
     * deletes the SAF source.
     */
    fun importAudio(input: InputStream, name: String, target: JobTarget, extension: String? = null,
        createdAtMs: Long = System.currentTimeMillis(),
        legacySource: String? = null): PendingItem = synchronized(importLock) {
        admit()
        val id = UUID.randomUUID().toString()
        val container = extension?.lowercase()?.takeIf { it.length in 1..10 && it.all(Char::isLetterOrDigit) }
            ?: AudioFormats.extensionFor(name)
        val job = AudioJob(requestId = id, createdAtMs = createdAtMs,
            audioName = "job_$id.$container", displayName = name, format = container,
            target = target, legacySource = legacySource, state = "importing", audioComplete = false,
            source = SOURCE_IMPORT)
        val out = audio(job)
        val temporary = File(dir, "${out.name}.part")
        try {
            write(job)
            FileOutputStream(temporary).use { stream ->
                val buffer = ByteArray(64 * 1024)
                var total = 0L
                val available = (maxStoredBytes - storedBytes()).coerceAtLeast(0)
                while (true) {
                    val count = input.read(buffer)
                    if (count < 0) break
                    total += count
                    if (total > available) throw IOException("Saved-audio storage limit reached - source retained")
                    stream.write(buffer, 0, count)
                }
                if (total == 0L) throw IOException("The selected audio is empty")
                stream.fd.sync()
            }
            publish(temporary, out)
            val ready = job.copy(state = "pending", audioComplete = true)
            write(ready)
            return@synchronized PendingItem(out, ready)
        } catch (e: Exception) {
            runCatching {
                write(job.copy(state = "pending", audioName = if (out.exists()) out.name else temporary.name,
                    audioComplete = out.exists(), automaticRetry = false,
                    error = "Could not finish importing audio - source retained"))
            }
            report("Could not save $name; source retained. Local copy: ${out.name}")
            // Partial/orphan copies are left for diagnosis/recovery, not erased.
            throw e
        }
    }

    /** Legacy IDs were never stored; assign one once, not on every retry. */
    fun migrateIfNeeded(target: JobTarget): Unit = synchronized(migrationLock) {
        if (target.host.isBlank() || target.hostIdentity == "unpaired") return@synchronized
        // Even an incomplete migrated job keeps its assigned identity. Do not
        // create a fresh partial copy/UUID on every periodic migration sweep.
        val known = metadataFiles().mapNotNull { runCatching { read(it).legacySource }.getOrNull() }.toSet()
        listOfNotNull(legacyDir, dir).distinct().forEach { folder ->
            folder.listFiles { f -> f.isFile && f.name.startsWith("pending_") && f.extension == "ogg" }
                ?.forEach sourceLoop@ { source ->
                    try {
                        if (source.absolutePath in known) return@sourceLoop
                        val stem = source.name.removePrefix("pending_").removeSuffix(".ogg")
                        val epoch = stem.substringBeforeLast('_').toLongOrNull() ?: return@sourceLoop
                        // Keep a legacy "host" suffix as "host": never silently
                        // rewrite the user's saved destination. process() and the
                        // UI gate block the upload until PC output is allowed; the
                        // user can retarget it explicitly.
                        val destination = if (stem.substringAfterLast('_') == "host") "host" else "phone"
                        val item = source.inputStream().use {
                            importAudio(it, source.name, target.copy(destination = destination, textFilters = false),
                                extension = "ogg", createdAtMs = epoch, legacySource = source.absolutePath)
                        }
                        // A unique new copy and its metadata are now durable.
                        // Never assume an existing same-named file is identical.
                        if (item.file.length() == source.length()) source.delete()
                    } catch (e: Exception) { report("Legacy audio retained: ${source.name}: ${e.message}") }
                }
        }
    }

    @Synchronized
    fun list(): List<PendingItem> = metadataFiles().mapNotNull { file ->
        try {
            val job = read(file)
            if (job.state == "complete" || job.state == "discarded" || job.state == "recording" || job.state == "importing") null
            else PendingItem(audio(job), job)
        } catch (e: Exception) {
            report("Saved-audio metadata unreadable: ${file.name}; audio retained")
            null
        }
    }.sortedBy { it.createdAtMs }

    @Synchronized
    fun get(id: String): PendingItem? {
        val file = metadata(id)
        if (!file.exists()) return null
        val job = read(file)
        return PendingItem(audio(job), job)
    }

    @Synchronized
    fun rememberPrefix(id: String, prefix: String) {
        val item = get(id) ?: throw IOException("Recording metadata is missing")
        if (item.job.state == "discarded") return
        write(item.job.copy(emittedPrefix = prefix))
    }

    /**
     * Explicit cancel of an unsubmitted recording. Publish the tombstone before
     * deleting audio so a crash cannot turn a successful cancel into a retry.
     * A preview may own sweepLock, but it uses a different ID/range: no final
     * owner can exist while this job is still in the recording state.
     */
    @Synchronized
    fun discardRecording(id: String): Boolean {
        val item = get(id) ?: throw IOException("Recording metadata is missing")
        if (item.job.state != "recording") return false
        write(item.job.copy(state = "discarded", automaticRetry = false, response = null,
            emittedPrefix = "", error = null, nextAttemptAtMs = 0))
        return true
    }

    /** Called only after the recorder is stopped; restart also retries cleanup. */
    @Synchronized
    fun cleanDiscardedAudio(id: String) {
        val item = get(id) ?: return
        if (item.job.state == "discarded" && item.file.exists() && !item.file.delete())
            report("Recording canceled; local audio cleanup will be retried: ${item.file.name}")
    }

    /**
     * Throw away every segment of [meetingId] that has not been sent yet.
     * Segments that already reached the host are History entries and are left
     * alone (the user can delete them there).
     *
     * @return how many jobs were discarded.
     */
    @Synchronized
    fun discardMeeting(meetingId: String): Int {
        var discarded = 0
        metadataFiles().forEach { file ->
            val job = runCatching { read(file) }.getOrNull() ?: return@forEach
            if (job.meetingId != meetingId) return@forEach
            if (job.state == "complete" || job.state == "discarded") return@forEach
            write(job.copy(state = "discarded", automaticRetry = false, response = null,
                emittedPrefix = "", error = null, nextAttemptAtMs = 0))
            cleanDiscardedAudio(job.requestId)
            discarded++
        }
        return discarded
    }

    /**
     * Remove finished job receipts older than [cutoffMs]. Pending, failed and
     * in-progress audio is never touched. The sidecar's last-modified time is
     * written when the job completes/discards, so it is the retention anchor.
     */
    @Synchronized
    fun pruneCompleted(cutoffMs: Long): Int {
        if (cutoffMs <= 0) return 0
        var removed = 0
        metadataFiles().forEach { file ->
            try {
                val modified = file.lastModified()
                if (modified <= 0 || modified >= cutoffMs) return@forEach
                val job = read(file)
                when (job.state) {
                    "complete" -> if (file.delete()) removed++
                    "discarded" -> {
                        cleanDiscardedAudio(job.requestId)
                        if (file.delete()) removed++
                    }
                }
            } catch (_: Exception) {
                // A corrupt sidecar is left for inspection.
            }
        }
        return removed
    }

    @Synchronized
    fun sealRecording(id: String) {
        val item = get(id) ?: throw IOException("Recording metadata is missing")
        if (item.file.isFile) FileOutputStream(item.file, true).use { it.fd.sync() }
    }

    /** Persist capture diagnostics (peak microphone amplitude) on the job. */
    @Synchronized
    fun notePeakAmplitude(id: String, peak: Int) {
        val item = get(id) ?: return
        if (item.job.state == "complete" || item.job.state == "discarded") return
        if (item.job.peakAmplitude == peak) return
        write(item.job.copy(peakAmplitude = peak))
    }

    /**
     * Retarget a recording that is still being captured. The keyboard's
     * "To: PC / To: Phone" chip can be flipped while the user is still
     * dictating, and the final upload must honour the value at Stop.
     *
     * The destination stays frozen once capture ends: this returns false as
     * soon as the job leaves the "recording" state, which is what keeps a
     * parked or uploaded job bound to the destination it was sent with.
     *
     * This only records the user's choice while capture is live; the
     * authoritative PC-output gate is [process] (plus the pipeline/UI gate
     * that refuses to request "host" while it is not allowed).
     */
    @Synchronized
    fun setRecordingDestination(id: String, destination: String): Boolean {
        val item = get(id) ?: return false
        if (item.job.state != "recording") return false
        val normalized = if (destination == "host") "host" else "phone"
        if (item.job.target.destination == normalized) return true
        write(item.job.copy(target = item.job.target.copy(destination = normalized)))
        return true
    }

    /**
     * Switch a parked job to another destination chosen by the user:
     * "phone" (transcript stays on the phone), "host" (paste on the PC, only
     * when the host allows it) or "notes" (saved as a note). Used for
     * recordings that were not transcribed at capture time.
     *
     * This only rewrites the sidecar; the authoritative PC-output gate is
     * [process], which refuses to upload "host" jobs until allowed.
     */
    fun retarget(id: String, destination: String): Boolean {
        val changed = synchronized(this) {
            val item = get(id) ?: return false
            val job = item.job
            if (job.state == "recording" || job.state == "complete" || job.state == "discarded") return false
            if (job.response != null) return false
            val normalized = when (destination) {
                "host" -> "host"
                "notes" -> "notes"
                else -> "phone"
            }
            if (job.target.destination == normalized) return true
            write(job.copy(
                target = job.target.copy(destination = normalized),
                automaticRetry = true,
                nextAttemptAtMs = 0,
                error = null,
            ))
            true
        }
        // Callback runs AFTER the store monitor is released.
        if (changed) notifyRetryablePending()
        return changed
    }

    /** Retarget a parked job to phone output. */
    fun retargetToPhone(id: String): Boolean = retarget(id, "phone")

    /**
     * Write the parked sidecar. With [notify] false the retry callback is
     * skipped so a caller can emit its own events before waking the sweep
     * worker or background job (and then call park(id) again to notify).
     */
    fun park(id: String, message: String? = null, notify: Boolean = true) {
        // Callback runs AFTER the store monitor is released so a listener that
        // touches the store (or schedules work) can never deadlock here.
        val retryable = synchronized(this) {
            val item = get(id) ?: return
            if (item.job.state != "complete" && item.job.state != "discarded" && item.job.response == null) {
                write(item.job.copy(state = "pending", error = message ?: item.job.error))
                item.job.automaticRetry
            } else {
                false
            }
        }
        if (retryable && notify) notifyRetryablePending()
    }

    private fun notifyRetryablePending() {
        runCatching { onRetryablePending?.invoke() }
    }

    /** True when at least one saved job is still waiting for automatic retry. */
    @Synchronized
    fun hasAnyRetryable(): Boolean = runCatching {
        list().any { it.job.response == null && it.job.automaticRetry }
    }.getOrDefault(false)

    /**
     * True when any saved job still needs work: a stored response waiting for
     * local persistence, or a retryable upload. Used to decide whether the
     * background retry job should be armed at all.
     */
    @Synchronized
    fun hasAnyPendingWork(): Boolean = runCatching {
        list().any { it.job.response != null || it.job.automaticRetry }
    }.getOrDefault(false)

    /** True when a retryable saved job belongs to [hostIdentity]. */
    @Synchronized
    fun hasRetryableForHost(hostIdentity: String): Boolean = runCatching {
        list().any {
            it.job.response == null && it.job.automaticRetry &&
                it.job.target.hostIdentity == hostIdentity
        }
    }.getOrDefault(false)

    /** Explicit user deletion only, serialized against every upload owner. */
    /** Call group ids of unfinished call jobs, for note clear/delete cleanup. */
    @Synchronized
    fun callGroupIds(): List<String> = metadataFiles().mapNotNull { file ->
        runCatching { read(file) }.getOrNull()
            ?.takeIf { it.source == SOURCE_CALL && it.state != "complete" && it.state != "discarded" }
            ?.let { it.meetingId ?: it.requestId }
    }.distinct()

    fun delete(item: PendingItem): Boolean {
        if (!sweepLock.compareAndSet(false, true)) return false
        return try { remove(item.requestId) } finally { sweepLock.set(false) }
    }

    fun deleteAll(): Int {
        if (!sweepLock.compareAndSet(false, true)) return 0
        return try { list().count { remove(it.requestId) } } finally { sweepLock.set(false) }
    }

    private fun remove(id: String): Boolean = synchronized(this) {
        val item = get(id) ?: return@synchronized true
        if (item.file.exists() && !item.file.delete()) return@synchronized false
        !metadata(id).exists() || metadata(id).delete()
    }

    /**
     * One owner from POST through history acknowledgement. On cancellation or
     * failure the same sidecar and bytes remain. A saved successful response
     * bypasses POST if local history persistence needs another attempt.
     */
    suspend fun process(
        item: PendingItem,
        api: SrsApi,
        token: String,
        route: JobTarget,
        allowHostOutput: Boolean,
        manual: Boolean = false,
        persist: suspend (AudioJob, String) -> Unit,
        onRetry: (Int, String) -> Unit = { _, _ -> },
        now: () -> Long = System::currentTimeMillis,
        wait: suspend (Long) -> Unit = { delay(it) },
    ): Outcome {
        if (!sweepLock.compareAndSet(false, true)) return Outcome.Busy
        try {
            var job = get(item.requestId)?.job ?: return if (item.file.exists()) {
                report("Metadata missing for ${item.requestId}; audio retained")
                Outcome.Retained("Recording metadata is missing - audio retained; cannot retry safely")
            } else Outcome.AlreadyCompleted
            if (job.state == "complete" || job.state == "discarded") return Outcome.AlreadyCompleted
            if (job.source == SOURCE_CALL && retainCallAudio != null) {
                // Single choke point for call audio retention: before any
                // upload, and also when a stored response is being finalized
                // after a crash. Failure is logged by the callback and never
                // blocks transcription.
                val audioFile = audio(job)
                if (audioFile.isFile && audioFile.length() > 0L) {
                    try {
                        retainCallAudio.invoke(job, audioFile)
                    } catch (e: CancellationException) {
                        throw e
                    } catch (_: Exception) {
                        // Callback already records diagnostics; keep going.
                    }
                }
            }
            if (job.response == null) {
                // Single authoritative upload choke point for PC output: never
                // send a host-destination job (or mutate its sidecar/upload
                // state) while the host has not allowed remote output here.
                // Jobs with a stored response skip this block and still finish
                // local persistence below.
                if (!DestinationGate.hostUploadAllowed(job.target.destination, allowHostOutput))
                    return Outcome.HostNotAllowed
                if (job.nextAttemptAtMs > now() || (!manual && !job.automaticRetry))
                    return Outcome.Retained(job.error ?: "Saved for retry", job.nextAttemptAtMs)
                if (token.isBlank() || job.target.hostIdentity == "unpaired" || route.hostIdentity != job.target.hostIdentity)
                    return Outcome.Retained("Pairing changed or missing - audio retained for the original host")
                // Do not send credentials to an arbitrary new Settings address.
                val host = if (route.host == job.target.host || route.host in job.target.routeAliases)
                    route.host else job.target.host
                if (host.isBlank()) return Outcome.Retained("Original host is not configured - audio retained")
                if (!job.audioComplete) return Outcome.Retained("Import is incomplete - source and local audio retained")
                if (!audio(job).isFile || audio(job).length() == 0L) {
                    if (!writeIfNotTombstoned(job.copy(state = "pending", automaticRetry = false, error = "Audio is missing or empty - retained for review"))) {
                        return Outcome.AlreadyCompleted
                    }
                    return Outcome.Retained("Audio is missing or empty - retained for review")
                }
                job = prepareUpload(job.requestId) ?: return Outcome.AlreadyCompleted
                val plan = uploadPlan(job)
                var result: AsrResponse? = null
                for (attempt in 1..AsrRetryPolicy.MAX_ATTEMPTS) {
                    if (isTombstoned(job.requestId)) return Outcome.AlreadyCompleted
                    try {
                        result = if (plan.longTimeout) api.transcribeFile(token, host, job.target.port, audio(job),
                            job.target.destination, job.target.textFilters, job.requestId, plan.mediaType)
                        else api.transcribe(token, host, job.target.port,
                            audio(job), job.target.destination, job.target.textFilters, job.requestId)
                        break
                    } catch (e: CancellationException) { throw e
                    } catch (e: Exception) {
                        val retryable = AsrRetryPolicy.retryable(e)
                        val pause = AsrRetryPolicy.delayMillis(e, attempt, now())
                        val next = if (pause > Long.MAX_VALUE - now()) Long.MAX_VALUE else now() + pause
                        val message = AsrRetryPolicy.message(e)
                        job = job.copy(nextAttemptAtMs = next, automaticRetry = retryable, error = message)
                        // Conditional write: an abort/delete while the upload
                        // was in flight must not be overwritten by a retry.
                        if (!writeIfNotTombstoned(job)) return Outcome.AlreadyCompleted
                        if (!retryable || attempt == AsrRetryPolicy.MAX_ATTEMPTS || pause > AsrRetryPolicy.MAX_FOREGROUND_WAIT_MS) {
                            if (retryable) notifyRetryablePending()
                            return Outcome.Retained(message, next)
                        }
                        onRetry(attempt, message)
                        wait(pause)
                    }
                }
                val succeeded = job.copy(state = "succeeded", response = result ?: return Outcome.Retained("Audio retained"), error = null)
                if (!writeIfNotTombstoned(succeeded)) return Outcome.AlreadyCompleted
                job = succeeded
            }
            val response = job.response ?: return Outcome.Retained("Audio retained")
            val text = TranscriptText.clean(response.text, job.target.textFilters)
            // Abort/delete may have tombstoned this job while the upload ran.
            // Re-read the sidecar before persisting or acknowledging completion.
            val beforePersist = get(job.requestId)?.job
            if (beforePersist == null || beforePersist.state == "discarded" || beforePersist.state == "complete") {
                return Outcome.AlreadyCompleted
            }
            // A confirmed no-speech result has nothing to record. This also
            // keeps the local acknowledgement independent of a blank History
            // write (the job is still completed and its audio released).
            if (text.isNotBlank()) {
                // append(jobId) is idempotent even if a crash occurs between
                // the history write and this local acknowledgement.
                persist(job, text)
            }
            val completed = job.copy(state = "complete", response = null, emittedPrefix = "")
            // Atomic under the PendingStore monitor so discardMeeting either
            // wins (tombstone stays) or sees "complete" and leaves it alone.
            if (!tryMarkComplete(job.requestId, completed)) {
                return Outcome.AlreadyCompleted
            }
            // Keep the tiny receipt so stale manual/background lists cannot
            // redeliver. Only confirmed local completion releases the audio.
            audio(job).delete()
            // The caller still needs the claimed STREAM prefix for live final
            // delivery; the durable completion receipt itself stays compact.
            return Outcome.Completed(completed.copy(emittedPrefix = job.emittedPrefix), response.copy(text = text))
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            report("Job ${item.requestId} retained: ${e.message}")
            return Outcome.Retained("Could not finish locally - audio retained: ${e.message}")
        } finally { sweepLock.set(false) }
    }

    @Synchronized
    private fun prepareUpload(id: String): AudioJob? {
        val job = get(id)?.job ?: return null
        if (job.state == "complete" || job.state == "discarded") return null
        return job.copy(state = "pending").also { write(it) }
    }

    /**
     * Write the completion receipt only if a concurrent discard has not
     * already tombstoned this job. Runs under the same monitor as
     * [discardMeeting], so check and write are atomic.
     */
    @Synchronized
    private fun tryMarkComplete(id: String, completed: AudioJob): Boolean {
        val current = get(id)?.job ?: return false
        if (current.state == "discarded" || current.state == "complete") return false
        write(completed)
        return true
    }

    /** True when the sidecar is gone, discarded or already complete. */
    @Synchronized
    private fun isTombstoned(id: String): Boolean {
        val current = get(id)?.job ?: return true
        return current.state == "discarded" || current.state == "complete"
    }

    /** Conditional progress write; never resurrects a discarded/complete job. */
    @Synchronized
    private fun writeIfNotTombstoned(job: AudioJob): Boolean {
        val current = get(job.requestId)?.job ?: return false
        if (current.state == "discarded" || current.state == "complete") return false
        write(job)
        return true
    }

    private fun metadataFiles(): List<File> = dir.listFiles { f -> f.isFile && f.name.startsWith("job_") && f.extension == "json" }?.toList() ?: emptyList()
    private fun metadata(id: String): File {
        UUID.fromString(id)
        return File(dir, "job_$id.json")
    }
    private fun audio(job: AudioJob): File {
        require(job.audioName == File(job.audioName).name && job.audioName.startsWith("job_${job.requestId}."))
        return File(dir, job.audioName)
    }
    private fun read(file: File): AudioJob = json.decodeFromString(AudioJob.serializer(), file.readText()).also {
        require(it.schemaVersion == 1 && metadata(it.requestId).name == file.name)
        audio(it)
    }
    @Synchronized
    private fun write(job: AudioJob) {
        val file = metadata(job.requestId)
        val temporary = File(dir, "${file.name}.${UUID.randomUUID()}.tmp")
        FileOutputStream(temporary).use { stream ->
            stream.write(json.encodeToString(AudioJob.serializer(), job).toByteArray(Charsets.UTF_8))
            stream.fd.sync()
        }
        publish(temporary, file)
    }
    private fun publish(source: File, destination: File) {
        try {
            Files.move(source.toPath(), destination.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        } catch (_: AtomicMoveNotSupportedException) {
            throw IOException("Storage does not support atomic saved-audio updates; source retained")
        }
    }
    private fun storedBytes(): Long = dir.listFiles()?.sumOf { if (it.isFile) it.length() else 0L } ?: 0L
    private fun admit() {
        if (!dir.isDirectory && !dir.mkdirs()) throw IOException("Could not open saved-audio directory")
        if (storedBytes() >= maxStoredBytes) throw IOException("Saved-audio storage limit reached - delete recordings explicitly to free space")
    }
    @Synchronized
    private fun report(message: String) { _problems.value = (_problems.value + message).distinct().takeLast(20) }
}
