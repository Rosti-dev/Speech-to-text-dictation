package com.srs.android.audio

import java.io.File
import java.util.concurrent.atomic.AtomicInteger

/**
 * For streaming mode: emits one target File per "chunk window" the recorder
 * should write to. The pipeline signer then uploads each chunk as it lands
 * so the user sees transcription appear in near-real-time.
 *
 * Mirrors the desktop tray's chunkSeconds approach (see config.yaml) but on
 * the client side because the host's /asr is batch-only.
 */
class AudioChunker(private val dir: File, private val chunkSeconds: Int = 4) {
    private val counter = AtomicInteger(0)
    private val snapshotCounter = AtomicInteger(0)
    private val owner = java.util.UUID.randomUUID().toString()

    /** Returns the next chunk file, named by index to keep ordering visible. */
    fun next(): File {
        if (!dir.exists()) dir.mkdirs()
        val n = counter.incrementAndGet()
        return File(dir, "chunk_${owner}_${n.toString().padStart(4, '0')}.ogg")
    }

    /**
     * Returns a fresh snapshot file in the same directory
     * (`snapshot_0001.ogg`, ...). A new file per tick avoids overwrite races
     * between the recorder copy and the in-flight upload.
     */
    fun nextSnapshot(): File {
        if (!dir.exists()) dir.mkdirs()
        val n = snapshotCounter.incrementAndGet()
        return File(dir, "snapshot_${owner}_${n.toString().padStart(4, '0')}.ogg")
    }

    /** Reset the counters and remove stale chunk/snapshot files. */
    fun reset() = clean()

    /** All chunk files present so far, in order. */
    fun produced(): List<File> =
        dir.listFiles()?.sortedBy { it.name } ?: emptyList()

    /**
     * Clean the shared chunk folder between sessions. The recorder is a process
     * singleton, so no other pipeline can be capturing while this runs; removing
     * all snapshot/chunk files also clears leftovers from a previous crash or an
     * older app version.
     */
    fun clean() {
        counter.set(0)
        snapshotCounter.set(0)
        dir.listFiles { f ->
            f.isFile && f.extension == "ogg" &&
                (f.name.startsWith("chunk_") || f.name.startsWith("snapshot_"))
        }?.forEach { runCatching { it.delete() } }
    }
}
