package com.srs.android.data

object TranscriptText {
    private val fillers = Regex("(?u)(?<![\\p{L}\\p{N}])(?:uh+|uhm+|äh+|ähm+|hmm+)(?![\\p{L}\\p{N}])", RegexOption.IGNORE_CASE)
    fun clean(text: String, enabled: Boolean): String = if (!enabled) text
        else fillers.replace(text, "").replace(Regex(" {2,}"), " ").trim()

    /** Never replay a streamed prefix, including when the final revises it. */
    fun remainder(final: String, prefix: String): String? =
        if (final.startsWith(prefix)) final.substring(prefix.length) else null

    /** Preserve every character, including spaces/URLs and UTF-16 pairs. */
    fun chunks(text: String, maxSize: Int = 50): List<String> {
        require(maxSize >= 2)
        val chunks = mutableListOf<String>()
        var start = 0
        while (start < text.length) {
            var end = minOf(start + maxSize, text.length)
            if (end < text.length) {
                val space = text.lastIndexOf(' ', end - 1)
                if (space >= start) end = space + 1
                if (Character.isHighSurrogate(text[end - 1]) && Character.isLowSurrogate(text[end])) end--
            }
            chunks.add(text.substring(start, end))
            start = end
        }
        return chunks
    }
}
