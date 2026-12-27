package com.srs.android.data

import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale

/** Folder under Documents/VoxNote and source category for an external copy. */
enum class CopyKind(val folder: String) {
    TRANSCRIPT("Transcripts"),
    NOTE("Notes"),
    CALL("Calls"),
}

/**
 * One text file mirrored into Documents/VoxNote. [key] identifies the source
 * row (for example `t:42` for a transcript or `n:7` for a note/call note) and
 * is the only thing the copy index stores.
 */
data class CopyItem(
    val key: String,
    val kind: CopyKind,
    val fileName: String,
    val text: String,
    val updatedAtMs: Long,
)

/**
 * Pure file-name and text builders for the public Documents/VoxNote copies.
 * No Android APIs here so the format is covered by plain JVM unit tests.
 */
object ExternalCopyText {

    private val DISPLAY_STAMP = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm", Locale.US)
    private val FILE_STAMP = DateTimeFormatter.ofPattern("yyyy-MM-dd HHmm", Locale.US)

    fun transcriptKey(id: Long): String = "t:$id"
    fun noteKey(id: Long): String = "n:$id"

    /** File-name safe form: anything outside `[A-Za-z0-9 ._-]` becomes `_`. */
    fun sanitizeName(raw: String): String = buildString(raw.length) {
        for (c in raw) {
            val allowed = c in 'A'..'Z' || c in 'a'..'z' || c in '0'..'9' ||
                c == ' ' || c == '.' || c == '_' || c == '-'
            append(if (allowed) c else '_')
        }
    }

    /** `mm:ss` below one hour, `hh:mm:ss` from one hour on (hours unpadded). */
    fun formatDuration(durationMs: Long): String {
        val totalSec = durationMs.coerceAtLeast(0L) / 1000L
        val hours = totalSec / 3600L
        val minutes = (totalSec % 3600L) / 60L
        val seconds = totalSec % 60L
        return if (hours > 0L) {
            String.format(Locale.US, "%d:%02d:%02d", hours, minutes, seconds)
        } else {
            String.format(Locale.US, "%02d:%02d", minutes, seconds)
        }
    }

    private fun shortId(id: Long): String =
        id.toString(16).padStart(8, '0').takeLast(4)

    private fun stamp(ms: Long, zone: ZoneId): String =
        DISPLAY_STAMP.format(Instant.ofEpochMilli(ms).atZone(zone))

    private fun fileName(dateMs: Long, label: String, id: Long, zone: ZoneId): String {
        val fileStamp = FILE_STAMP.format(Instant.ofEpochMilli(dateMs).atZone(zone))
        return sanitizeName("$fileStamp $label ${shortId(id)}") + ".txt"
    }

    private fun StringBuilder.appendBody(text: String) {
        append(text)
        if (!text.endsWith("\n")) append('\n')
    }

    private fun transcriptLabel(source: String?, groupId: String?): String {
        val grouped = !groupId.isNullOrBlank()
        return when (source) {
            "meeting" -> "Meeting"
            "import" -> "Imported file"
            "call" -> "Call"
            "recording", "" -> if (grouped) "Meeting" else "Dictation"
            else -> if (grouped) "Meeting" else "Transcript"
        }
    }

    fun transcriptItem(
        entry: TranscriptEntry,
        zone: ZoneId = ZoneId.systemDefault(),
    ): CopyItem = transcriptItem(
        id = entry.id,
        createdAtMs = entry.createdAtMs,
        text = entry.text,
        source = entry.source,
        deviceName = entry.deviceName,
        language = entry.language,
        groupId = entry.groupId,
        zone = zone,
    )

    fun transcriptItem(
        id: Long,
        createdAtMs: Long,
        text: String,
        source: String?,
        deviceName: String,
        language: String,
        groupId: String? = null,
        zone: ZoneId = ZoneId.systemDefault(),
    ): CopyItem {
        val label = transcriptLabel(source, groupId)
        val body = buildString {
            append("VoxNote transcript\n")
            append("Kind: ").append(label).append('\n')
            append("Date: ").append(stamp(createdAtMs, zone)).append('\n')
            val device = deviceName.trim()
            if (device.isNotEmpty()) append("Device: ").append(device).append('\n')
            val lang = language.trim()
            if (lang.isNotEmpty() && !lang.equals("auto", ignoreCase = true)) {
                append("Language: ").append(lang).append('\n')
            }
            append('\n')
            appendBody(text)
        }
        return CopyItem(
            key = transcriptKey(id),
            kind = CopyKind.TRANSCRIPT,
            fileName = fileName(createdAtMs, label, id, zone),
            text = body,
            updatedAtMs = createdAtMs,
        )
    }

    fun noteItem(
        entry: NoteEntry,
        zone: ZoneId = ZoneId.systemDefault(),
    ): CopyItem = noteItem(
        id = entry.id,
        createdAtMs = entry.createdAtMs,
        updatedAtMs = entry.updatedAtMs,
        title = entry.title,
        text = entry.text,
        callGroupId = entry.callGroupId,
        callWith = entry.callWith,
        callApp = entry.callApp,
        callStartedAtMs = entry.callStartedAtMs,
        callEndedAtMs = entry.callEndedAtMs,
        zone = zone,
    )

    fun noteItem(
        id: Long,
        createdAtMs: Long,
        updatedAtMs: Long,
        title: String,
        text: String,
        callGroupId: String?,
        callWith: String?,
        callApp: String?,
        callStartedAtMs: Long?,
        callEndedAtMs: Long?,
        zone: ZoneId = ZoneId.systemDefault(),
    ): CopyItem {
        val isCall = callGroupId != null
        val label = if (isCall) "Call" else "Note"
        val started = callStartedAtMs?.takeIf { it > 0L }
        val ended = callEndedAtMs?.takeIf { it > 0L }
        val dateMs = if (isCall) started ?: createdAtMs else createdAtMs
        val body = buildString {
            if (isCall) {
                append("VoxNote call note\n")
                title.trim().takeIf { it.isNotEmpty() }?.let { append("Title: ").append(it).append('\n') }
                callWith?.trim()?.takeIf { it.isNotEmpty() }?.let { append("With: ").append(it).append('\n') }
                callApp?.trim()?.takeIf { it.isNotEmpty() }?.let { append("App: ").append(it).append('\n') }
                if (started != null) {
                    append("Started: ").append(stamp(started, zone)).append('\n')
                }
                if (ended != null) {
                    append("Ended: ").append(stamp(ended, zone)).append('\n')
                }
                if (started != null && ended != null && ended >= started) {
                    append("Duration: ").append(formatDuration(ended - started)).append('\n')
                }
            } else {
                append("VoxNote note\n")
                title.trim().takeIf { it.isNotEmpty() }?.let { append("Title: ").append(it).append('\n') }
                append("Created: ").append(stamp(createdAtMs, zone)).append('\n')
                if (updatedAtMs != createdAtMs) {
                    append("Edited: ").append(stamp(updatedAtMs, zone)).append('\n')
                }
            }
            append('\n')
            appendBody(text)
        }
        return CopyItem(
            key = noteKey(id),
            kind = if (isCall) CopyKind.CALL else CopyKind.NOTE,
            fileName = fileName(dateMs, label, id, zone),
            text = body,
            updatedAtMs = updatedAtMs,
        )
    }
}
