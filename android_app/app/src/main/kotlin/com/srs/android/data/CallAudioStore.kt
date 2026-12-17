package com.srs.android.data

import java.io.File
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.Files
import java.nio.file.StandardCopyOption

/**
 * Persistent copies of phone-call audio.
 *
 * Call capture is already compressed: OGG/Opus mono at 32 kbps is about
 * 240 KB per minute (roughly 14 MB per hour). Each completed call segment is
 * copied here before transcription so the recording survives the normal
 * pending-audio deletion. Files are keyed by call id and request id, which
 * makes retention idempotent when a segment is retried or recovered.
 */
class CallAudioStore(
    private val filesDir: File,
    private val maxBytesPerCall: Long = DEFAULT_MAX_BYTES_PER_CALL,
) {
    companion object {
        const val DIR_NAME = "call_audio"
        /** Retain at most ~4.4 hours of 32 kbps Opus per call. */
        const val DEFAULT_MAX_BYTES_PER_CALL = 64L * 1024 * 1024
    }

    data class Retained(val relativePath: String, val bytes: Long)

    private val root = File(filesDir, DIR_NAME)

    /**
     * Copy [source] into call_audio/<callId>/seg_<index>_<requestId>.ogg.
     * Returns null when there is nothing to retain, the per-call cap is
     * reached, or the copy fails. An already retained segment is returned
     * unchanged (retries never duplicate files).
     */
    @Synchronized
    fun retain(
        callId: String,
        requestId: String,
        segmentIndex: Int?,
        source: File,
    ): Retained? {
        if (!source.isFile || source.length() <= 0L) return null
        val safeCall = safeName(callId)
        val safeRequest = safeName(requestId)
        val dir = File(root, safeCall)
        val indexPart = segmentIndex?.toString()?.padStart(4, '0') ?: "x"
        val dest = File(dir, "seg_${indexPart}_$safeRequest.ogg")
        val relative = "$DIR_NAME/$safeCall/${dest.name}"
        if (dest.isFile && dest.length() == source.length()) {
            return Retained(relative, dest.length())
        }
        val existingBytes = dir.listFiles()
            ?.filter { it.isFile && it.name != dest.name && it.name != "${dest.name}.part" }
            ?.sumOf { it.length() } ?: 0L
        if (existingBytes + source.length() > maxBytesPerCall) return null
        if (!dir.isDirectory && !dir.mkdirs()) return null
        val temp = File(dir, "${dest.name}.part")
        return try {
            source.inputStream().use { input ->
                temp.outputStream().use { output ->
                    input.copyTo(output, bufferSize = 64 * 1024)
                    output.flush()
                    output.fd.sync()
                }
            }
            try {
                Files.move(
                    temp.toPath(),
                    dest.toPath(),
                    StandardCopyOption.ATOMIC_MOVE,
                    StandardCopyOption.REPLACE_EXISTING,
                )
            } catch (e: AtomicMoveNotSupportedException) {
                Files.move(
                    temp.toPath(),
                    dest.toPath(),
                    StandardCopyOption.REPLACE_EXISTING,
                )
            }
            Retained(relative, dest.length())
        } catch (e: Exception) {
            runCatching { temp.delete() }
            null
        }
    }

    /** Resolve a stored relative path (for example call_audio/<id>/seg_...ogg). */
    fun resolve(relativePath: String): File? {
        if (relativePath.isBlank()) return null
        val rootCanonical = runCatching { root.canonicalFile }.getOrNull() ?: return null
        val file = File(filesDir, relativePath)
        val canonical = runCatching { file.canonicalFile }.getOrNull() ?: return null
        return if (canonical.path.startsWith(rootCanonical.path + File.separator)) file else null
    }

    fun existing(vararg relativePaths: String): List<File> =
        relativePaths.mapNotNull { rel -> resolve(rel)?.takeIf { it.isFile && it.length() > 0L } }

    fun totalBytes(relativePaths: Iterable<String>): Long =
        relativePaths.sumOf { rel -> resolve(rel)?.takeIf { it.isFile }?.length() ?: 0L }

    @Synchronized
    fun deleteCall(callId: String) {
        runCatching { File(root, safeName(callId)).deleteRecursively() }
    }

    /** Remove the retained copy of one segment (forgotten from History pending). */
    @Synchronized
    fun deleteSegment(callId: String, requestId: String): List<String> {
        val safeCall = safeName(callId)
        val suffix = "_${safeName(requestId)}.ogg"
        val dir = File(root, safeCall)
        val removed = ArrayList<String>()
        dir.listFiles()?.forEach { f ->
            if (f.isFile && f.name.endsWith(suffix) && f.delete()) {
                removed.add("$DIR_NAME/$safeCall/${f.name}")
            }
        }
        return removed
    }

    @Synchronized
    fun deleteAll() {
        runCatching { root.deleteRecursively() }
    }

    /** Remove call_audio directories whose callId has no metadata/note owner. */
    @Synchronized
    fun pruneOrphans(validCallIds: Set<String>): Int {
        if (!root.isDirectory) return 0
        val valid = validCallIds.map { safeName(it) }.toSet()
        var removed = 0
        root.listFiles()?.forEach { entry ->
            if (entry.name !in valid && entry.deleteRecursively()) removed++
        }
        return removed
    }

    @Synchronized
    fun totalBytes(): Long =
        root.walkTopDown().filter { it.isFile && !it.name.endsWith(".part") }.sumOf { it.length() }

    @Synchronized
    fun totalFileCount(): Int =
        root.walkTopDown().count { it.isFile && !it.name.endsWith(".part") }

    private fun safeName(raw: String): String =
        raw.trim().replace(Regex("[^A-Za-z0-9._-]"), "_").ifBlank { "unknown" }
}
