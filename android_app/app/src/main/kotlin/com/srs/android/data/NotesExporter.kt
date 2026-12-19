package com.srs.android.data

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.os.Environment
import android.provider.MediaStore
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/**
 * File and mail hand-off for notes. No network, no background work: every
 * function runs only when the user taps Export, Share or Email.
 *
 * "Export" writes a real Markdown file into the public Downloads folder via
 * MediaStore, which needs no storage permission on Android 10+. "Email" opens
 * the user's mail app with the Markdown in the body, which is the closest
 * thing to "mail them to myself" without configuring an account.
 *
 * "Share" sends the Markdown as plain text. It deliberately does not attach a
 * file through a FileProvider: a manifest provider is instantiated before
 * Application.onCreate in every process, including the keyboard's, so a
 * failure there would take the app and the IME down before any of our code
 * runs. The exported file in Downloads covers the attachment use case.
 */
object NotesExporter {

    private const val MIME = "text/plain"
    private const val SUBJECT = "VoxNote notes"

    private fun stamp(nowMs: Long): String =
        DateTimeFormatter.ofPattern("yyyyMMdd-HHmm")
            .format(Instant.ofEpochMilli(nowMs).atZone(ZoneId.systemDefault()))

    fun fileName(nowMs: Long): String = "VoxNote-notes-${stamp(nowMs)}.md"

    /** Saves notes Markdown to Downloads/VoxNote, returning the display name or null. */
    fun saveToDownloads(
        context: Context,
        markdown: String,
        nowMs: Long,
    ): String? = saveMarkdownToDownloads(context, markdown, nowMs, prefix = "VoxNote-notes")

    /** Saves Markdown to Downloads/VoxNote as `<prefix>-<stamp>.md`. */
    fun saveMarkdownToDownloads(
        context: Context,
        markdown: String,
        nowMs: Long,
        prefix: String = "VoxNote-notes",
    ): String? = saveTextToDownloads(
        context = context,
        content = markdown,
        name = "$prefix-${stamp(nowMs)}.md",
        mimeType = "text/markdown",
    )

    /** Saves the notes JSON export to Downloads/VoxNote. */
    fun saveNotesJsonToDownloads(
        context: Context,
        json: String,
        nowMs: Long,
    ): String? = saveTextToDownloads(
        context = context,
        content = json,
        name = "VoxNote-notes-${stamp(nowMs)}.json",
        mimeType = "application/json",
    )

    /** Saves the transcripts JSON export to Downloads/VoxNote. */
    fun saveTranscriptsJsonToDownloads(
        context: Context,
        json: String,
        nowMs: Long,
    ): String? = saveTextToDownloads(
        context = context,
        content = json,
        name = "VoxNote-transcripts-${stamp(nowMs)}.json",
        mimeType = "application/json",
    )

    /** Saves call diagnostics JSONL to Downloads/VoxNote (used from Settings only). */
    fun saveCallDiagnosticsToDownloads(
        context: Context,
        jsonLines: String,
        nowMs: Long,
    ): String? = saveTextToDownloads(
        context = context,
        content = jsonLines,
        name = "VoxNote-call-diagnostics-${stamp(nowMs)}.jsonl",
        mimeType = "text/plain",
    )

    private fun saveTextToDownloads(
        context: Context,
        content: String,
        name: String,
        mimeType: String,
    ): String? {
        var uri: android.net.Uri? = null
        return try {
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, name)
                put(MediaStore.Downloads.MIME_TYPE, mimeType)
                put(
                    MediaStore.Downloads.RELATIVE_PATH,
                    Environment.DIRECTORY_DOWNLOADS + "/VoxNote",
                )
            }
            val resolver = context.contentResolver
            val inserted = resolver.insert(
                MediaStore.Downloads.EXTERNAL_CONTENT_URI,
                values,
            ) ?: return null
            uri = inserted
            val stream = resolver.openOutputStream(inserted)
            if (stream == null) {
                // Do not leave an empty MediaStore row behind.
                runCatching { resolver.delete(inserted, null, null) }
                uri = null
                return null
            }
            stream.use {
                it.write(content.toByteArray(Charsets.UTF_8))
            }
            name
        } catch (e: Exception) {
            // A write failure (e.g. disk full) must not leave an empty row.
            uri?.let { row ->
                runCatching { context.contentResolver.delete(row, null, null) }
            }
            null
        }
    }

    /** Share sheet with the notes as plain text (no file attachment). */
    fun shareIntent(markdown: String): Intent =
        Intent(Intent.ACTION_SEND).apply {
            type = MIME
            putExtra(Intent.EXTRA_SUBJECT, SUBJECT)
            putExtra(Intent.EXTRA_TEXT, markdown)
        }

    /** Mail app with the Markdown in the body, no attachment. */
    fun emailIntent(markdown: String): Intent =
        Intent(Intent.ACTION_SENDTO, android.net.Uri.parse("mailto:")).apply {
            putExtra(Intent.EXTRA_SUBJECT, SUBJECT)
            putExtra(Intent.EXTRA_TEXT, markdown)
        }
}
