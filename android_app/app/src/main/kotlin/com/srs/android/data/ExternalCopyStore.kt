package com.srs.android.data

import android.content.ContentValues
import android.net.Uri
import android.os.Environment
import android.os.ParcelFileDescriptor
import android.provider.MediaStore
import com.srs.android.SrsApplication
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.launch
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import java.io.File
import java.io.FileNotFoundException
import java.io.FileOutputStream
import java.io.IOException
import java.io.OutputStream
import java.time.ZoneId

@Serializable
private data class ExternalCopyIndexEntry(val kind: String, val uri: String)

@Serializable
private data class ExternalCopyIndexFile(
    val entries: Map<String, ExternalCopyIndexEntry> = emptyMap(),
)

/**
 * Mirrors transcripts, notes and call notes as plain text files into the
 * public `Documents/VoxNote/` folder through MediaStore (no storage permission
 * needed on Android 10+). Because the copies live outside the app's private
 * data, they survive an uninstall.
 *
 * Every mutation goes through one ordered queue and one consumer (single
 * writer), so an upsert can never race a remove for the same row. The index
 * `filesDir/external_copies.json` maps source row key -> MediaStore uri; while
 * that file exists, updates overwrite the same document row in place. After
 * an uninstall the index is gone and a reinstall copies everything again as
 * new files.
 *
 * When the setting is off, queued upserts/removes are ignored (copies already
 * made are left alone); the toggle-on triggers [copyAll] once.
 */
class ExternalCopyStore(private val app: SrsApplication) {

    private sealed interface Op {
        data class Upsert(val item: CopyItem) : Op
        data class Remove(val key: String) : Op
        data class SyncAll(
            /**
             * Evaluated by the consumer right before copying, AFTER all
             * earlier queued ops were applied: a snapshot taken before the op
             * was enqueued would resurrect rows deleted in the meantime.
             */
            val itemsProvider: suspend () -> List<CopyItem>,
            val onProgress: ((done: Int, total: Int) -> Unit)?,
            val done: CompletableDeferred<Pair<Int, Int>>,
        ) : Op
    }

    /** Result of one upsert: did the document write succeed and did the index change? */
    private data class UpsertResult(val success: Boolean, val indexChanged: Boolean)

    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = false
        prettyPrint = false
    }
    private val zone: ZoneId = ZoneId.systemDefault()
    private val indexFile = File(app.filesDir, INDEX_FILE)
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val channel = Channel<Op>(Channel.UNLIMITED)

    /** Owned by the consumer only. */
    private var index: MutableMap<String, ExternalCopyIndexEntry>? = null

    init {
        scope.launch {
            for (first in channel) {
                try {
                    val batch = ArrayList<Op>(8)
                    batch.add(first)
                    while (batch.size < MAX_BATCH) {
                        val next = channel.tryReceive().getOrNull() ?: break
                        batch.add(next)
                    }
                    processBatch(batch)
                } catch (e: CancellationException) {
                    throw e
                } catch (t: Throwable) {
                    app.debugLog.logError("external copy batch failed", t)
                    if (first is Op.SyncAll && !first.done.isCompleted) {
                        first.done.complete(0 to 0)
                    }
                }
            }
        }
    }

    /** True while the user turned on copies into Documents/VoxNote. */
    fun isEnabled(): Boolean = app.settings.externalCopies.value

    // --- Hooks called by TranscriptStore / NotesStore (non-blocking) -------

    fun onTranscript(entry: TranscriptEntry) {
        // Disabled: do not even build the item; a later toggle-on runs copyAll.
        if (!isEnabled()) return
        enqueueUpsert(ExternalCopyText.transcriptItem(entry, zone))
    }

    fun onNote(entry: NoteEntry) {
        if (!isEnabled()) return
        enqueueUpsert(ExternalCopyText.noteItem(entry, zone))
    }

    fun transcriptRemoved(ids: Collection<Long>) {
        if (!isEnabled()) return
        ids.forEach { enqueueRemove(ExternalCopyText.transcriptKey(it)) }
    }

    fun notesRemoved(ids: Collection<Long>) {
        if (!isEnabled()) return
        ids.forEach { enqueueRemove(ExternalCopyText.noteKey(it)) }
    }

    // --- Public queue API ---------------------------------------------------

    fun enqueueUpsert(item: CopyItem) {
        channel.trySend(Op.Upsert(item))
    }

    fun enqueueRemove(key: String) {
        channel.trySend(Op.Remove(key))
    }

    /**
     * Upsert every item through the single writer and return how many copied
     * successfully and the total evaluated. Suspends until the consumer
     * processed the request. The provider is evaluated inside the consumer so
     * the snapshot reflects every earlier queued add/remove.
     */
    suspend fun copyAll(
        itemsProvider: suspend () -> List<CopyItem>,
        onProgress: ((done: Int, total: Int) -> Unit)? = null,
    ): Pair<Int, Int> {
        val done = CompletableDeferred<Pair<Int, Int>>()
        if (channel.trySend(Op.SyncAll(itemsProvider, onProgress, done)).isFailure) return 0 to 0
        return done.await()
    }

    // --- Consumer implementation (IO, single writer) ------------------------

    private suspend fun processBatch(ops: List<Op>) {
        // Disabled and nothing to sync: skip the index load entirely.
        if (!isEnabled() && ops.none { it is Op.SyncAll }) return
        val map = loadIndex()
        var dirty = false
        val completedSyncs = ArrayList<Pair<Op.SyncAll, Pair<Int, Int>>>()
        for (op in ops) {
            try {
                when (op) {
                    is Op.Upsert -> {
                        if (isEnabled()) {
                            if (upsertItem(map, op.item).indexChanged) dirty = true
                        }
                    }
                    is Op.Remove -> {
                        if (isEnabled() && removeKey(map, op.key)) dirty = true
                    }
                    is Op.SyncAll -> {
                        if (!isEnabled()) {
                            // Still answer the caller; the UI ignores it when
                            // copies are off.
                            completedSyncs.add(op to (0 to 0))
                        } else {
                            val items = op.itemsProvider()
                            val total = items.size
                            var copied = 0
                            op.onProgress?.invoke(0, total)
                            for ((i, item) in items.withIndex()) {
                                if (!isEnabled()) break
                                try {
                                    val result = upsertItem(map, item)
                                    if (result.indexChanged) dirty = true
                                    // Count only documents actually written (in
                                    // place or as a new row), not failures.
                                    if (result.success) copied++
                                } catch (e: CancellationException) {
                                    throw e
                                } catch (t: Throwable) {
                                    app.debugLog.logError("external copy failed", t)
                                }
                                op.onProgress?.invoke(i + 1, total)
                            }
                            completedSyncs.add(op to (copied to total))
                        }
                    }
                }
            } catch (e: CancellationException) {
                // Let waiting callers go before the consumer unwinds.
                completeSyncs(completedSyncs)
                if (op is Op.SyncAll && !op.done.isCompleted) op.done.complete(0 to 0)
                if (dirty) saveIndex(map)
                throw e
            } catch (t: Throwable) {
                app.debugLog.logError("external copy operation failed", t)
                if (op is Op.SyncAll && !op.done.isCompleted) op.done.complete(0 to 0)
            }
        }
        if (dirty) saveIndex(map)
        completeSyncs(completedSyncs)
    }

    private fun completeSyncs(syncs: List<Pair<Op.SyncAll, Pair<Int, Int>>>) {
        for ((op, result) in syncs) {
            if (!op.done.isCompleted) op.done.complete(result)
        }
    }

    private fun loadIndex(): MutableMap<String, ExternalCopyIndexEntry> {
        index?.let { return it }
        val loaded = try {
            if (indexFile.exists()) {
                json.decodeFromString(
                    ExternalCopyIndexFile.serializer(),
                    indexFile.readText(Charsets.UTF_8),
                ).entries.toMutableMap()
            } else {
                mutableMapOf()
            }
        } catch (e: CancellationException) {
            throw e
        } catch (t: Throwable) {
            app.debugLog.logError("external copy index read failed", t)
            mutableMapOf()
        }
        index = loaded
        return loaded
    }

    private fun saveIndex(map: Map<String, ExternalCopyIndexEntry>) {
        try {
            val text = json.encodeToString(
                ExternalCopyIndexFile.serializer(),
                ExternalCopyIndexFile(map.toMap()),
            )
            val temporary = File(indexFile.parentFile, "${indexFile.name}.tmp")
            FileOutputStream(temporary).use { stream ->
                stream.write(text.toByteArray(Charsets.UTF_8))
                stream.fd.sync()
            }
            try {
                java.nio.file.Files.move(
                    temporary.toPath(),
                    indexFile.toPath(),
                    java.nio.file.StandardCopyOption.ATOMIC_MOVE,
                    java.nio.file.StandardCopyOption.REPLACE_EXISTING,
                )
            } catch (_: java.nio.file.AtomicMoveNotSupportedException) {
                java.nio.file.Files.move(
                    temporary.toPath(),
                    indexFile.toPath(),
                    java.nio.file.StandardCopyOption.REPLACE_EXISTING,
                )
            }
        } catch (e: CancellationException) {
            throw e
        } catch (t: Throwable) {
            app.debugLog.logError("external copy index write failed", t)
        }
    }

    /**
     * Upserts one document. [UpsertResult.success] is true only when the
     * document was actually written (overwritten in place or inserted as a new
     * row); [UpsertResult.indexChanged] is true only when the index map needs
     * persisting.
     */
    private fun upsertItem(
        map: MutableMap<String, ExternalCopyIndexEntry>,
        item: CopyItem,
    ): UpsertResult {
        val bytes = item.text.toByteArray(Charsets.UTF_8)
        var indexChanged = false
        val existing = map[item.key]
        if (existing != null && existing.kind == item.kind.name) {
            val uri = Uri.parse(existing.uri)
            val stream = openForOverwrite(uri)
            if (stream != null) {
                // Update the same MediaStore row in place. An IOException here
                // propagates to the per-op catch; the index entry stays and the
                // next attempt overwrites the row again.
                stream.use { it.write(bytes) }
                return UpsertResult(success = true, indexChanged = false)
            }
            // The row is gone (deleted by the user, or from an older install)
            // or is not writable: drop the stale entry and create a new row.
            runCatching { app.contentResolver.delete(uri, null, null) }
            map.remove(item.key)
            indexChanged = true
        } else if (existing != null) {
            // A row changed category (e.g. its kind changed): never leave the
            // old row behind in the other folder.
            runCatching { app.contentResolver.delete(Uri.parse(existing.uri), null, null) }
            map.remove(item.key)
            indexChanged = true
        }
        val newUri = insertRow(item, bytes)
        if (newUri != null) {
            map[item.key] = ExternalCopyIndexEntry(item.kind.name, newUri.toString())
            return UpsertResult(success = true, indexChanged = true)
        }
        return UpsertResult(success = false, indexChanged = indexChanged)
    }

    /** Returns true when an index entry existed and was removed. */
    private fun removeKey(map: MutableMap<String, ExternalCopyIndexEntry>, key: String): Boolean {
        val entry = map.remove(key) ?: return false
        runCatching { app.contentResolver.delete(Uri.parse(entry.uri), null, null) }
            .onFailure {
                app.debugLog.log(
                    DebugLog.Tag.APP,
                    "external copy delete failed",
                    it.javaClass.simpleName,
                )
            }
        return true
    }

    private fun insertRow(item: CopyItem, bytes: ByteArray): Uri? {
        val resolver = app.contentResolver
        val values = ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, item.fileName)
            put(MediaStore.MediaColumns.MIME_TYPE, "text/plain")
            put(
                MediaStore.MediaColumns.RELATIVE_PATH,
                Environment.DIRECTORY_DOCUMENTS + "/VoxNote/" + item.kind.folder,
            )
            put(MediaStore.MediaColumns.IS_PENDING, 1)
        }
        val collection = MediaStore.Files.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
        val uri = try {
            resolver.insert(collection, values)
        } catch (e: CancellationException) {
            throw e
        } catch (t: Throwable) {
            app.debugLog.logError("external copy insert failed", t)
            null
        } ?: return null
        try {
            val stream = openForInsert(uri) ?: throw IOException("Could not open copy stream")
            stream.use { it.write(bytes) }
            val done = ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }
            runCatching { resolver.update(uri, done, null, null) }
            return uri
        } catch (e: CancellationException) {
            runCatching { resolver.delete(uri, null, null) }
            throw e
        } catch (t: Throwable) {
            // Do not leave an empty or half-written MediaStore row behind.
            runCatching { resolver.delete(uri, null, null) }
            app.debugLog.logError("external copy write failed", t)
            return null
        }
    }

    private fun openForInsert(uri: Uri): OutputStream? {
        val resolver = app.contentResolver
        try {
            resolver.openOutputStream(uri, "wt")?.let { return it }
        } catch (_: FileNotFoundException) {
        } catch (_: SecurityException) {
        } catch (_: IllegalArgumentException) {
        } catch (_: UnsupportedOperationException) {
        }
        return try {
            resolver.openOutputStream(uri)
        } catch (_: FileNotFoundException) {
            null
        } catch (_: SecurityException) {
            null
        } catch (_: IllegalArgumentException) {
            null
        }
    }

    /** Existing row: "wt" (truncate), then plain "w", then a file descriptor. */
    private fun openForOverwrite(uri: Uri): OutputStream? {
        val resolver = app.contentResolver
        try {
            resolver.openOutputStream(uri, "wt")?.let { return it }
        } catch (_: FileNotFoundException) {
        } catch (_: SecurityException) {
        } catch (_: IllegalArgumentException) {
        } catch (_: UnsupportedOperationException) {
        }
        try {
            resolver.openOutputStream(uri)?.let { return it }
        } catch (_: FileNotFoundException) {
        } catch (_: SecurityException) {
        } catch (_: IllegalArgumentException) {
        } catch (_: UnsupportedOperationException) {
        }
        return try {
            val pfd = resolver.openFileDescriptor(uri, "w") ?: return null
            ParcelFileDescriptor.AutoCloseOutputStream(pfd)
        } catch (_: FileNotFoundException) {
            null
        } catch (_: SecurityException) {
            null
        } catch (_: IllegalArgumentException) {
            null
        } catch (_: UnsupportedOperationException) {
            null
        }
    }

    private companion object {
        const val INDEX_FILE = "external_copies.json"
        const val MAX_BATCH = 256
    }
}
