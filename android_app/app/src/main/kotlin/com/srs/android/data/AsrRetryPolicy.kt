package com.srs.android.data

import java.io.IOException
import kotlin.random.Random

/** Shared by preview, final, import, manual retry and automatic recovery. */
object AsrRetryPolicy {
    const val MAX_ATTEMPTS = 3
    const val MAX_FOREGROUND_WAIT_MS = 30_000L

    fun retryable(error: Exception): Boolean = when (error) {
        is SrsApi.HttpException -> error.retryable
        is SrsApi.InvalidAsrResponse -> false
        is IOException -> true
        else -> false
    }

    fun delayMillis(error: Exception, attempt: Int, nowMs: Long, jitterMs: Long = Random.nextLong(250, 751)): Long {
        val backoff = (1_000L shl (attempt - 1).coerceIn(0, 8)).coerceAtMost(600_000L)
        val server = (error as? SrsApi.HttpException)?.retryAfterMillis(nowMs) ?: 0L
        return maxOf(backoff, server).let { if (it > Long.MAX_VALUE - jitterMs) it else it + jitterMs }
    }

    fun message(error: Exception): String = when (error) {
        is SrsApi.HttpException -> when {
            error.code == 401 || error.code == 403 -> "Authentication failed - check pairing; audio retained"
            error.reason == "asr_pending" -> "Host is still processing - saved for retry"
            error.reason == "queue_full" || error.code == 429 -> "Host queue is busy - saved for retry"
            error.reason == "host_stopping" -> "Host is stopping - saved for retry"
            error.reason == "model_not_ready" -> "Host model is not ready - saved for retry"
            error.retryable -> "Host temporarily unavailable - saved for retry"
            else -> "Host rejected audio (HTTP ${error.code}) - retained for manual retry"
        }
        else -> error.message ?: "Upload failed - audio retained"
    }
}
