package com.srs.android.data

import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

private const val STAMP_PATTERN = "yyyy-MM-dd HH:mm"

private fun stampFormatter(): DateTimeFormatter = DateTimeFormatter.ofPattern(STAMP_PATTERN)

private fun formatStamp(ms: Long, zone: ZoneId, formatter: DateTimeFormatter): String =
    formatter.format(Instant.ofEpochMilli(ms).atZone(zone))

/*
 * JSON export schema v1 (allowlist only).
 *
 * Exported fields are limited to the types below. Never exported:
 * TranscriptEntry.jobId, NoteEntry.callAudio (host file paths),
 * NoteEntry.callSegmentIds (upload request ids), tokens, host addresses,
 * pending jobs, or any other internal identifier.
 */
@Serializable
data class TranscriptExport(
    val id: Long,
    val text: String,
    val createdAtMs: Long,
    val language: String,
    val deviceName: String,
    val groupId: String? = null,
)

@Serializable
data class NoteExport(
    val id: Long,
    val title: String,
    val text: String,
    val createdAtMs: Long,
    val updatedAtMs: Long,
    val callGroupId: String? = null,
    val callStartedAtMs: Long? = null,
    val callEndedAtMs: Long? = null,
    val callWith: String? = null,
    val callApp: String? = null,
)

@Serializable
data class TranscriptExportFile(
    val schemaVersion: Int = 1,
    val exportedAtMs: Long,
    val transcripts: List<TranscriptExport>,
)

@Serializable
data class NoteExportFile(
    val schemaVersion: Int = 1,
    val exportedAtMs: Long,
    val notes: List<NoteExport>,
)

@OptIn(ExperimentalSerializationApi::class)
private val exportJson = Json {
    prettyPrint = true
    encodeDefaults = true
    explicitNulls = false
    ignoreUnknownKeys = true
}

/** Pure text/JSON builders for bulk copy/share/export. */
object BulkExport {

    /**
     * Plain text for copying/sharing several selected transcripts.
     *
     * A single transcript is returned verbatim (no header) so copying one item
     * still gives exactly its text. Several are printed oldest-first, each under
     * a `[yyyy-MM-dd HH:mm]` header in [zone], separated by a blank line.
     */
    fun combinedTranscriptText(
        entries: List<TranscriptEntry>,
        zone: ZoneId = ZoneId.systemDefault(),
    ): String {
        if (entries.isEmpty()) return ""
        if (entries.size == 1) return entries[0].text
        val formatter = stampFormatter()
        return entries
            .sortedWith(compareBy<TranscriptEntry> { it.createdAtMs }.thenBy { it.id })
            .joinToString("\n\n") { entry ->
                "[${formatStamp(entry.createdAtMs, zone, formatter)}]\n${entry.text.trim()}"
            }
    }

    /**
     * Plain text for copying/sharing several selected notes (ordinary notes and
     * call notes). A single note is returned verbatim. Several are printed
     * oldest-first by [BulkSelection.noteTimestamp], each with a header (date
     * and optional title), optional call metadata lines, and the note body.
     */
    fun combinedNotesText(
        notes: List<NoteEntry>,
        zone: ZoneId = ZoneId.systemDefault(),
    ): String {
        if (notes.isEmpty()) return ""
        if (notes.size == 1) return notes[0].text
        val formatter = stampFormatter()
        return notes
            .sortedWith(compareBy<NoteEntry> { BulkSelection.noteTimestamp(it) }.thenBy { it.id })
            .joinToString("\n\n") { note ->
                val header = buildString {
                    append('[').append(formatStamp(BulkSelection.noteTimestamp(note), zone, formatter)).append(']')
                    if (note.title.isNotBlank()) append(" - ").append(note.title.trim())
                }
                val lines = mutableListOf(header)
                if (note.callGroupId != null) {
                    note.callWith?.trim()?.takeIf { it.isNotEmpty() }?.let { lines.add("With: $it") }
                    note.callApp?.trim()?.takeIf { it.isNotEmpty() }?.let { lines.add("App: $it") }
                }
                lines.joinToString("\n") + "\n" + note.text.trim()
            }
    }

    /**
     * JSON export of transcripts (schema v1). Array order is oldest-first by
     * `createdAtMs` then `id`. Allowlist only: no job ids, audio paths, or tokens.
     */
    fun transcriptsJson(entries: List<TranscriptEntry>, exportedAtMs: Long): String {
        val sorted = entries.sortedWith(compareBy<TranscriptEntry> { it.createdAtMs }.thenBy { it.id })
        val file = TranscriptExportFile(
            schemaVersion = 1,
            exportedAtMs = exportedAtMs,
            transcripts = sorted.map { entry ->
                TranscriptExport(
                    id = entry.id,
                    text = entry.text,
                    createdAtMs = entry.createdAtMs,
                    language = entry.language,
                    deviceName = entry.deviceName,
                    groupId = entry.groupId,
                )
            },
        )
        return exportJson.encodeToString(TranscriptExportFile.serializer(), file)
    }

    /**
     * JSON export of notes and call notes (schema v1). Array order is
     * oldest-first by [BulkSelection.noteTimestamp] then `id`. Allowlist only:
     * no call audio paths, no segment ids, no tokens or host addresses.
     */
    fun notesJson(notes: List<NoteEntry>, exportedAtMs: Long): String {
        val sorted = notes.sortedWith(compareBy<NoteEntry> { BulkSelection.noteTimestamp(it) }.thenBy { it.id })
        val file = NoteExportFile(
            schemaVersion = 1,
            exportedAtMs = exportedAtMs,
            notes = sorted.map { note ->
                NoteExport(
                    id = note.id,
                    title = note.title,
                    text = note.text,
                    createdAtMs = note.createdAtMs,
                    updatedAtMs = note.updatedAtMs,
                    callGroupId = note.callGroupId,
                    callStartedAtMs = note.callStartedAtMs,
                    callEndedAtMs = note.callEndedAtMs,
                    callWith = note.callWith,
                    callApp = note.callApp,
                )
            },
        )
        return exportJson.encodeToString(NoteExportFile.serializer(), file)
    }

    /** Markdown for a selection of notes; same format as the "export all" file. */
    fun selectedNotesMarkdown(
        notes: List<NoteEntry>,
        exportedAtMs: Long,
        zone: ZoneId = ZoneId.systemDefault(),
    ): String = buildNotesMarkdown(notes, exportedAtMs, zone)
}
