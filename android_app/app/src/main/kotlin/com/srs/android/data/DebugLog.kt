package com.srs.android.data

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import java.text.DateFormat
import java.util.Date
import java.util.concurrent.atomic.AtomicLong

/**
 * Lightweight in-memory ring buffer of debug events surfaced in the
 * Diagnostics panel so the user can see exactly what happened when (which
 * is critical for diagnosing transcription / pairing failures on a phone
 * without access to logcat).
 *
 * Bounded to [CAP] entries; oldest roll off first. Not persisted across
 * cold starts by design - debug info only needs to outlive the activity
 * session, not the device reboot.
 *
 * Both the Activity and the IME write to the single instance exposed via
 * [SrsApplication.debugLog] so events from either path converge.
 */
class DebugLog {
    @JvmInline value class Tag private constructor(val s: String) {
        companion object {
            val COPY = Tag("COPY")
            val ASR = Tag("ASR")
            val PAIR = Tag("PAIR")
            val HEALTH = Tag("HEALTH")
            val RECORDER = Tag("REC")
            val ERROR = Tag("ERR")
            val APP = Tag("APP")
        }
    }

    data class Entry(
        /**
         * Monotonic id (never reused, never reset by [clear]). Consumers that
         * tail the ring buffer (LogShipper) must compare sequence numbers, not
         * list indices: once the buffer is full, old entries roll off and an
         * index-based cursor stops seeing new entries forever.
         */
        val seq: Long = 0L,
        val timestampMs: Long,
        val tag: Tag,
        val message: String,
        val detail: String? = null,
    )

    private val nextSeq = AtomicLong(0L)
    private val _events = MutableStateFlow<List<Entry>>(emptyList())
    val events: StateFlow<List<Entry>> = _events.asStateFlow()

    fun log(tag: Tag, message: String, detail: String? = null) {
        val entry = Entry(nextSeq.incrementAndGet(), System.currentTimeMillis(), tag, message, detail)
        _events.update { (it + entry).takeLast(CAP) }
    }

    /** Convenience: log an exception with its stacktrace root cause. */
    fun logError(message: String, throwable: Throwable? = null) {
        val rootMsg = throwable?.let { t ->
            var cur: Throwable = t
            while (cur.cause != null && cur.cause !== cur) cur = cur.cause!!
            " - ${cur.javaClass.simpleName}: ${cur.message}"
        } ?: ""
        log(Tag.ERROR, message, detail = rootMsg.takeIf { it.isNotBlank() })
    }

    fun clear() { _events.value = emptyList() }

    /** Render the entire log as one copyable text block, newest last. */
    fun toClipboardText(): String {
        val df = DateFormat.getTimeInstance(DateFormat.DEFAULT)
        return _events.value.joinToString("\n") { e ->
            val time = df.format(Date(e.timestampMs))
            val detail = e.detail?.let { " $it" } ?: ""
            "[$time ${e.tag.s}] ${e.message}$detail"
        }
    }

    companion object { private const val CAP = 200 }
}
