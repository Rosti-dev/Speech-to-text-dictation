package com.srs.android.data

import android.content.Context
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.Serializable
import kotlinx.serialization.builtins.ListSerializer
import kotlinx.serialization.builtins.serializer
import kotlinx.serialization.json.Json
import java.io.File
import java.io.FileOutputStream
import java.io.OutputStreamWriter
import java.util.concurrent.atomic.AtomicLong

/** User-visible dictation history. Stored as an append-only JSONL file ([FILE_NAME]). */
@Serializable
data class TranscriptEntry(
    val id: Long,
    val text: String,
    val createdAtMs: Long,
    val language: String = "auto",
    val deviceName: String = "",
    val jobId: String? = null,
    /**
     * Groups the entries that belong to one meeting. Null for a normal
     * dictation. The History screen shows the segments of a meeting
     * together.
     */
    val groupId: String? = null,
    /**
     * Where this transcript came from: "recording", "import", "meeting" or
     * "call". Null on entries written before this field existed.
     */
    val source: String? = null,
)

@Serializable
private data class JobReceipt(val id: String, val at: Long = 0L)

// Kept ONLY for the one-time migration off the old DataStore blob; never written anymore.
private val Context.historyDataStore by preferencesDataStore(name = "srs_history")
private val KEY_HISTORY = stringPreferencesKey("entries_json")
private const val FILE_NAME = "history.jsonl"
private val NEXT_ID = AtomicLong(0)

/**
 * Near-unlimited dictation history backed by [FILE_NAME] in [Context.getFilesDir].
 *
 * Why JSONL instead of the old DataStore blob: every append is a single line, so we never
 * re-encode (or cap) the whole history on write, and growth is only bounded by free disk.
 * The file is chronological (oldest first) while [entries] is newest-first for the UI.
 * A [Mutex] serializes all read-modify-write operations because the IME, the Activity and
 * the recording pipeline all append concurrently from different coroutines.
 */
class TranscriptStore(
    private val directory: File,
    private val legacyLoad: suspend () -> List<TranscriptEntry> = { emptyList() },
    private val mirror: ExternalCopyStore? = null,
) {
    constructor(app: Context, mirror: ExternalCopyStore? = null) : this(app.filesDir, {
        val raw = app.historyDataStore.data.first()[KEY_HISTORY]
        if (raw.isNullOrEmpty()) emptyList()
        else Json { ignoreUnknownKeys = true }.decodeFromString(ListSerializer(TranscriptEntry.serializer()), raw)
    }, mirror)
    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = false
        prettyPrint = false
    }

    private val file = File(directory, FILE_NAME)
    private val receipts = File(directory, "history_job_receipts.jsonl")
    private val jobIds = mutableSetOf<String>()
    private val receiptIds = mutableSetOf<String>()
    private var uncertainJobId: String? = null

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val lock = Mutex()

    // Completed once the file has been loaded (and migrated if needed). All writers await
    // it so an early append can never race ahead of migration and strand the old entries.
    private val ready = CompletableDeferred<Unit>()

    private val _entries = MutableStateFlow<List<TranscriptEntry>>(emptyList())

    /** Newest-first history, safe to collect from any thread. */
    val entries: Flow<List<TranscriptEntry>> = _entries.asStateFlow()

    private val _loaded = MutableStateFlow(false)
    /** True once the initial load/migration finished (success or failure). */
    val loaded: StateFlow<Boolean> = _loaded.asStateFlow()

    init {
        scope.launch {
            try {
                lock.withLock {
                    migrateIfNeeded()
                    _entries.value = readEntries()
                    jobIds.addAll(_entries.value.mapNotNull { it.jobId })
                    if (receipts.exists()) receipts.forEachLine { line ->
                        parseReceipt(line)?.let {
                            receiptIds.add(it.id)
                            jobIds.add(it.id)
                        }
                    }
                }
                _loaded.value = true
                ready.complete(Unit)
            } catch (e: Exception) {
                _loaded.value = true
                ready.completeExceptionally(e)
                if (e is kotlinx.coroutines.CancellationException) throw e
            }
        }
    }

    suspend fun append(
        text: String,
        language: String,
        deviceName: String,
        jobId: String? = null,
        groupId: String? = null,
        source: String? = null,
    ) {
        if (text.isBlank()) return
        val now = System.currentTimeMillis()
        // Seed NEXT_ID from wall-clock ms so ids stay monotonic across reboots
        // without a DB. The atomic increments from there.
        if (NEXT_ID.get() == 0L) NEXT_ID.set(now)
        val id = NEXT_ID.incrementAndGet()
        val entry = TranscriptEntry(id, text.trim(), now, language, deviceName, jobId, groupId, source)

        ready.await()
        lock.withLock {
            if (jobId != null && (jobId in jobIds || (jobId == uncertainJobId && readEntries().any { it.jobId == jobId }))) {
                // A prior write may have completed before fsync/receipt failed.
                // Re-sync and acknowledge it, never append another transcript.
                FileOutputStream(file, true).use { it.fd.sync() }
                ensureReceipt(jobId)
                jobIds.add(jobId)
                if (jobId == uncertainJobId) _entries.value = readEntries()
                uncertainJobId = null
                return@withLock
            }
            try { appendLine(entry) } catch (e: Exception) {
                uncertainJobId = jobId
                throw e
            }
            _entries.value = listOf(entry) + _entries.value
            if (jobId != null) {
                jobIds.add(jobId)
                ensureReceipt(jobId)
            }
            // Non-blocking: only queues an external copy for the single writer.
            mirror?.onTranscript(entry)
        }
    }

    suspend fun delete(id: Long) {
        ready.await()
        lock.withLock {
            _entries.value.firstOrNull { it.id == id }?.jobId?.let { ensureReceipt(it) }
            val retained = _entries.value.filterNot { it.id == id }
            writeAll(retained)
            _entries.value = retained
            mirror?.transcriptRemoved(listOf(id))
        }
    }

    /**
     * Delete several entries in one rewrite. Receipts for every removed
     * entry's job id are written BEFORE the rewrite so replaying any of those
     * jobs can never re-append a deleted transcript. An empty set is a no-op.
     */
    suspend fun deleteMany(ids: Set<Long>) {
        if (ids.isEmpty()) return
        ready.await()
        lock.withLock {
            val removed = _entries.value.filter { it.id in ids }
            removed.forEach { it.jobId?.let { jid -> ensureReceipt(jid) } }
            val retained = _entries.value.filterNot { it.id in ids }
            writeAll(retained)
            _entries.value = retained
            mirror?.transcriptRemoved(removed.map { it.id })
        }
    }

    /** Wipe every entry but keep the file (its existence suppresses re-migration). */
    suspend fun clearAll() {
        ready.await()
        lock.withLock {
            jobIds.forEach { ensureReceipt(it) }
            val previousIds = _entries.value.map { it.id }
            // Truncate to zero bytes rather than delete: a missing file would make the
            // next launch treat us as a fresh install and re-import the old DataStore.
            writeAll(emptyList())
            _entries.value = emptyList()
            mirror?.transcriptRemoved(previousIds)
        }
    }

    /**
     * One-time import of the legacy preferences DataStore blob. Only runs when the JSONL
     * file is absent; afterwards the file always exists, so this never runs twice.
     */
    private suspend fun migrateIfNeeded() {
        if (file.exists()) return
        val legacy = legacyLoad()
        // Legacy blob was newest-first; JSONL is oldest-first.
        file.parentFile?.mkdirs()
        writeAllLocked(legacy)
    }

    /** Read the JSONL file, skipping corrupt lines, and return newest-first. */
    private fun readEntries(): List<TranscriptEntry> {
        if (!file.exists()) return emptyList()
        val parsed = file.readLines(Charsets.UTF_8).mapNotNull { line ->
            if (line.isBlank()) null
            else runCatching { json.decodeFromString(TranscriptEntry.serializer(), line) }.getOrNull()
        }
        // File is oldest-first.
        return parsed.asReversed()
    }

    /** Append a single serialized entry as one line; flushed immediately so a crash loses at most one. */
    private fun appendLine(entry: TranscriptEntry) {
        file.parentFile?.mkdirs()
        FileOutputStream(file, true).use { stream ->
            // Separate any torn trailing line from the next valid record.
            if (file.length() > 0) java.io.RandomAccessFile(file, "r").use { reader ->
                reader.seek(reader.length() - 1)
                if (reader.readByte().toInt() != 10) stream.write('\n'.code)
            }
            stream.write((json.encodeToString(TranscriptEntry.serializer(), entry) + "\n").toByteArray(Charsets.UTF_8))
            stream.fd.sync()
        }
    }

    private fun ensureReceipt(jobId: String) {
        if (jobId in receiptIds) return
        val receipt = JobReceipt(jobId, System.currentTimeMillis())
        FileOutputStream(receipts, true).use { stream ->
            if (receipts.length() > 0) java.io.RandomAccessFile(receipts, "r").use { reader ->
                reader.seek(reader.length() - 1)
                if (reader.readByte().toInt() != 10) stream.write('\n'.code)
            }
            stream.write(
                (json.encodeToString(JobReceipt.serializer(), receipt) + "\n").toByteArray(Charsets.UTF_8)
            )
            stream.fd.sync()
        }
        receiptIds.add(jobId)
    }

    /**
     * Remove dedupe receipts older than [cutoffMs]. A receipt is always kept
     * while a History entry still references its job id, so deleting or
     * clearing History can never cause a duplicate transcript. Legacy receipts
     * stored as plain JSON strings count as old.
     *
     * @return number of receipts kept.
     */
    suspend fun pruneReceipts(cutoffMs: Long): Int {
        if (cutoffMs <= 0) return 0
        ready.await()
        return lock.withLock {
            try {
                if (!receipts.exists()) return@withLock 0
                val referenced = _entries.value.mapNotNull { it.jobId }.toSet()
                val kept = mutableListOf<JobReceipt>()
                receipts.forEachLine { line ->
                    val receipt = parseReceipt(line) ?: return@forEachLine
                    if (receipt.id in referenced || receipt.at >= cutoffMs) kept.add(receipt)
                }
                writeReceipts(kept)
                receiptIds.clear()
                receiptIds.addAll(kept.map { it.id })
                kept.size
            } catch (e: kotlinx.coroutines.CancellationException) {
                throw e
            } catch (_: Exception) {
                0
            }
        }
    }

    private fun parseReceipt(line: String): JobReceipt? {
        if (line.isBlank()) return null
        return runCatching { json.decodeFromString(JobReceipt.serializer(), line) }.getOrNull()
            ?: runCatching {
                JobReceipt(json.decodeFromString(String.serializer(), line), 0L)
            }.getOrNull()
    }

    private fun writeReceipts(kept: List<JobReceipt>) {
        val temporary = File(receipts.parentFile, "${receipts.name}.tmp")
        FileOutputStream(temporary).use { stream ->
            kept.forEach { receipt ->
                stream.write(
                    (json.encodeToString(JobReceipt.serializer(), receipt) + "\n").toByteArray(Charsets.UTF_8)
                )
            }
            stream.fd.sync()
        }
        java.nio.file.Files.move(
            temporary.toPath(), receipts.toPath(),
            java.nio.file.StandardCopyOption.ATOMIC_MOVE,
            java.nio.file.StandardCopyOption.REPLACE_EXISTING,
        )
    }

    /** Rewrite the whole file from the in-memory (newest-first) list. */
    private fun writeAll(newestFirst: List<TranscriptEntry>) {
        writeAllLocked(newestFirst)
    }

    private fun writeAllLocked(newestFirst: List<TranscriptEntry>) {
        // Memory is newest-first; the file stays chronological (oldest first).
        val temporary = File(file.parentFile, "${file.name}.tmp")
        FileOutputStream(temporary).use { stream ->
            val writer = OutputStreamWriter(stream, Charsets.UTF_8).buffered()
            newestFirst.asReversed().forEach { entry ->
                writer.write(json.encodeToString(TranscriptEntry.serializer(), entry))
                writer.write("\n")
            }
            writer.flush()
            stream.fd.sync()
        }
        java.nio.file.Files.move(temporary.toPath(), file.toPath(),
            java.nio.file.StandardCopyOption.ATOMIC_MOVE, java.nio.file.StandardCopyOption.REPLACE_EXISTING)
    }
}
