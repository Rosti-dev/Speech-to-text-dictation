package com.srs.android.data

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.flow.launchIn
import kotlinx.coroutines.flow.onEach
import kotlinx.coroutines.launch
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.min

/**
 * Watches the shared [DebugLog] and ships new entries to the host's
 * `POST /client/logs` endpoint.
 *
 * Responsibilities:
 *  - Send ONE log line per HTTP call (the host writes exactly one jsonl line
 *    per request). Up to [BATCH_MAX] lines are attempted per flush tick; any
 *    unsent lines remain queued for the next tick.
 *  - POST a multipart payload with the standard fields plus an optional
 *    `metrics` string (a single JSON object) that the host writes to a
 *    separate quality-report file.
 *  - Exponential backoff capped at [MAX_BACKOFF_MS] on failure.
 *  - Auto-pause when the user has `sendLogsToHost` off (it checks the setting
 *    periodically so toggling in Settings takes effect without a restart).
 *  - Stay alive for the whole process; created once on [SrsApplication].
 *
 * The shipper is safe to start/stop; [shutdown] cancels everything.
 */
class LogShipper(
    private val api: SrsApi,
    private val settings: SettingsStore,
    private val debugLog: DebugLog,
    private val deviceId: () -> String,
    private val deviceName: () -> String,
    private val appVersion: () -> String,
    private val token: () -> String,
    private val host: () -> String,
    private val port: () -> Int,
    ) {
    data class LogShipperStatus(
        val lastSentAtMs: Long = 0L,
        val queueDepth: Int = 0,
        val lastError: String? = null,
        val paused: Boolean = false,
        val enabled: Boolean = false,
    )

    private val supervisor = SupervisorJob()
    private val scope = CoroutineScope(Dispatchers.IO + supervisor)

    private val _status = MutableStateFlow(LogShipperStatus())
    val status: StateFlow<LogShipperStatus> = _status.asStateFlow()

    private val queue = ArrayDeque<DebugLog.Entry>()
    private val pendingMetrics = ArrayDeque<String>()
    /** How many DebugLog entries we've already pulled into [queue]. */
    private var consumedCount = 0
    private var flushJob: Job? = null
    private var settingsJob: Job? = null
    private var backoffMs = MIN_BACKOFF_MS
    private var running = false
    /** Prevents overlapping flush coroutines from taking the same queue items. */
    private val flushing = AtomicBoolean(false)

    companion object {
        private const val BATCH_MAX = 20
        private const val FLUSH_INTERVAL_MS = 5_000L
        private const val IDLE_INTERVAL_MS = 15_000L
        private const val MIN_BACKOFF_MS = 1_000L
        private const val MAX_BACKOFF_MS = 60_000L
    }

    /** Enqueue a quality-report metrics string (one JSON object per line). */
    fun enqueueQuality(metricsJson: String) {
        synchronized(pendingMetrics) { pendingMetrics.addLast(metricsJson) }
    }

    fun start() {
        if (running) return
        running = true
        // Watch the debug log for new entries. The StateFlow replays the whole
        // list on each emission, so we track how many entries we've already
        // pulled into the queue with `consumedCount` and only enqueue the
        // tail. `queue` then holds only pending (unsent) entries.
        flushJob = debugLog.events
            .onEach { entries ->
                synchronized(queue) {
                    val fresh = entries.drop(consumedCount)
                    fresh.forEach { queue.addLast(it) }
                    consumedCount += fresh.size
                    _status.value = _status.value.copy(queueDepth = queue.size)
                }
            }
            .launchIn(scope)

        // Periodic flush loop (batches + backoff) and settings check.
        settingsJob = scope.launch {
            while (true) {
                val enabled = settings.sendingLogs.value
                _status.value = _status.value.copy(enabled = enabled)
                if (enabled) {
                    tryFlush()
                } else {
                    _status.value = _status.value.copy(paused = true)
                }
                // Only poll every 5 s while there is work; otherwise idle at a
                // much lower rate to avoid needless background wakeups.
                val hasWork = synchronized(queue) { queue.isNotEmpty() } ||
                    synchronized(pendingMetrics) { pendingMetrics.isNotEmpty() }
                delay(if (enabled && hasWork) FLUSH_INTERVAL_MS else IDLE_INTERVAL_MS)
            }
        }
    }

    private fun tryFlush() {
        if (!flushing.compareAndSet(false, true)) return
        val tok = token()
        if (tok.isBlank()) {
            // No token yet - keep buffered, but don't hammer.
            _status.value = _status.value.copy(
                lastError = "no paired token; logs buffered",
                paused = true,
            )
            flushing.set(false)
            return
        }
        // Send ONE entry per HTTP call. We cap how many we attempt per tick,
        // but each queued line is its own request so the host writes a jsonl
        // line for every entry (and a quality.jsonl line when a metric rides
        // along). A pending quality metric is attached to the next entry sent.
        val pending = synchronized(queue) { queue.take(BATCH_MAX).toList() }
        if (pending.isEmpty()) {
            backoffMs = MIN_BACKOFF_MS
            flushing.set(false)
            return
        }
        scope.launch {
            try {
                var sent = 0
                for (entry in pending) {
                    val metricsJson: String? = synchronized(pendingMetrics) {
                        pendingMetrics.removeFirstOrNull()
                    }
                    val logEntry = SrsApi.ClientLogEntry(
                        level = mapLevel(entry.tag),
                        message = entry.message,
                        detail = entry.detail,
                        receivedAt = entry.timestampMs / 1000.0,
                    )
                    try {
                        api.sendLogs(
                            token = tok,
                            deviceId = deviceId(),
                            deviceName = deviceName(),
                            appVersion = appVersion(),
                            host = host(),
                            port = port(),
                            entry = logEntry,
                            metrics = metricsJson,
                        )
                        synchronized(queue) { queue.removeFirstOrNull() }
                        sent++
                        backoffMs = MIN_BACKOFF_MS
                    } catch (e: SrsApi.HttpException) {
                        recordError("HTTP ${e.code}")
                        delay(backoffMs)
                        backoffMs = min(backoffMs * 2, MAX_BACKOFF_MS)
                        break
                    } catch (e: Exception) {
                        if (e is kotlinx.coroutines.CancellationException) throw e
                        recordError(e.message ?: e.javaClass.simpleName)
                        delay(backoffMs)
                        backoffMs = min(backoffMs * 2, MAX_BACKOFF_MS)
                        break
                    }
                }
                synchronized(queue) {
                    _status.value = _status.value.copy(
                        queueDepth = queue.size,
                        lastSentAtMs = if (sent > 0) System.currentTimeMillis() else _status.value.lastSentAtMs,
                        lastError = if (sent > 0) null else _status.value.lastError,
                        paused = false,
                    )
                }
            } finally {
                flushing.set(false)
            }
        }
    }

    private fun recordError(msg: String) {
        synchronized(queue) {
            _status.value = _status.value.copy(
                lastError = msg,
                queueDepth = queue.size,
                paused = false,
            )
        }
    }

    private fun mapLevel(tag: DebugLog.Tag): String = when (tag) {
        DebugLog.Tag.ERROR -> "ERROR"
        DebugLog.Tag.ASR -> "ASR"
        DebugLog.Tag.COPY -> "COPY"
        DebugLog.Tag.HEALTH -> "HEALTH"
        DebugLog.Tag.PAIR -> "PAIR"
        DebugLog.Tag.RECORDER -> "REC"
        DebugLog.Tag.APP -> "APP"
        else -> "INFO"
    }

    fun shutdown() {
        running = false
        flushJob?.cancel()
        settingsJob?.cancel()
        flushJob = null
        settingsJob = null
        supervisor.cancelChildren()
    }
}
