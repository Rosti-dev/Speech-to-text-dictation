package com.srs.android.data

import android.content.Context
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import java.io.File
import java.io.FileOutputStream
import java.io.OutputStreamWriter
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.concurrent.atomic.AtomicLong

/**
 * One local note. Notes are deliberately plain text: no formatting, no
 * folders, no sync. They are small, so the whole list lives in memory and the
 * file is rewritten on edit; the only large thing in the app stays the audio.
 */
@Serializable
data class NoteEntry(
    val id: Long,
    val text: String,
    val createdAtMs: Long,
    val updatedAtMs: Long = createdAtMs,
    /** Optional headline; blank for notes without one. */
    val title: String = "",
    /** Set on notes created from a recorded phone call; one note per call. */
    val callGroupId: String? = null,
    /** Call metadata (all optional so old notes keep loading unchanged). */
    val callStartedAtMs: Long? = null,
    val callEndedAtMs: Long? = null,
    val callWith: String? = null,
    val callApp: String? = null,
    /** Retained call audio paths relative to filesDir (call_audio/<callId>/...). */
    val callAudio: List<String> = emptyList(),
    /** Upload request ids already appended; makes call segments idempotent. */
    val callSegmentIds: List<String> = emptyList(),
)

/** Metadata merged into a call note from a [com.srs.android.audio.CallSessionManager]. */
data class CallNoteDetails(
    val startedAtMs: Long,
    val endedAtMs: Long? = null,
    val withName: String? = null,
    val appLabel: String? = null,
    val audioFiles: List<String> = emptyList(),
)

private const val NOTES_FILE = "notes.jsonl"
private val NEXT_NOTE_ID = AtomicLong(0)

/**
 * Local notes, stored as JSONL in [directory] (the app's files dir).
 *
 * There is no background work here: the file is read once when the store is
 * created and written on user action. That matches the battery rule for the
 * rest of the app, and notes have no reason to wake the device.
 *
 * Append and rewrite both go through [lock] because the UI can add, edit and
 * delete quickly, and the History screen can add a note from a transcript at
 * the same time.
 */
class NotesStore(
    private val directory: File,
    private val mirror: ExternalCopyStore? = null,
) {

    constructor(app: Context, mirror: ExternalCopyStore? = null) : this(app.filesDir, mirror)

    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = false
        prettyPrint = false
    }

    private val file = File(directory, NOTES_FILE)
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val lock = Mutex()
    private val _notes = MutableStateFlow<List<NoteEntry>>(emptyList())

    /** Newest first, safe to collect from any thread. */
    val notes: Flow<List<NoteEntry>> = _notes.asStateFlow()

    private val _loaded = MutableStateFlow(false)
    /** True once the initial load finished (success or failure). */
    val loaded: StateFlow<Boolean> = _loaded.asStateFlow()

    @Volatile
    private var isLoaded = false

    init {
        scope.launch {
            try {
                lock.withLock { ensureLoadedLocked() }
            } catch (e: Exception) {
                if (e is kotlinx.coroutines.CancellationException) throw e
                // A broken notes file must never take the app or the keyboard
                // down: start with an empty list and stay usable.
                _notes.value = emptyList()
                isLoaded = true
                _loaded.value = true
            }
        }
    }

    /** Adds a note and returns it, or null when [text] is blank. */
    suspend fun add(text: String, title: String = ""): NoteEntry? {
        val body = text.trim()
        if (body.isEmpty()) return null
        val now = System.currentTimeMillis()
        if (NEXT_NOTE_ID.get() == 0L) NEXT_NOTE_ID.set(now)
        val entry = NoteEntry(NEXT_NOTE_ID.incrementAndGet(), body, now, now, title.trim())
        lock.withLock {
            ensureLoadedLocked()
            appendLine(entry)
            _notes.value = listOf(entry) + _notes.value
        }
        mirror?.onNote(entry)
        return entry
    }

    /**
     * Replaces the text (and optional headline) of [id]; keeps its position.
     * Ordinary notes reject blank text; a call note may have no transcript
     * yet (metadata/audio only), so blank text is allowed there.
     */
    suspend fun update(id: Long, text: String, title: String = ""): Boolean {
        val body = text.trim()
        lock.withLock {
            ensureLoadedLocked()
            val existing = _notes.value.firstOrNull { it.id == id } ?: return false
            if (body.isEmpty() && existing.callGroupId == null) return false
            if (existing.text == body && existing.title == title.trim()) return true
            val updated = existing.copy(
                text = body,
                title = title.trim(),
                updatedAtMs = System.currentTimeMillis(),
            )
            val next = _notes.value.map { if (it.id == id) updated else it }
            writeAll(next)
            _notes.value = next
            mirror?.onNote(updated)
            return true
        }
    }

    /**
     * Append one transcribed call segment to the note for [groupId] (one note
     * per call); creates the note with [title] on the first segment. A call is
     * never typed into the phone and never pasted on the PC.
     *
     * [segmentId] is the upload request id: replaying the same segment after a
     * crash is a no-op. [details] carries date/time, caller/app labels and the
     * retained audio list.
     */
    suspend fun appendCall(
        groupId: String,
        title: String,
        text: String,
        segmentId: String? = null,
        details: CallNoteDetails? = null,
    ): NoteEntry? {
        val body = text.trim()
        if (body.isEmpty() && details == null) return null
        return upsertCall(groupId, title, body, segmentId, details)
    }

    /**
     * Create or update the single call note for [groupId]. An empty [text]
     * with [details] creates a metadata/audio placeholder note (a call with no
     * transcribed speech yet). Existing notes keep their user-edited title and
     * text; metadata fields are merged without touching [NoteEntry.updatedAtMs]
     * unless text actually changes.
     */
    suspend fun upsertCall(
        groupId: String,
        title: String,
        text: String = "",
        segmentId: String? = null,
        details: CallNoteDetails? = null,
    ): NoteEntry? {
        if (groupId.isBlank()) return null
        val body = text.trim()
        lock.withLock {
            ensureLoadedLocked()
            val existing = _notes.value.firstOrNull { it.callGroupId == groupId }
            if (existing != null) {
                val duplicateSegment = segmentId != null && segmentId in existing.callSegmentIds
                val addText = body.isNotEmpty() && !duplicateSegment
                val newText = when {
                    !addText -> existing.text
                    existing.text.isBlank() -> body
                    else -> existing.text + "\n" + body
                }
                val merged = existing.copy(
                    text = newText,
                    updatedAtMs = if (newText != existing.text) System.currentTimeMillis() else existing.updatedAtMs,
                    title = if (existing.title.isBlank() && title.isNotBlank()) title.trim() else existing.title,
                    callStartedAtMs = details?.startedAtMs ?: existing.callStartedAtMs,
                    callEndedAtMs = details?.endedAtMs ?: existing.callEndedAtMs,
                    callWith = details?.withName ?: existing.callWith,
                    callApp = details?.appLabel ?: existing.callApp,
                    callAudio = details?.audioFiles ?: existing.callAudio,
                    callSegmentIds = if (segmentId != null && !duplicateSegment) {
                        existing.callSegmentIds + segmentId
                    } else {
                        existing.callSegmentIds
                    },
                )
                if (merged != existing) {
                    val next = _notes.value.map { if (it.id == existing.id) merged else it }
                    writeAll(next)
                    _notes.value = next
                    mirror?.onNote(merged)
                }
                return merged
            }
            if (body.isEmpty() && details == null) return null
            val now = System.currentTimeMillis()
            if (NEXT_NOTE_ID.get() == 0L) NEXT_NOTE_ID.set(now)
            val entry = NoteEntry(
                id = NEXT_NOTE_ID.incrementAndGet(),
                text = body,
                createdAtMs = now,
                updatedAtMs = now,
                title = title.trim(),
                callGroupId = groupId,
                callStartedAtMs = details?.startedAtMs,
                callEndedAtMs = details?.endedAtMs,
                callWith = details?.withName,
                callApp = details?.appLabel,
                callAudio = details?.audioFiles.orEmpty(),
                callSegmentIds = listOfNotNull(segmentId),
            )
            appendLine(entry)
            _notes.value = listOf(entry) + _notes.value
            mirror?.onNote(entry)
            return entry
        }
    }

    /** Update call metadata/audio on an existing call note without touching text/title. */
    suspend fun updateCallDetails(groupId: String, details: CallNoteDetails): Boolean {
        lock.withLock {
            ensureLoadedLocked()
            val existing = _notes.value.firstOrNull { it.callGroupId == groupId } ?: return false
            val updated = existing.copy(
                callStartedAtMs = details.startedAtMs,
                callEndedAtMs = details.endedAtMs ?: existing.callEndedAtMs,
                callWith = details.withName ?: existing.callWith,
                callApp = details.appLabel ?: existing.callApp,
                callAudio = details.audioFiles,
            )
            if (updated == existing) return true
            val next = _notes.value.map { if (it.id == existing.id) updated else it }
            writeAll(next)
            _notes.value = next
            mirror?.onNote(updated)
            return true
        }
    }

    suspend fun deleteByCallGroup(groupId: String): Boolean {
        lock.withLock {
            ensureLoadedLocked()
            val removedIds = _notes.value.filter { it.callGroupId == groupId }.map { it.id }
            val next = _notes.value.filterNot { it.callGroupId == groupId }
            if (next.size == _notes.value.size) return false
            writeAll(next)
            _notes.value = next
            mirror?.notesRemoved(removedIds)
            return true
        }
    }

    suspend fun delete(id: Long) {
        lock.withLock {
            ensureLoadedLocked()
            if (_notes.value.none { it.id == id }) return
            val next = _notes.value.filterNot { it.id == id }
            writeAll(next)
            _notes.value = next
            mirror?.notesRemoved(listOf(id))
        }
    }

    suspend fun clearAll() {
        lock.withLock {
            ensureLoadedLocked()
            val previousIds = _notes.value.map { it.id }
            writeAll(emptyList())
            _notes.value = emptyList()
            mirror?.notesRemoved(previousIds)
        }
    }

    /**
     * Snapshot for the share/export path. Reading the StateFlow value is
     * atomic, so this needs no lock and never blocks the main thread.
     */
    fun exportText(exportedAtMs: Long = System.currentTimeMillis()): String =
        buildNotesMarkdown(_notes.value, exportedAtMs)

    private fun ensureLoadedLocked() {
        if (isLoaded) return
        val loadedNotes = readNotes()
        val seed = maxOf(
            System.currentTimeMillis(),
            (loadedNotes.maxOfOrNull { it.id } ?: 0L) + 1,
        )
        NEXT_NOTE_ID.set(maxOf(NEXT_NOTE_ID.get(), seed))
        _notes.value = loadedNotes
        isLoaded = true
        _loaded.value = true
    }

    private fun readNotes(): List<NoteEntry> {
        if (!file.exists()) return emptyList()
        val parsed = file.readLines(Charsets.UTF_8).mapNotNull { line ->
            if (line.isBlank()) null
            else runCatching {
                json.decodeFromString(NoteEntry.serializer(), line)
            }.getOrNull()
        }
        // File is oldest-first, UI is newest-first.
        return parsed.asReversed()
    }

    /** Append one line, flushing immediately; a crash loses at most one note. */
    private fun appendLine(entry: NoteEntry) {
        file.parentFile?.mkdirs()
        FileOutputStream(file, true).use { stream ->
            // Separate any torn trailing line from the next valid record.
            if (file.length() > 0) java.io.RandomAccessFile(file, "r").use { reader ->
                reader.seek(reader.length() - 1)
                if (reader.readByte().toInt() != 10) stream.write('\n'.code)
            }
            stream.write(
                (json.encodeToString(NoteEntry.serializer(), entry) + "\n")
                    .toByteArray(Charsets.UTF_8)
            )
            stream.fd.sync()
        }
    }

    /** Rewrite the whole file atomically from the in-memory (newest-first) list. */
    private fun writeAll(newestFirst: List<NoteEntry>) {
        file.parentFile?.mkdirs()
        val temporary = File(file.parentFile, "${file.name}.tmp")
        FileOutputStream(temporary).use { stream ->
            val writer = OutputStreamWriter(stream, Charsets.UTF_8).buffered()
            newestFirst.asReversed().forEach { entry ->
                writer.write(json.encodeToString(NoteEntry.serializer(), entry))
                writer.write("\n")
            }
            writer.flush()
            stream.fd.sync()
        }
        try {
            java.nio.file.Files.move(
                temporary.toPath(),
                file.toPath(),
                java.nio.file.StandardCopyOption.ATOMIC_MOVE,
                java.nio.file.StandardCopyOption.REPLACE_EXISTING,
            )
        } catch (e: java.nio.file.AtomicMoveNotSupportedException) {
            java.nio.file.Files.move(
                temporary.toPath(),
                file.toPath(),
                java.nio.file.StandardCopyOption.REPLACE_EXISTING,
            )
        }
    }
}

/**
 * Markdown for "export all notes". Kept pure so it can be tested without
 * Android. Notes are printed oldest-first, because that is how someone reads
 * a notebook; the UI still shows newest-first.
 */
fun buildNotesMarkdown(
    notes: List<NoteEntry>,
    exportedAtMs: Long,
    zone: ZoneId = ZoneId.systemDefault(),
): String {
    val formatter = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm")
    fun stamp(ms: Long): String =
        formatter.format(Instant.ofEpochMilli(ms).atZone(zone))

    return buildString {
        append("# VoxNote notes\n\n")
        append("Exported: ").append(stamp(exportedAtMs)).append("\n\n")
        if (notes.isEmpty()) {
            append("No notes.\n")
            return@buildString
        }
        notes.sortedBy { it.callStartedAtMs ?: it.createdAtMs }.forEach { note ->
            val whenMs = note.callStartedAtMs ?: note.createdAtMs
            val heading = if (note.title.isBlank()) stamp(whenMs)
                else "${stamp(whenMs)} - ${note.title.trim()}"
            append("## ").append(heading).append("\n\n")
            if (note.callGroupId != null) {
                val meta = buildList {
                    note.callWith?.trim()?.takeIf { it.isNotEmpty() }?.let { add("With: $it") }
                    note.callApp?.trim()?.takeIf { it.isNotEmpty() }?.let { add("App: $it") }
                    note.callEndedAtMs?.let { add("Ended: ${stamp(it)}") }
                    if (note.callAudio.isNotEmpty()) {
                        add("Call audio kept: ${note.callAudio.size} segment(s)")
                    }
                }
                if (meta.isNotEmpty()) {
                    meta.forEach { append(it).append("\n") }
                    append("\n")
                }
            }
            if (note.text.isNotBlank()) append(note.text.trim()).append("\n\n")
            if (note.updatedAtMs != note.createdAtMs) {
                append("_Edited: ").append(stamp(note.updatedAtMs)).append("_\n\n")
            }
            append("---\n\n")
        }
    }
}
