package com.srs.android.data

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.CancellationException

/**
 * Background /health poller.
 *
 * Polls the host's /health endpoint at a coarse interval by default and a
 * faster one while [boost] is active (the UI calls boost() while recording
 * to surface drops more quickly).
 *
 * The poller is intentionally cheap: a single coroutine, exponential backoff
 * after failures, and a single StateFlow consumer (no fan-out). /health is
 * public per docs/api.md so no token is required.
 */
class HealthMonitor(
    private val api: SrsApi,
    private val token: () -> String,
    private val host: () -> String,
    private val port: () -> Int,
) {
    sealed interface Status {
        data object Idle : Status
        data class Ok(
            val model: String?,
            val loaded: Boolean,
            val available: List<String>,
            val ready: Boolean = loaded,
            val phase: String? = null,
            val degraded: Boolean = false,
            val busy: Boolean = false,
            val addresses: List<String> = emptyList(),
            /**
             * Host's answer to "may I paste on the PC"; per-device on new
             * hosts. Fail closed: only an explicit host true grants it.
             */
            val remoteOutputAllowed: Boolean = false,
        ) : Status {
            val label: String get() = when {
                phase == "stopping" || phase == "unloading" -> "STOPPING"
                degraded -> "DEGRADED"
                !ready -> "WARMING UP"
                busy -> "BUSY"
                else -> "READY"
            }
        }
        data class Http(val code: Int) : Status
        data class Unauthorized(val code: Int) : Status
        data class Unreachable(val message: String) : Status
        /** Pinned host certificate/identity mismatch or expired cert. */
        data class IdentityProblem(val message: String) : Status
    }

    private val supervisor = SupervisorJob()
    private val scope = CoroutineScope(Dispatchers.IO + supervisor)
    private var job: Job? = null
    @Volatile private var boosted = false
    /** Wakes a sleeping probe loop early (boost turned on). */
    private val wake = Channel<Unit>(Channel.CONFLATED)

    /** Serializes probes so a manual [checkNow] never races the poll loop. */
    private val probeLock = Mutex()

    private val _status = MutableStateFlow<Status>(Status.Idle)
    val status: StateFlow<Status> = _status.asStateFlow()

    fun start() {
        if (job != null) return
        job = scope.launch {
            var failures = 0
            while (true) {
                val s = runProbe()
                failures = if (s is Status.Ok) 0 else failures + 1
                // Exponential backoff; while boosted (keyboard open) failures
                // stay capped at 3s so a returning host is noticed quickly.
                // A conflated wake signal cuts the wait short when boost()
                // turns on, so a sleeping loop does not miss a recovery.
                val base = if (boosted) 3_000L else 10_000L
                val backoff = if (failures == 0) base else (base shl failures.coerceAtMost(3))
                val cap = if (boosted) 3_000L else 30_000L
                withTimeoutOrNull(minOf(backoff, cap)) { wake.receive() }
            }
        }
    }

    /**
     * Probe /health right now and publish the result. Fire-and-forget: used by
     * the IME when the keyboard becomes visible (so the status dot shows whether
     * dictation would actually work) and when the dot is tapped.
     */
    fun checkNow() {
        scope.launch { runProbe() }
    }

    /** One probe, serialized with any in-flight loop probe. */
    private suspend fun runProbe(): Status = probeLock.withLock {
        val s = when (val r = tryPoll()) {
            is Try.Ok -> r.status
            is Try.Http -> Status.Http(r.code)
            is Try.Unauthorized -> Status.Unauthorized(r.code)
            is Try.Unreachable -> Status.Unreachable(r.message)
            is Try.IdentityProblem -> Status.IdentityProblem(r.message)
            is Try.Empty -> Status.Idle
        }
        _status.value = s
        s
    }

    /**
     * Speed up polling while the user is actively recording. Turning the
     * boost on also wakes a sleeping probe loop so the next probe runs now.
     */
    fun boost(enabled: Boolean) {
        boosted = enabled
        if (enabled) wake.trySend(Unit)
    }

    fun stop() {
        job?.cancel(); job = null
        _status.value = Status.Idle
    }

    fun shutdown() {
        stop()
        supervisor.cancelChildren()
    }

    private sealed interface Try {
        data class Ok(val status: Status.Ok) : Try
        data object Empty : Try
        data class Http(val code: Int) : Try
        data class Unauthorized(val code: Int) : Try
        data class Unreachable(val message: String) : Try
        data class IdentityProblem(val message: String) : Try
    }

    private suspend fun tryPoll(): Try {
        val h = host().takeIf { it.isNotBlank() } ?: return Try.Empty
        val p = port().let { if (it > 0) it else 9000 }
        val tok = token()
        val r = try {
            if (tok.isBlank()) api.health(h, p) else api.health(tok, h, p)
        } catch (e: CancellationException) {
            throw e
        } catch (e: HostIdentityException) {
            // Pinned certificate changed/expired or the stored pin is missing:
            // fail closed as an identity problem, not a transient network drop.
            return Try.IdentityProblem(
                e.message ?: "Host identity changed. Forget the host and pair again."
            )
        } catch (e: SrsApi.HttpException) {
            // health() now throws on non-2xx; a 401 means the token is
            // expired/revoked (auth problem), anything else is a transient
            // server error. Keep them distinct from a pure network drop.
            return if (e.code == 401 || e.code == 403) Try.Unauthorized(e.code) else Try.Http(e.code)
        } catch (e: Exception) {
            return Try.Unreachable(e.message ?: "no response")
        }
        return Try.Ok(Status.Ok(r.model, r.model_loaded, r.available_models,
            ready = r.ready && (r.queue?.accepting ?: true), phase = r.inference?.phase,
            degraded = r.inference?.degraded ?: false,
            busy = (r.queue?.active ?: 0) > 0, addresses = r.addresses,
            remoteOutputAllowed = r.remote_output_allowed == true))
    }
}
