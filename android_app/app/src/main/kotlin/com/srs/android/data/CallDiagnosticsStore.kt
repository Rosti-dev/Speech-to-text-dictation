package com.srs.android.data

import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.Files
import java.nio.file.StandardCopyOption

/**
 * Persistent, local-only call diagnostics (JSON Lines).
 *
 * Written for every phone/VoIP call, with extra fields for WhatsApp-style
 * calls: audio mode, foreground package changes, bounded call-screen text
 * candidates (never editable/password fields), CallLog rows and the identity
 * decision. This data exists so WhatsApp call support can be polished from a
 * real test call; it is never sent automatically. Copy/Export only happens
 * when the user taps the buttons in Settings.
 *
 * The file is capped at roughly [maxBytes]; when it grows past the cap the
 * oldest lines are dropped and only the newest [KEEP_LINES] are kept.
 */
class CallDiagnosticsStore(
    private val directory: File,
    private val maxBytes: Long = 512L * 1024,
) {
    private val file = File(directory, "call_diagnostics.jsonl")

    @Synchronized
    fun append(event: String, fields: JSONObject.() -> Unit = {}) {
        try {
            val obj = JSONObject()
            obj.put("ts", System.currentTimeMillis())
            obj.put("event", event)
            obj.fields()
            directory.mkdirs()
            if (file.isFile && file.length() > maxBytes) trimLocked()
            FileOutputStream(file, true).use { stream ->
                stream.write((obj.toString() + "\n").toByteArray(Charsets.UTF_8))
            }
        } catch (_: Exception) {
            // Diagnostics must never break a call recording.
        }
    }

    @Synchronized
    fun loadText(): String = try {
        if (file.isFile) file.readText(Charsets.UTF_8) else ""
    } catch (_: Exception) {
        ""
    }

    @Synchronized
    fun sizeBytes(): Long = try { if (file.isFile) file.length() else 0L } catch (_: Exception) { 0L }

    @Synchronized
    fun lineCount(): Int = try {
        if (file.isFile) file.readLines(Charsets.UTF_8).count { it.isNotBlank() } else 0
    } catch (_: Exception) {
        0
    }

    @Synchronized
    fun clear() {
        runCatching { file.delete() }
    }

    private fun trimLocked() {
        val keep = file.readLines(Charsets.UTF_8).filter { it.isNotBlank() }.takeLast(KEEP_LINES)
        val temp = File(file.parentFile, "${file.name}.tmp")
        FileOutputStream(temp).use { stream ->
            keep.forEach { line ->
                stream.write(line.toByteArray(Charsets.UTF_8))
                stream.write('\n'.code)
            }
            stream.flush()
            stream.fd.sync()
        }
        try {
            Files.move(
                temp.toPath(),
                file.toPath(),
                StandardCopyOption.ATOMIC_MOVE,
                StandardCopyOption.REPLACE_EXISTING,
            )
        } catch (e: AtomicMoveNotSupportedException) {
            Files.move(temp.toPath(), file.toPath(), StandardCopyOption.REPLACE_EXISTING)
        }
    }

    private companion object {
        const val KEEP_LINES = 200
    }
}
