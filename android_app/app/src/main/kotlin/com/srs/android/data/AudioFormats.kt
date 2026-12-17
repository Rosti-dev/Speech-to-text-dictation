package com.srs.android.data

/**
 * Container/extension handling for imported media.
 *
 * The host decodes by content (libsndfile first, then ffmpeg for everything
 * else), so video containers work too: an MP4/MKV upload is decoded from its
 * audio track. What the client must get right:
 *
 *  - the durable job keeps the REAL extension, because the host uses the
 *    upload filename suffix when it spills a large upload to disk (the ffmpeg
 *    decode then gets a matching container hint);
 *  - SAF display names frequently have no extension, so the MIME type is the
 *    fallback source of truth;
 *  - imports always use the long-timeout upload path, independent of format.
 */
object AudioFormats {

    /** Picker filter: audio containers, video containers (mp4/mkv/…) and
     *  provider files with an unknown/empty MIME type. */
    val IMPORT_MIME_TYPES = arrayOf("audio/*", "video/*", "application/octet-stream")

    /** MIME type -> container extension. */
    private val MIME_EXTENSIONS = mapOf(
        "audio/ogg" to "ogg",
        "application/ogg" to "ogg",
        "audio/opus" to "opus",
        "audio/mpeg" to "mp3",
        "audio/mp3" to "mp3",
        "audio/mp4" to "m4a",
        "audio/x-m4a" to "m4a",
        "audio/wav" to "wav",
        "audio/x-wav" to "wav",
        "audio/wave" to "wav",
        "audio/flac" to "flac",
        "audio/x-flac" to "flac",
        "audio/aac" to "aac",
        "audio/webm" to "webm",
        "video/mp4" to "mp4",
        "video/x-matroska" to "mkv",
        "video/matroska" to "mkv",
        "video/webm" to "webm",
        "video/quicktime" to "mov",
        "video/x-msvideo" to "avi",
        "video/3gpp" to "3gp",
        "video/x-ms-wmv" to "wmv",
    )

    /** Container extension -> multipart content type. */
    private val MEDIA_TYPES = mapOf(
        "ogg" to "audio/ogg",
        "opus" to "audio/opus",
        "mp3" to "audio/mpeg",
        "m4a" to "audio/mp4",
        "wav" to "audio/wav",
        "flac" to "audio/flac",
        "aac" to "audio/aac",
        "webm" to "audio/webm",
        "mp4" to "video/mp4",
        "mkv" to "video/x-matroska",
        "mov" to "video/quicktime",
        "avi" to "video/x-msvideo",
        "3gp" to "video/3gpp",
        "wmv" to "video/x-ms-wmv",
    )

    /** Fallback when neither name nor MIME type identifies the container. */
    const val UNKNOWN_EXTENSION = "bin"

    /**
     * Resolve the container extension. The file name wins (it is the strongest
     * signal); otherwise the MIME type is mapped; otherwise "bin" - the host
     * still sniffs the content.
     */
    fun extensionFor(displayName: String?, mimeType: String? = null): String {
        val fromName = displayName
            ?.substringAfterLast('.', "")
            ?.lowercase()
            ?.takeIf { it.isNotEmpty() && it.length <= 10 && it.all(Char::isLetterOrDigit) }
        if (fromName != null) return fromName
        val mime = mimeType?.substringBefore(';')?.trim()?.lowercase()
        if (mime != null) MIME_EXTENSIONS[mime]?.let { return it }
        return UNKNOWN_EXTENSION
    }

    /** Multipart content type for a container extension. */
    fun mediaTypeFor(extension: String): String =
        MEDIA_TYPES[extension.lowercase()] ?: "application/octet-stream"

    /** Human-readable container name for the UI. */
    fun labelFor(extension: String): String = when (extension.lowercase()) {
        "mp4" -> "MP4 video"
        "mkv" -> "MKV video"
        "mov" -> "MOV video"
        "avi" -> "AVI video"
        "webm" -> "WebM"
        "ogg" -> "OGG audio"
        "opus" -> "Opus audio"
        "mp3" -> "MP3 audio"
        "m4a" -> "M4A audio"
        "wav" -> "WAV audio"
        "flac" -> "FLAC audio"
        "aac" -> "AAC audio"
        "3gp" -> "3GP"
        "wmv" -> "WMV"
        else -> extension.uppercase()
    }
}
