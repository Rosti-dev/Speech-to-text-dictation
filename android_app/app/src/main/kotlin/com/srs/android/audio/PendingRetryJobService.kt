package com.srs.android.audio

import android.app.job.JobParameters
import android.app.job.JobService
import com.srs.android.SrsApplication
import com.srs.android.data.DebugLog
import com.srs.android.data.PendingRetryScheduler
import com.srs.android.data.PendingStore
import com.srs.android.data.PendingSweepPolicy
import com.srs.android.ime.VoiceInputIMEService
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Background parked-dictation retry. Runs only when no live owner (IME or a
 * visible Activity) is active so it never steals a session the keyboard would
 * insert into the field, then retries short-timeout recordings and notifies
 * the user. Long-timeout import/meeting/call jobs are left to the app.
 */
class PendingRetryJobService : JobService() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    override fun onStartJob(params: JobParameters): Boolean {
        running = true
        scope.launch {
            val next: Long? = try {
                runOnce()
            } catch (e: CancellationException) {
                // System stopped the job (onStopJob returned true): it owns
                // any rerun; do not reschedule from here.
                throw e
            } catch (e: Throwable) {
                val app = runCatching { SrsApplication.instance }.getOrNull()
                runCatching { app?.debugLog?.logError("pending retry job failed", e) }
                if (runCatching { app?.pending?.hasAnyPendingWork() == true }.getOrDefault(false)) {
                    30_000L
                } else {
                    null
                }
            } finally {
                runCatching { jobFinished(params, false) }
                // No longer running: a park arriving from now on may arm the
                // job again through scheduleIfIdle.
                running = false
            }
            // Reschedule only AFTER jobFinished so the new job is not replaced
            // while this instance is still marked running.
            if (next != null) {
                runCatching { SrsApplication.instance }.getOrNull()?.let {
                    PendingRetryScheduler.schedule(it, next)
                }
            }
        }
        return true
    }

    override fun onStopJob(params: JobParameters): Boolean {
        // Match UpdateCheckJobService: cancel the running work but keep the
        // scope usable if the system reuses this instance for a later job.
        running = false
        scope.coroutineContext.cancelChildren()
        return true
    }

    override fun onDestroy() {
        running = false
        scope.cancel()
        super.onDestroy()
    }

    /**
     * One retry pass. Returns the delay in ms after which the job should run
     * again, or null when nothing is left to do (or a live owner is active).
     */
    private suspend fun runOnce(): Long? {
        val app = SrsApplication.instance
        val log = app.debugLog
        if (VoiceInputIMEService.isAlive() || app.hasVisibleActivity) {
            // One-shot yield: the live pipeline owns recovery while the IME
            // or an Activity is alive; do not re-arm every few seconds.
            log.log(DebugLog.Tag.APP, "pending retry job skipped (live owner)",
                "ime=${VoiceInputIMEService.isAlive()} visible=${app.hasVisibleActivity}")
            return null
        }
        // Cold start: wait briefly for DataStore to expose the host address.
        withTimeoutOrNull(2_000L) { app.settings.host.first { it.isNotBlank() } }
        val route = app.settings.jobTarget()
        val token = app.settings.loadToken()
        val paired = PendingSweepPolicy.isPaired(token, route)
        // Persisted grant from disk; the StateFlow placeholder starts false.
        val allowHost = runCatching { app.settings.loadRemoteOutputGranted() }.getOrDefault(false)
        var retainedRetryAtMs: Long? = null

        // 1. Stored responses: local persistence only. Never gated on pairing,
        //    host readiness or PC output; all sources including long ones.
        val stored = app.pending.list().filter {
            it.job.response != null && it.job.state != "complete" && it.job.state != "discarded"
        }
        for (item in stored) {
            val outcome = app.pending.process(
                item, app.api, token, route, allowHost,
                persist = { job, text -> app.persistJobTranscript(job, text) },
            )
            when (outcome) {
                is PendingStore.Outcome.Completed -> {
                    log.log(DebugLog.Tag.ASR, "pending retry job completed stored response",
                        "id=${item.requestId} dest=${item.destination} len=${outcome.response.text.length}")
                    // Only phone dictation reads as "Saved to History"; notes
                    // and PC output must not show that copy.
                    if (outcome.response.text.isNotBlank() && item.destination == "phone") {
                        TranscriptNotifier.showTranscriptReady(app, outcome.response.text)
                    }
                }
                PendingStore.Outcome.AlreadyCompleted -> Unit
                PendingStore.Outcome.HostNotAllowed -> Unit
                PendingStore.Outcome.Busy -> {
                    log.log(DebugLog.Tag.APP, "pending retry job busy on stored response", "wait_ms=5000")
                    return 5_000L
                }
                is PendingStore.Outcome.Retained -> {
                    log.log(DebugLog.Tag.APP, "pending retry job stored retained",
                        "id=${item.requestId} retry_at=${outcome.retryAtMs}")
                    if (outcome.retryAtMs > 0) retainedRetryAtMs = outcome.retryAtMs
                    continue
                }
            }
        }
        if (!paired) {
            log.log(DebugLog.Tag.APP, "pending retry job skipped (unpaired)",
                "identity=${route.hostIdentity.take(8)} token=${token.isNotBlank()}")
            // A stored response that failed local persistence still needs a
            // retry even though uploads must wait for a new pairing.
            val storedLeft = runCatching {
                app.pending.list().any {
                    it.job.response != null && it.job.state != "complete" && it.job.state != "discarded"
                }
            }.getOrDefault(false)
            return if (storedLeft) 60_000L else null
        }
        log.log(DebugLog.Tag.APP, "pending retry job run", "host=${route.host.take(32)} identity=${route.hostIdentity.take(8)}")

        // 2. Short-timeout recordings only: import/meeting/call jobs can
        //    outlive the JobScheduler window and are left to the app.
        for (item in app.pending.list()) {
            val now = System.currentTimeMillis()
            if (!PendingSweepPolicy.shouldAttempt(item.job, route, allowHost,
                    paired = true, includeLong = false, now = now)) {
                log.log(DebugLog.Tag.APP, "pending retry job skip",
                    "id=${item.requestId} next_in_ms=${item.job.nextAttemptAtMs - now} auto=${item.job.automaticRetry}")
                continue
            }
            val outcome = app.pending.process(
                item, app.api, token, route, allowHost,
                persist = { job, text -> app.persistJobTranscript(job, text) },
            )
            when (outcome) {
                is PendingStore.Outcome.Completed -> {
                    log.log(DebugLog.Tag.ASR, "pending retry job completed",
                        "id=${item.requestId} dest=${item.destination} len=${outcome.response.text.length}")
                    if (outcome.response.text.isNotBlank() && item.destination == "phone") {
                        TranscriptNotifier.showTranscriptReady(app, outcome.response.text)
                    }
                }
                PendingStore.Outcome.AlreadyCompleted -> Unit
                PendingStore.Outcome.HostNotAllowed -> Unit
                PendingStore.Outcome.Busy -> {
                    log.log(DebugLog.Tag.APP, "pending retry job busy", "wait_ms=5000")
                    return 5_000L
                }
                is PendingStore.Outcome.Retained -> {
                    log.log(DebugLog.Tag.APP, "pending retry job retained",
                        "id=${item.requestId} retry_at=${outcome.retryAtMs}")
                    if (outcome.retryAtMs > 0) retainedRetryAtMs = outcome.retryAtMs
                    // Keep going: another job may still succeed this pass.
                    continue
                }
            }
        }
        val afterNow = System.currentTimeMillis()
        // Stored responses that failed local persistence also keep the job
        // alive; uploadable work must still match the route and PC gate.
        val remaining = app.pending.list().filter {
            it.job.response != null ||
                PendingSweepPolicy.isEligible(it.job, route, allowHost, includeLong = false)
        }
        if (remaining.isEmpty()) {
            log.log(DebugLog.Tag.APP, "pending retry job finished", "remaining=0")
            return null
        }
        val nextDue = PendingSweepPolicy.nextDueAt(
            remaining.map { it.job }, route, allowHost, includeLong = false, now = afterNow
        ) ?: retainedRetryAtMs?.takeIf { it > afterNow }
        val delayMs = nextDue?.let { (it - afterNow).coerceIn(5_000L, 60_000L) } ?: 60_000L
        log.log(DebugLog.Tag.APP, "pending retry job rescheduled",
            "remaining=${remaining.size} delay_ms=$delayMs")
        return delayMs
    }

    companion object {
        /** True from onStartJob until onDestroy: the job owns the queue. */
        @Volatile var running = false
            internal set
    }
}
