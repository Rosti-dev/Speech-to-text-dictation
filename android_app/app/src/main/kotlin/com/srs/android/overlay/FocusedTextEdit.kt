package com.srs.android.overlay

/**
 * Pure text math for inserting a dictation transcript into an existing field.
 *
 * The accessibility service reads the focused field's text and selection
 * range, calls [insert], and writes the result back. Keeping this separate
 * from Android types makes the edge cases (empty field, cursor in the middle,
 * selected text, reversed selection, missing selection) unit testable.
 */
internal object FocusedTextEdit {

    data class Result(val text: String, val cursor: Int)

    fun insert(
        existing: String?,
        selectionStart: Int,
        selectionEnd: Int,
        insert: String,
    ): Result {
        val base = existing.orEmpty()
        val len = base.length
        val hasSelection = selectionStart in 0..len && selectionEnd in 0..len
        val from: Int
        val to: Int
        if (hasSelection) {
            from = minOf(selectionStart, selectionEnd)
            to = maxOf(selectionStart, selectionEnd)
        } else {
            // No usable cursor position: append at the end rather than
            // overwriting existing content.
            from = len
            to = len
        }
        val result = base.substring(0, from) + insert + base.substring(to)
        return Result(result, from + insert.length)
    }
}
