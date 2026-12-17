package com.srs.android.data

import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import java.io.File
import java.io.FileOutputStream
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.Files
import java.nio.file.StandardCopyOption

/**
 * Metadata for one call recording session. It exists before the first audio
 * segment is opened, so a process death mid-call can be reconciled against an
 * active-call marker instead of creating a duplicate call note.
 */
@Serializable
data class CallMeta(
    val callId: String,
    val startedAtMs: Long,
    /** Last lifecycle/pulse touch; used to avoid adopting a stale active call. */
    val lastSeenAtMs: Long = 0L,
    val endedAtMs: Long? = null,
    val appPackage: String? = null,
    val appLabel: String? = null,
    val withName: String? = null,
    val number: String? = null,
    val withSource: String? = null,
    /** Relative to filesDir: call_audio/<callId>/seg_....ogg */
    val audioFiles: List<String> = emptyList(),
    val audioBytes: Long = 0L,
    val seenPackages: List<String> = emptyList(),
    val modeInitial: Int? = null,
    val ignored: Boolean = false,
    val aborted: Boolean = false,
)

@Serializable
data class ActiveCallMarker(
    val callId: String,
    val startedAtMs: Long,
)

/**
 * Small JSON files under filesDir/call_meta:
 *  - <callId>.json       one CallMeta per call
 *  - active.json         the call currently being recorded, if any
 *  - <callId>.aborted    persistent tombstone; late uploads must not create a note
 */
class CallMetaStore(private val directory: File) {

    constructor(appContext: android.content.Context) : this(File(appContext.filesDir, "call_meta"))

    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
    }
    private val lock = Any()

    fun load(callId: String): CallMeta? = synchronized(lock) {
        val f = metaFile(callId)
        if (!f.isFile) return null
        runCatching { json.decodeFromString(CallMeta.serializer(), f.readText()) }.getOrNull()
    }

    fun save(meta: CallMeta): Boolean = synchronized(lock) {
        runCatching {
            directory.mkdirs()
            writeAtomic(metaFile(meta.callId), json.encodeToString(CallMeta.serializer(), meta))
            true
        }.getOrDefault(false)
    }

    fun delete(callId: String) = synchronized(lock) {
        runCatching { metaFile(callId).delete() }
    }

    fun active(): ActiveCallMarker? = synchronized(lock) {
        val f = File(directory, ACTIVE_FILE)
        if (!f.isFile) return null
        runCatching { json.decodeFromString(ActiveCallMarker.serializer(), f.readText()) }.getOrNull()
    }

    fun setActive(callId: String, startedAtMs: Long) = synchronized(lock) {
        runCatching {
            directory.mkdirs()
            writeAtomic(
                File(directory, ACTIVE_FILE),
                json.encodeToString(ActiveCallMarker.serializer(), ActiveCallMarker(callId, startedAtMs)),
            )
        }
    }

    fun clearActive() = synchronized(lock) {
        runCatching { File(directory, ACTIVE_FILE).delete() }
    }

    /** Clear active.json only when it still points at [callId]. */
    fun clearActiveIf(callId: String) = synchronized(lock) {
        val f = File(directory, ACTIVE_FILE)
        val marker = if (f.isFile) {
            runCatching { json.decodeFromString(ActiveCallMarker.serializer(), f.readText()) }.getOrNull()
        } else null
        if (marker == null || marker.callId == callId) runCatching { f.delete() }
    }

    fun markAborted(callId: String) = synchronized(lock) {
        runCatching {
            directory.mkdirs()
            File(directory, "${safe(callId)}.aborted").writeText(System.currentTimeMillis().toString())
        }
    }

    fun isAborted(callId: String): Boolean = synchronized(lock) {
        File(directory, "${safe(callId)}.aborted").isFile
    }

    /** Oldest first; used at startup to reconcile an interrupted active call. */
    fun listUnfinished(): List<CallMeta> = synchronized(lock) {
        directory.listFiles { f -> f.isFile && f.name.startsWith("call_") && f.name.endsWith(".json") }
            ?.mapNotNull { f ->
                runCatching { json.decodeFromString(CallMeta.serializer(), f.readText()) }.getOrNull()
            }
            ?.filter { it.endedAtMs == null }
            ?.sortedBy { it.startedAtMs }
            ?: emptyList()
    }

    /** All persisted call metas (ended or active), for storage pruning. */
    fun allMetas(): List<CallMeta> = synchronized(lock) {
        directory.listFiles { f -> f.isFile && f.name.startsWith("call_") && f.name.endsWith(".json") }
            ?.mapNotNull { f ->
                runCatching { json.decodeFromString(CallMeta.serializer(), f.readText()) }.getOrNull()
            }
            ?: emptyList()
    }

    /** All persisted call ids (ended or active), for orphan audio pruning. */
    fun allCallIds(): Set<String> = synchronized(lock) {
        directory.listFiles { f -> f.isFile && f.name.startsWith("call_") && f.name.endsWith(".json") }
            ?.mapNotNull { f ->
                runCatching { json.decodeFromString(CallMeta.serializer(), f.readText()).callId }.getOrNull()
            }
            ?.toSet()
            ?: emptySet()
    }

    /** Drop old abort tombstones; zero/negative [cutoffMs] keeps everything. */
    fun pruneAborted(cutoffMs: Long): Int = synchronized(lock) {
        if (cutoffMs <= 0L) return 0
        var removed = 0
        directory.listFiles { f -> f.isFile && f.name.endsWith(".aborted") }?.forEach { f ->
            if (f.lastModified() < cutoffMs && f.delete()) removed++
        }
        removed
    }

    private fun metaFile(callId: String) = File(directory, "call_${safe(callId)}.json")

    private fun safe(raw: String): String =
        raw.trim().replace(Regex("[^A-Za-z0-9._-]"), "_").ifBlank { "unknown" }

    private fun writeAtomic(target: File, text: String) {
        val temp = File(target.parentFile, "${target.name}.tmp")
        FileOutputStream(temp).use { stream ->
            stream.write(text.toByteArray(Charsets.UTF_8))
            stream.flush()
            stream.fd.sync()
        }
        try {
            Files.move(
                temp.toPath(),
                target.toPath(),
                StandardCopyOption.ATOMIC_MOVE,
                StandardCopyOption.REPLACE_EXISTING,
            )
        } catch (e: AtomicMoveNotSupportedException) {
            Files.move(temp.toPath(), target.toPath(), StandardCopyOption.REPLACE_EXISTING)
        }
    }

    private companion object {
        const val ACTIVE_FILE = "active.json"
    }
}
