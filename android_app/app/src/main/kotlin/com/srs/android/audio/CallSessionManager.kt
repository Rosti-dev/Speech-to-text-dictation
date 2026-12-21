package com.srs.android.audio

import android.content.Context
import android.media.AudioManager
import com.srs.android.R
import com.srs.android.data.AudioJob
import com.srs.android.data.CallAudioStore
import com.srs.android.data.CallDiagnosticsStore
import com.srs.android.data.CallMeta
import com.srs.android.data.CallMetaStore
import com.srs.android.data.CallNoteDetails
import com.srs.android.data.CallerExclusions
import com.srs.android.data.DebugLog
import com.srs.android.data.ExcludedCaller
import com.srs.android.data.NotesStore
import com.srs.android.data.PendingStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.text.DateFormat
import java.util.Date
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap

/**
 * Result of [CallSessionManager.beginCall]: whether an unfinished call was
 * adopted, and whether the caller is excluded (the session was already aborted).
 */
data class BeginCallResult(
    val meta: CallMeta,
    val adopted: Boolean,
    val excludedCaller: Boolean = false,
)

/**
 * Owns the lifecycle of one phone/VoIP call recording:
 *  - a durable CallMeta + active marker created before the first segment,
 *  - retained copies of call audio (delegated from PendingStore's single
 *    choke point before transcription deletes the pending file),
 *  - the "Call ..." note (metadata, idempotent per-segment transcript append,
 *    audio list), and
 *  - persistent diagnostics used to polish WhatsApp call handling.
 *
 * All note/meta/abort mutations are serialized by [callMutex]; a per-call
 * aborted marker prevents an in-flight upload from resurrecting a call note
 * after the user aborts or deletes it.
 */
class CallSessionManager(
    private val context: Context,
    private val notes: NotesStore,
    private val metaStore: CallMetaStore,
    private val audioStore: CallAudioStore,
    private val diagnostics: CallDiagnosticsStore,
    private val pendingStore: PendingStore? = null,
    private val resolver: CallIdentityResolver = CallIdentityResolver(context),
    private val ignoredApps: () -> Set<String> = { emptySet() },
    private val excludedCallers: () -> List<ExcludedCaller> = { emptyList() },
    private val callAudioRetentionDays: () -> Int = { 30 },
    private val callAudioMaxMb: () -> Int = { 1024 },
    private val debugLog: DebugLog? = null,
) {
    private val callMutex = Mutex()
    private val snapshots = ConcurrentHashMap<String, MutableList<String>>()
    private val lastForeground = ConcurrentHashMap<String, String>()
    private val lastAttributed = ConcurrentHashMap<String, String>()
    private val lastSnapshotSampleAt = ConcurrentHashMap<String, Long>()
    private val lastHeartbeatAt = ConcurrentHashMap<String, Long>()
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    /** A crashed call is only adopted when it was active very recently. */
    private val adoptWindowMs = 180_000L

    private fun lastSeen(meta: CallMeta): Long = maxOf(meta.lastSeenAtMs, meta.startedAtMs)
    private fun isFresh(meta: CallMeta, now: Long): Boolean = now - lastSeen(meta) <= adoptWindowMs

    // --- recording lifecycle -------------------------------------------------

    /**
     * Start or adopt the active call. Persists CallMeta and active.json before
     * the first audio segment opens; if the process died mid-call and the
     * active marker is still present, the same callId is reused so no duplicate
     * call note is created.
     */
    suspend fun beginCall(initialAppPackage: String?, initialForeground: String?, audioMode: Int): BeginCallResult {
        val attributed = initialAppPackage?.trim()?.takeIf { it.isNotEmpty() }
        val snapshot = if (attributed != null) snapshotFor(attributed) else null
        return callMutex.withLock {
            val now = System.currentTimeMillis()
            val active = metaStore.active()
            val existing = active?.let { metaStore.load(it.callId) }
            if (existing != null && existing.endedAtMs == null && !existing.aborted &&
                !metaStore.isAborted(existing.callId) && isFresh(existing, now)
            ) {
                val snapshotTexts = snapshot?.texts.orEmpty()
                val adoptedIds = CallerExclusions
                    .identitiesFromCall(existing.number, existing.withName)
                    .plus(CallerExclusions.identitiesFromWindowTexts(snapshotTexts, existing.appLabel))
                if (CallerExclusions.matches(excludedCallers(), adoptedIds)) {
                    abortCleanupLocked(existing.callId, "excluded_caller")
                    diagnostic("call_ignored_excluded_caller", existing.callId) {
                        put("reason", "adopt")
                        put("appPackage", existing.appPackage ?: attributed)
                        put("foreground", initialForeground)
                        put("audioMode", audioMode)
                    }
                    logSummary(
                        "call excluded by caller setting",
                        existing.callId,
                        "adopted=true app=${existing.appPackage ?: attributed ?: "?"} fg=${initialForeground ?: "?"}",
                    )
                    return BeginCallResult(existing, adopted = true, excludedCaller = true)
                }
                var meta = existing.copy(lastSeenAtMs = now)
                if (attributed != null && attributed.isNotEmpty() &&
                    (meta.appPackage == null || meta.appPackage != attributed)
                ) {
                    meta = meta.copy(
                        appPackage = attributed,
                        appLabel = CallAppCatalog.appLabel(context, attributed),
                    )
                }
                val fg = initialForeground?.takeIf { it.isNotBlank() }
                if (fg != null && fg !in meta.seenPackages) {
                    meta = meta.copy(seenPackages = meta.seenPackages + fg)
                }
                if (existing.withName == null) {
                    val candidate = CallIdentityResolver.chooseWindowCallerCandidate(
                        snapshotTexts,
                        meta.appLabel,
                    )
                    if (candidate != null) {
                        meta = meta.copy(withName = candidate, withSource = "call_screen")
                    }
                }
                metaStore.save(meta)
                metaStore.setActive(meta.callId, meta.startedAtMs)
                snapshot?.let { recordSnapshotLocked(meta.callId, it) }
                lastSnapshotSampleAt[meta.callId] = now
                lastForeground[meta.callId] = fg.orEmpty()
                lastAttributed[meta.callId] = meta.appPackage.orEmpty()
                lastHeartbeatAt[meta.callId] = now
                diagnostic("call_resumed", meta.callId) {
                    put("adopted", true)
                    put("appPackage", meta.appPackage)
                    put("foreground", fg)
                    put("audioMode", audioMode)
                }
                logSummary("call resumed", meta.callId, "adopted=true app=${meta.appPackage ?: "?"} fg=${fg ?: "?"}")
                return BeginCallResult(meta, adopted = true)
            }

            val callId: String
            val startedAt: Long
            if (existing == null && active != null && !metaStore.isAborted(active.callId) &&
                now - active.startedAtMs <= adoptWindowMs
            ) {
                // Crash between writing active.json and the first meta write.
                callId = active.callId
                startedAt = active.startedAtMs
            } else {
                callId = UUID.randomUUID().toString()
                startedAt = now
            }
            val am = context.getSystemService(AudioManager::class.java)
            var meta = CallMeta(
                callId = callId,
                startedAtMs = startedAt,
                lastSeenAtMs = now,
                appPackage = attributed,
                appLabel = CallAppCatalog.appLabel(context, attributed),
                seenPackages = listOfNotNull(initialForeground?.takeIf { it.isNotBlank() }),
                modeInitial = audioMode,
            )
            metaStore.save(meta)
            metaStore.setActive(callId, startedAt)
            snapshot?.let { recordSnapshotLocked(callId, it) }
            lastSnapshotSampleAt[callId] = now
            val snapshotTexts = snapshot?.texts.orEmpty()
            val callIds = CallerExclusions
                .identitiesFromCall(meta.number, meta.withName)
                .plus(CallerExclusions.identitiesFromWindowTexts(snapshotTexts, meta.appLabel))
            if (CallerExclusions.matches(excludedCallers(), callIds)) {
                abortCleanupLocked(callId, "excluded_caller")
                diagnostic("call_ignored_excluded_caller", callId) {
                    put("reason", "begin")
                    put("appPackage", attributed)
                    put("foreground", initialForeground)
                    put("audioMode", audioMode)
                }
                logSummary(
                    "call excluded by caller setting",
                    callId,
                    "adopted=false app=${attributed ?: "?"} fg=${initialForeground ?: "?"} mode=$audioMode",
                )
                return BeginCallResult(meta, adopted = false, excludedCaller = true)
            }
            if (meta.withName == null) {
                val candidate = CallIdentityResolver.chooseWindowCallerCandidate(
                    snapshotTexts,
                    meta.appLabel,
                )
                if (candidate != null) {
                    meta = meta.copy(withName = candidate, withSource = "call_screen")
                    metaStore.save(meta)
                }
            }
            lastForeground[callId] = initialForeground.orEmpty()
            lastAttributed[callId] = attributed.orEmpty()
            lastHeartbeatAt[callId] = now
            diagnostic("call_start", callId) {
                put("adopted", false)
                put("appPackage", attributed)
                put("appLabel", meta.appLabel)
                put("foreground", initialForeground)
                put("audioMode", audioMode)
                put("route", CallAudioRoute.communicationLabel(am))
                put("inputs", CallAudioRoute.inputTypes(am))
                put("callLogPermission", resolver.hasCallLogPermission())
                put("contactsPermission", resolver.hasContactsPermission())
                put("callExemption", CallMicAccess.isEnabled(context))
                snapshot?.let { putWindow(it) }
            }
            logSummary(
                "call session started",
                callId,
                "app=${attributed ?: "?"} fg=${initialForeground ?: "?"} mode=$audioMode exemption=${CallMicAccess.isEnabled(context)} callLog=${resolver.hasCallLogPermission()} contacts=${resolver.hasContactsPermission()}",
            )
            return BeginCallResult(meta, adopted = false)
        }
    }

    /** Persist a throttled liveness timestamp while a call is still active. */
    suspend fun heartbeat(callId: String) {
        val now = System.currentTimeMillis()
        val prev = lastHeartbeatAt.put(callId, now) ?: 0L
        if (prev != 0L && now - prev < 10_000L) return
        callMutex.withLock {
            val meta = metaStore.load(callId) ?: return
            if (meta.endedAtMs != null || metaStore.isAborted(callId)) return
            metaStore.save(meta.copy(lastSeenAtMs = now))
        }
    }

    /**
     * Called every poll while a call is active. Checks the caller against the
     * exclusion list first (returning true when the caller must be aborted),
     * then logs foreground package changes, updates seen packages, adopts an
     * attributed call app (for example WhatsApp becoming foreground after
     * answering from the lock screen) and captures a bounded call-screen
     * snapshot for the attributed call app only. Unknown/unattributed apps
     * rely on end-of-call CallLog resolution and backfill. Snapshots are
     * throttled to at most once every 3 s even when nothing changed.
     */
    suspend fun onCallPulse(
        callId: String,
        foreground: String?,
        audioMode: Int,
        attributedPackage: String?,
    ): Boolean {
        val fg = foreground?.takeIf { it.isNotBlank() }
        val prevFg = lastForeground[callId]
        val prevAttr = lastAttributed[callId].orEmpty()
        val attr = attributedPackage?.trim()?.takeIf { it.isNotEmpty() }
        val attrChanged = attr != null && attr != prevAttr
        val attrStateChanged = attr.orEmpty() != prevAttr
        val fgChanged = fg != null && fg != prevFg
        val nowMs = System.currentTimeMillis()
        val lastSampleAt = lastSnapshotSampleAt[callId] ?: 0L
        val throttleElapsed = lastSampleAt == 0L || nowMs - lastSampleAt >= 3_000L
        val shouldSample = attr != null && (fgChanged || attrStateChanged || throttleElapsed)
        val snapshot = if (shouldSample && attr != null) snapshotFor(attr) else null
        val freshTexts = snapshot?.texts.orEmpty()

        val meta = metaStore.load(callId)
        if (meta == null || meta.endedAtMs != null || metaStore.isAborted(callId)) return false

        val storedTexts = callMutex.withLock { snapshots[callId]?.toList().orEmpty() }
        val identityIds = CallerExclusions
            .identitiesFromCall(meta.number, meta.withName)
            .plus(
                CallerExclusions.identitiesFromWindowTexts(
                    storedTexts + freshTexts,
                    meta.appLabel,
                )
            )
        if (CallerExclusions.matches(excludedCallers(), identityIds)) {
            logSummary(
                "call excluded by caller setting",
                callId,
                "reason=pulse fg=${foreground ?: "?"} mode=$audioMode",
            )
            return true
        }
        if (shouldSample) lastSnapshotSampleAt[callId] = nowMs

        val candidate = if (snapshot != null) {
            CallIdentityResolver.chooseWindowCallerCandidate(freshTexts, meta.appLabel)
        } else {
            null
        }
        if (snapshot != null) {
            callMutex.withLock {
                val current = metaStore.load(callId)
                if (current == null || current.endedAtMs != null || metaStore.isAborted(callId)) {
                    return@withLock
                }
                recordSnapshotLocked(callId, snapshot)
                if (candidate != null && current.withName == null) {
                    val updated = current.copy(withName = candidate, withSource = "call_screen")
                    metaStore.save(updated)
                    notes.updateCallDetails(callId, updated.toDetails())
                }
            }
        }

        if (!fgChanged && !attrChanged) return false
        if (fg != null) lastForeground[callId] = fg

        callMutex.withLock {
            if (metaStore.isAborted(callId)) return@withLock
            val current = metaStore.load(callId) ?: return@withLock
            if (current.endedAtMs != null) return@withLock
            var updated = current
            if (fg != null && fg !in updated.seenPackages) {
                updated = updated.copy(seenPackages = updated.seenPackages + fg)
            }
            if (attrChanged && attr != null) {
                updated = updated.copy(
                    appPackage = attr,
                    appLabel = CallAppCatalog.appLabel(context, attr) ?: updated.appLabel,
                )
                lastAttributed[callId] = attr
            }
            updated = updated.copy(lastSeenAtMs = System.currentTimeMillis())
            metaStore.save(updated)
            if (attrChanged && attr != null) {
                notes.updateCallDetails(callId, updated.toDetails())
                diagnostic("call_app_attributed", callId) {
                    put("appPackage", attr)
                    put("appLabel", updated.appLabel)
                    put("foreground", fg)
                    put("audioMode", audioMode)
                    snapshot?.let { putWindow(it) }
                }
                logSummary("call app attributed", callId, "app=$attr fg=${fg ?: "?"} mode=$audioMode")
            } else {
                diagnostic("call_package_change", callId) {
                    put("foreground", fg)
                    put("attributedPackage", updated.appPackage)
                    put("audioMode", audioMode)
                    snapshot?.let { putWindow(it) }
                }
            }
        }
        return false
    }

    suspend fun onCallEnded(callId: String, lastForegroundPkg: String?, audioMode: Int) {
        if (metaStore.isAborted(callId)) {
            callMutex.withLock { abortCleanupLocked(callId, "ended_aborted") }
            diagnostic("call_end_aborted", callId) { put("audioMode", audioMode) }
            return
        }
        val pre = callMutex.withLock { metaStore.load(callId) }
        val snapshot = pre?.appPackage?.let { snapshotFor(it) }
        val started = pre?.startedAtMs ?: System.currentTimeMillis()
        val ended = System.currentTimeMillis()
        val resolution = withContext(Dispatchers.IO) {
            runCatching { resolver.resolve(started, ended) }.getOrNull()
        }
        callMutex.withLock {
            finishLocked(
                callId = callId,
                startedFallbackMs = started,
                endedAtMs = ended,
                lastForegroundPkg = lastForegroundPkg,
                snapshot = snapshot,
                resolution = resolution,
                audioMode = audioMode,
                event = "call_end",
            )
        }
        if (!metaStore.isAborted(callId) &&
            (resolution?.source == null || resolution?.source == "call_log_number")
        ) {
            scheduleIdentityBackfill(callId, started, ended)
        }
        runCatching { pruneCallAudioNow() }
    }

    // --- retained call audio storage policy ---------------------------------

    suspend fun pruneCallAudioNow() {
        pruneCallAudio(callAudioRetentionDays(), callAudioMaxMb())
    }

    /**
     * Auto-delete call audio older than [retentionDays] (0 = never by age),
     * then enforce the total cap [maxMb] (0 = unlimited) by removing the
     * oldest calls' audio first. The active call's audio is never pruned.
     * Notes and metadata stay; only their audio list is updated.
     */
    suspend fun pruneCallAudio(
        retentionDays: Int,
        maxMb: Int,
        nowMs: Long = System.currentTimeMillis(),
    ) {
        callMutex.withLock {
            val activeId = metaStore.active()?.callId
            val cutoff = if (retentionDays > 0) nowMs - retentionDays * 86_400_000L else Long.MAX_VALUE
            val maxBytes = if (maxMb > 0) maxMb.toLong() * 1024L * 1024L else Long.MAX_VALUE
            val kept = ArrayList<CallMeta>()
            for (meta in metaStore.allMetas()) {
                if (meta.callId == activeId || metaStore.isAborted(meta.callId)) continue
                if (meta.audioFiles.isEmpty()) {
                    // Stale directory for a finished meta that lists no audio.
                    runCatching { audioStore.deleteCall(meta.callId) }
                    continue
                }
                val ended = meta.endedAtMs ?: meta.startedAtMs
                if (retentionDays > 0 && ended < cutoff) {
                    clearCallAudioLocked(meta)
                    continue
                }
                val existing = meta.audioFiles.filter { audioStore.resolve(it)?.isFile == true }
                val bytes = audioStore.totalBytes(existing)
                val cleaned = if (existing.size != meta.audioFiles.size || bytes != meta.audioBytes) {
                    val updated = meta.copy(audioFiles = existing, audioBytes = bytes)
                    metaStore.save(updated)
                    notes.updateCallDetails(meta.callId, updated.toDetails())
                    updated
                } else {
                    meta
                }
                if (cleaned.audioFiles.isNotEmpty()) kept.add(cleaned)
            }
            runCatching { audioStore.pruneOrphans(metaStore.allCallIds()) }
            if (maxBytes != Long.MAX_VALUE) {
                // Oldest call (ended/started) audio goes first.
                for (meta in kept.sortedBy { it.endedAtMs ?: it.startedAtMs }) {
                    if (audioStore.totalBytes() <= maxBytes) break
                    clearCallAudioLocked(meta)
                }
            }
            runCatching { audioStore.pruneOrphans(metaStore.allCallIds()) }
            diagnostic("call_audio_pruned", "storage") {
                put("retentionDays", retentionDays)
                put("maxMb", maxMb)
                put("totalBytes", audioStore.totalBytes())
                put("files", audioStore.totalFileCount())
            }
        }
    }

    /** Delete all retained call audio (notes/meta stay, audio lists are cleared). */
    suspend fun deleteAllCallAudio() {
        callMutex.withLock {
            val metas = metaStore.allMetas()
            runCatching { audioStore.deleteAll() }
            for (meta in metas) {
                if (meta.audioFiles.isNotEmpty() || meta.audioBytes != 0L) {
                    val updated = meta.copy(audioFiles = emptyList(), audioBytes = 0L)
                    metaStore.save(updated)
                    notes.updateCallDetails(meta.callId, updated.toDetails())
                }
            }
            diagnostic("call_audio_cleared", "storage") { put("calls", metas.size) }
        }
    }

    private suspend fun clearCallAudioLocked(meta: CallMeta) {
        runCatching { audioStore.deleteCall(meta.callId) }
        if (meta.audioFiles.isNotEmpty() || meta.audioBytes != 0L) {
            val updated = meta.copy(audioFiles = emptyList(), audioBytes = 0L)
            metaStore.save(updated)
            notes.updateCallDetails(meta.callId, updated.toDetails())
        }
    }

    /**
     * Called at Application startup. If a call was active when the process
     * died: leave it open while the device is still in call mode (CallRecorder
     * adopts the same callId), otherwise finalize its note/metadata now.
     */
    suspend fun reconcileStartup(willResumeRecording: Boolean) {
        val backfills = ArrayList<Triple<String, Long, Long>>()
        // Entire reconciliation runs under callMutex so beginCall can never
        // adopt a meta that is being finalized here.
        callMutex.withLock {
            val now = System.currentTimeMillis()
            val active = metaStore.active()
            val unfinished = metaStore.listUnfinished()
            val am = context.getSystemService(AudioManager::class.java)
            val inCall = am != null && AudioSourceSelector.isCallMode(am.mode)
            val activeMeta = active?.let { marker ->
                unfinished.firstOrNull { it.callId == marker.callId } ?: metaStore.load(marker.callId)
            }
            // Only leave the active marker open when recording can resume and
            // the call was seen very recently; an old marker from a previous
            // call must not swallow a new call after a process restart.
            val keepActiveId: String? = if (inCall && willResumeRecording && activeMeta != null &&
                activeMeta.callId == active?.callId && !metaStore.isAborted(activeMeta.callId) &&
                isFresh(activeMeta, now)
            ) {
                activeMeta.callId
            } else {
                null
            }
            for (meta in unfinished) {
                if (meta.callId == keepActiveId) continue
                if (metaStore.isAborted(meta.callId)) {
                    abortCleanupLocked(meta.callId, "reconcile_aborted")
                    continue
                }
                val ended = now
                val resolution = withContext(Dispatchers.IO) {
                    runCatching { resolver.resolve(meta.startedAtMs, ended) }.getOrNull()
                }
                finishLocked(
                    callId = meta.callId,
                    startedFallbackMs = meta.startedAtMs,
                    endedAtMs = ended,
                    lastForegroundPkg = null,
                    snapshot = null,
                    resolution = resolution,
                    audioMode = meta.modeInitial ?: -1,
                    event = "call_reconciled",
                )
                if (!metaStore.isAborted(meta.callId) &&
                    (resolution?.source == null || resolution?.source == "call_log_number")
                ) {
                    backfills.add(Triple(meta.callId, meta.startedAtMs, ended))
                }
            }
            if (active != null && active.callId != keepActiveId) {
                val remaining = metaStore.load(active.callId)
                if (remaining == null) {
                    metaStore.clearActiveIf(active.callId)
                    if (metaStore.isAborted(active.callId)) {
                        abortCleanupLocked(active.callId, "reconcile_aborted")
                    }
                } else if (remaining.endedAtMs != null || metaStore.isAborted(active.callId)) {
                    if (metaStore.isAborted(active.callId)) {
                        abortCleanupLocked(active.callId, "reconcile_aborted")
                    } else {
                        metaStore.clearActiveIf(active.callId)
                    }
                }
            }
            // Orphan audio directories (for example a crash between retention
            // copy and meta save) are not referenced by any note or meta.
            runCatching {
                val valid = metaStore.allCallIds() + unfinished.map { it.callId }
                audioStore.pruneOrphans(valid)
            }
        }
        for ((callId, startedAtMs, endedAtMs) in backfills) {
            scheduleIdentityBackfill(callId, startedAtMs, endedAtMs)
        }
    }

    /**
     * A call was detected while the accessibility service was disabled.
     * Android silences the microphone in call mode without that exemption, so
     * recording would only produce a silent file and a useless call note.
     */
    suspend fun noteCallSkippedNoAccessibility(foreground: String?, audioMode: Int) {
        diagnostic("call_skipped_no_accessibility", "none") {
            put("foreground", foreground)
            put("audioMode", audioMode)
            put("callExemption", false)
        }
        logSummary("call skipped (accessibility off)", "none", "fg=${foreground ?: "?"} mode=$audioMode")
    }

    /** Manual Transcribe button on a call note (uses retained audio). */
    suspend fun appendManualCallTranscript(callId: String, text: String) {
        val body = text.trim()
        if (callId.isBlank() || body.isEmpty()) return
        callMutex.withLock {
            if (metaStore.isAborted(callId)) return
            val meta = metaStore.load(callId)
            if (meta != null) {
                metaStore.save(meta)
                notes.appendCall(callId, titleFor(meta, meta.startedAtMs), body, segmentId = null, details = meta.toDetails())
            } else {
                // Existing call note keeps its title/date; metadata absent.
                notes.appendCall(callId, "", body, segmentId = null, details = null)
            }
            diagnostic("call_manual_transcript", callId) { put("chars", body.length) }
        }
    }

    /** Record a call that was skipped because its app is on the ignore list. */
    suspend fun noteIgnoredCall(appPackage: String?, foreground: String?, audioMode: Int) {
        diagnostic("call_ignored", appPackage ?: "unknown") {
            put("appPackage", appPackage)
            put("foreground", foreground)
            put("audioMode", audioMode)
            put("ignoredApps", JSONArray(ignoredApps().toList()))
        }
        logSummary("call ignored by app setting", appPackage ?: "unknown", "fg=${foreground ?: "?"} mode=$audioMode")
    }

    /** Record a call that was discarded because its caller is excluded. */
    suspend fun noteExcludedCall(
        callId: String?,
        appPackage: String?,
        foreground: String?,
        audioMode: Int,
        reason: String,
    ) {
        val id = callId ?: appPackage ?: "unknown"
        diagnostic("call_ignored_excluded_caller", id) {
            put("reason", reason)
            put("appPackage", appPackage)
            put("foreground", foreground)
            put("audioMode", audioMode)
        }
        logSummary(
            "call excluded by caller setting",
            id,
            "reason=$reason fg=${foreground ?: "?"} mode=$audioMode",
        )
    }

    /** Record a call that was not recorded because another recording owns the mic. */
    suspend fun noteCallBusy(appPackage: String?, foreground: String?, audioMode: Int) {
        diagnostic("call_busy", appPackage ?: "unknown") {
            put("appPackage", appPackage)
            put("foreground", foreground)
            put("audioMode", audioMode)
        }
        logSummary("call skipped (another recording active)", appPackage ?: "unknown", "fg=${foreground ?: "?"}")
    }

    // --- pending job integration --------------------------------------------

    /**
     * PendingStore calls this once per SOURCE_CALL segment before uploading
     * (covering first upload, retries, manual retry and crash recovery), while
     * the original OGG file still exists. Copy failure leaves transcription
     * running; the failure is recorded in diagnostics.
     */
    suspend fun onCallSegmentRetained(job: AudioJob, source: java.io.File): CallAudioStore.Retained? {
        val callId = job.meetingId ?: job.requestId
        return callMutex.withLock {
            if (metaStore.isAborted(callId)) return null
            val retained = audioStore.retain(callId, job.requestId, job.segmentIndex, source)
            if (retained == null) {
                diagnostic("call_audio_retain_skipped", callId) {
                    put("requestId", job.requestId)
                    put("segmentIndex", job.segmentIndex)
                    put("bytes", source.length())
                    put("reason", if (source.isFile && source.length() > 0) "cap_or_copy_failed" else "empty")
                }
                logSummary("call audio not retained", callId, "seg=${job.segmentIndex} bytes=${source.length()}")
                return null
            }
            val meta = metaStore.load(callId) ?: CallMeta(
                callId = callId,
                startedAtMs = job.createdAtMs,
            )
            val files = if (retained.relativePath in meta.audioFiles) meta.audioFiles
            else meta.audioFiles + retained.relativePath
            val updated = meta.copy(audioFiles = files, audioBytes = audioStore.totalBytes(files))
            metaStore.save(updated)
            val updatedNote = notes.updateCallDetails(callId, updated.toDetails())
            if (!updatedNote && updated.endedAtMs != null && updated.audioFiles.isNotEmpty()) {
                notes.upsertCall(callId, titleFor(updated, job.createdAtMs), text = "", details = updated.toDetails())
            }
            diagnostic("call_segment_retained", callId) {
                put("requestId", job.requestId)
                put("segmentIndex", job.segmentIndex)
                put("bytes", retained.bytes)
                put("path", retained.relativePath)
                put("audioFiles", updated.audioFiles.size)
                put("audioBytes", updated.audioBytes)
            }
            logSummary("call audio retained", callId, "seg=${job.segmentIndex} bytes=${retained.bytes} total=${updated.audioFiles.size}")
            return retained
        }
    }

    /**
     * Single persistence point for call transcripts. Serialized against abort
     * and deduped by segment requestId in NotesStore; calls never target the PC.
     */
    suspend fun persistCallTranscript(job: AudioJob, text: String) {
        val callId = job.meetingId ?: job.requestId
        callMutex.withLock {
            if (metaStore.isAborted(callId)) {
                diagnostic("call_transcript_skipped_aborted", callId) { put("requestId", job.requestId) }
                logSummary("call transcript skipped (aborted)", callId, "seg=${job.segmentIndex}")
                return
            }
            val meta = metaStore.load(callId) ?: CallMeta(
                callId = callId,
                startedAtMs = job.createdAtMs,
            )
            metaStore.save(meta)
            val note = notes.appendCall(
                groupId = callId,
                title = titleFor(meta, job.createdAtMs),
                text = text,
                segmentId = job.requestId,
                details = meta.toDetails(),
            )
            diagnostic("call_transcript", callId) {
                put("requestId", job.requestId)
                put("segmentIndex", job.segmentIndex)
                put("chars", text.length)
                put("noteId", note?.id)
            }
        }
    }

    /**
     * Abort or delete a call completely: persistent tombstone, discard all
     * pending segments, delete retained audio/meta and remove any call note.
     * In-flight uploads that finish later cannot recreate the note.
     */
    suspend fun abortCall(callId: String, reason: String = "user") {
        if (callId.isBlank()) return
        callMutex.withLock {
            abortCleanupLocked(callId, reason)
            diagnostic("call_aborted", callId) { put("reason", reason) }
            logSummary("call aborted", callId, "reason=$reason")
        }
    }

    /**
     * Idempotent full abort cleanup. Caller holds [callMutex]. The durable
     * aborted marker is written first; every step is repeatable so a crash
     * mid-abort is completed by startup reconciliation.
     */
    private suspend fun abortCleanupLocked(callId: String, reason: String) {
        metaStore.markAborted(callId)
        runCatching { pendingStore?.discardMeeting(callId) }
        runCatching { audioStore.deleteCall(callId) }
        runCatching { notes.deleteByCallGroup(callId) }
        runCatching { metaStore.delete(callId) }
        metaStore.clearActiveIf(callId)
        cleanupLocked(callId)
        diagnostic("call_abort_cleanup", callId) { put("reason", reason) }
    }

    suspend fun deleteCallCompletely(callId: String) = abortCall(callId, reason = "deleted")

    /**
     * A pending call segment was deleted by the user in History. Remove its
     * retained copy and metadata entry; uploaded transcript text stays.
     */
    suspend fun forgetCallSegment(job: AudioJob) {
        val callId = job.meetingId ?: job.requestId
        callMutex.withLock {
            // Delete the retained copy even when meta is already gone.
            val removed = audioStore.deleteSegment(callId, job.requestId)
            val meta = metaStore.load(callId) ?: return
            if (removed.isEmpty() && meta.audioFiles.none { it.endsWith("_${job.requestId}.ogg") }) return
            val files = meta.audioFiles.filterNot { rel ->
                removed.any { it == rel } || rel.endsWith("_${job.requestId}.ogg")
            }
            val updated = meta.copy(audioFiles = files, audioBytes = audioStore.totalBytes(files))
            metaStore.save(updated)
            notes.updateCallDetails(callId, updated.toDetails())
        }
    }

    /** All call group ids currently known in notes, for clear-all cleanup. */
    suspend fun deleteAllCallData(callIds: Iterable<String>) {
        for (id in callIds.distinct()) abortCall(id, reason = "cleared")
    }

    // --- internals -----------------------------------------------------------

    private suspend fun finishLocked(
        callId: String,
        startedFallbackMs: Long,
        endedAtMs: Long,
        lastForegroundPkg: String?,
        snapshot: CallWindowSnapshot?,
        resolution: CallerIdentity?,
        audioMode: Int,
        event: String,
    ) {
        if (metaStore.isAborted(callId)) {
            // Complete a previously interrupted abort/delete instead of
            // leaving note/audio/meta behind.
            abortCleanupLocked(callId, if (event == "call_reconciled") "reconcile_aborted" else "ended_aborted")
            return
        }
        val existing = metaStore.load(callId)
        if (existing?.endedAtMs != null) {
            cleanupLocked(callId)
            metaStore.clearActiveIf(callId)
            return
        }
        if (snapshot != null) recordSnapshotLocked(callId, snapshot)
        val texts = snapshots[callId]?.toList().orEmpty()
        val fallbackPkg = existing?.appPackage ?: existing?.seenPackages
            ?.lastOrNull { CallAppCatalog.isLikelyCallApp(context, it, ignoredApps()) }
        val appLabel = existing?.appLabel ?: CallAppCatalog.appLabel(context, fallbackPkg)
            ?: CallAppCatalog.appLabel(context, lastForegroundPkg)
        val windowCandidate = CallIdentityResolver.chooseWindowCallerCandidate(texts, appLabel)
        val persistedScreen = existing
            ?.takeIf { it.withSource == "call_screen" }
            ?.withName
            ?.takeIf { it.isNotBlank() }
        val callScreen = windowCandidate ?: persistedScreen
        val resolvedWith = resolution?.withName
        val resolutionSource = resolution?.source
        val finalWith = when {
            resolvedWith == null -> callScreen
            resolutionSource == "call_log_number" -> callScreen ?: resolvedWith
            else -> resolvedWith ?: callScreen
        }
        val finalSource = when {
            resolutionSource == "contact" || resolutionSource == "call_log_name" -> resolutionSource
            callScreen != null -> "call_screen"
            else -> resolutionSource ?: existing?.withSource
        }
        val finalNumber = resolution?.number ?: existing?.number

        val exclusionIds = CallerExclusions
            .identitiesFromCall(existing?.number, existing?.withName)
            .plus(CallerExclusions.identitiesFromCall(resolution?.number, resolution?.withName))
            .plus(CallerExclusions.identitiesFromCall(finalNumber, finalWith))
            .plus(CallerExclusions.identitiesFromWindowTexts(texts, appLabel))
        if (CallerExclusions.matches(excludedCallers(), exclusionIds)) {
            abortCleanupLocked(callId, "excluded_caller")
            diagnostic("call_ignored_excluded_caller", callId) {
                put("reason", event)
                put("appPackage", existing?.appPackage ?: fallbackPkg)
                put("appLabel", appLabel)
                put("audioMode", audioMode)
            }
            logSummary("call excluded by caller setting", callId, "reason=$event")
            return
        }

        val seen = (existing?.seenPackages.orEmpty() + listOfNotNull(lastForegroundPkg?.takeIf { it.isNotBlank() })).distinct()
        val meta = (existing ?: CallMeta(callId, startedFallbackMs)).copy(
            startedAtMs = existing?.startedAtMs ?: startedFallbackMs,
            endedAtMs = endedAtMs,
            appPackage = fallbackPkg,
            appLabel = appLabel,
            withName = finalWith,
            number = finalNumber,
            withSource = finalSource,
            seenPackages = seen,
        )
        metaStore.save(meta)
        metaStore.clearActiveIf(callId)
        // Update an existing call note (transcripts arrived). A call with no
        // transcript and no retained audio (for example a start that failed or
        // an empty interrupted call) must not create an empty placeholder note.
        val updatedNote = notes.updateCallDetails(callId, meta.toDetails())
        if (!updatedNote && meta.audioFiles.isNotEmpty()) {
            notes.upsertCall(callId, titleFor(meta, startedFallbackMs), text = "", details = meta.toDetails())
        }
        diagnostic(event, callId) {
            put("endedAtMs", endedAtMs)
            put("durationMs", (endedAtMs - meta.startedAtMs).coerceAtLeast(0L))
            put("audioMode", audioMode)
            put("appPackage", meta.appPackage)
            put("appLabel", meta.appLabel)
            put("withName", meta.withName)
            put("number", meta.number)
            put("withSource", meta.withSource)
            put("windowCandidate", windowCandidate)
            put("windowTexts", JSONArray(texts))
            put("seenPackages", JSONArray(meta.seenPackages))
            put("audioFiles", JSONArray(meta.audioFiles))
            put("audioBytes", meta.audioBytes)
            put("callLogPermission", resolver.hasCallLogPermission())
            put("contactsPermission", resolver.hasContactsPermission())
            if (resolution != null) {
                val rows = JSONArray()
                resolution.callLogRows.forEach { row ->
                    rows.put(JSONObject().apply {
                        put("dateMs", row.dateMs)
                        put("number", row.number)
                        put("cachedName", row.cachedName)
                        put("durationSec", row.durationSec)
                        put("type", row.type)
                    })
                }
                put("callLogRows", rows)
            }
        }
        logSummary(
            "call session ended",
            callId,
            "dur=${((endedAtMs - meta.startedAtMs).coerceAtLeast(0L)) / 1000}s app=${meta.appPackage ?: "?"} withSource=${meta.withSource ?: "none"} audio=${meta.audioFiles.size} bytes=${meta.audioBytes}",
        )
        cleanupLocked(callId)
    }

    /**
     * CallLog rows are often inserted up to two minutes after a call ends, so
     * a call with no CallLog result yet is retried and backfilled into
     * meta/note. Only runs when READ_CALL_LOG is granted.
     */
    private fun scheduleIdentityBackfill(callId: String, startedAtMs: Long, endedAtMs: Long) {
        if (metaStore.isAborted(callId) || !resolver.hasCallLogPermission()) return
        scope.launch {
            for (delayMs in listOf(4_000L, 12_000L, 30_000L, 60_000L, 120_000L)) {
                delay(delayMs)
                if (metaStore.isAborted(callId)) return@launch
                val res = withContext(Dispatchers.IO) {
                    runCatching { resolver.resolve(startedAtMs, endedAtMs) }.getOrNull()
                } ?: continue
                val stop = callMutex.withLock {
                    if (metaStore.isAborted(callId)) return@withLock true
                    val meta = metaStore.load(callId) ?: return@withLock true
                    if (meta.endedAtMs == null) return@withLock true
                    val ids = CallerExclusions.identitiesFromCall(meta.number, meta.withName)
                        .plus(CallerExclusions.identitiesFromCall(res.number, res.withName))
                    if (CallerExclusions.matches(excludedCallers(), ids)) {
                        abortCleanupLocked(callId, "excluded_caller")
                        diagnostic("call_ignored_excluded_caller", callId) {
                            put("reason", "backfill")
                            put("appPackage", meta.appPackage)
                            put("audioMode", meta.modeInitial)
                        }
                        logSummary("call excluded by caller setting", callId, "reason=backfill")
                        return@withLock true
                    }
                    val currentStrong = meta.withSource == "contact" || meta.withSource == "call_log_name"
                    val resStrong = res.source == "contact" || res.source == "call_log_name"
                    val newNumber = !res.number.isNullOrBlank() && meta.number.isNullOrBlank()
                    val newName = resStrong && !currentStrong
                    if (!newNumber && !newName) return@withLock false
                    val updated = meta.copy(
                        withName = if (newName) res.withName ?: meta.withName else meta.withName,
                        number = if (newNumber) res.number else meta.number,
                        withSource = when {
                            newName -> res.source
                            newNumber -> meta.withSource ?: "call_log_number"
                            else -> meta.withSource
                        },
                    )
                    metaStore.save(updated)
                    notes.updateCallDetails(callId, updated.toDetails())
                    diagnostic("call_identity_backfill", callId) {
                        put("withName", updated.withName)
                        put("number", updated.number)
                        put("withSource", updated.withSource)
                    }
                    logSummary("call identity backfilled", callId, "source=${updated.withSource}")
                    newName
                }
                if (stop) return@launch
            }
        }
    }

    private suspend fun recordSnapshotLocked(callId: String, snapshot: CallWindowSnapshot) {
        val list = snapshots.getOrPut(callId) { mutableListOf() }
        snapshot.texts.forEach { text ->
            if (list.size < 24 && text !in list) list.add(text.take(64))
        }
    }

    private suspend fun snapshotFor(expectedPackage: String): CallWindowSnapshot? {
        if (!CallMicAccess.isEnabled(context)) return null
        return runCatching {
            withContext(Dispatchers.Main) {
                CallMicrophoneAccessibilityService.snapshotActiveWindow(expectedPackage)
            }
        }.getOrNull()
    }

    private fun cleanupLocked(callId: String) {
        snapshots.remove(callId)
        lastForeground.remove(callId)
        lastAttributed.remove(callId)
        lastSnapshotSampleAt.remove(callId)
    }

    private fun titleFor(meta: CallMeta, fallbackMs: Long): String {
        val whenMs = meta.startedAtMs.takeIf { it > 0L } ?: fallbackMs
        val stamp = DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT).format(Date(whenMs))
        return context.getString(R.string.notes_call_title, stamp)
    }

    private fun CallMeta.toDetails(): CallNoteDetails = CallNoteDetails(
        startedAtMs = startedAtMs,
        endedAtMs = endedAtMs,
        withName = withName,
        appLabel = appLabel,
        audioFiles = audioFiles,
    )

    private fun diagnostic(event: String, callId: String, block: JSONObject.() -> Unit) {
        diagnostics.append(event) {
            put("callId", callId)
            block()
        }
    }

    private fun JSONObject.putWindow(snapshot: CallWindowSnapshot) {
        put("windowPackage", snapshot.packageName)
        put("windowTexts", JSONArray(snapshot.texts))
    }

    private fun logSummary(message: String, callId: String, detail: String) {
        debugLog?.log(DebugLog.Tag.RECORDER, message, "call=${callId.take(8)} $detail")
    }
}
