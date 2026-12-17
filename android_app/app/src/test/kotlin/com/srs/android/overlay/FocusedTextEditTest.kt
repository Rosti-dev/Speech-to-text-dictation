package com.srs.android.overlay

import org.junit.Assert.assertEquals
import org.junit.Test

class FocusedTextEditTest {

    @Test
    fun appendsToEmptyField() {
        val r = FocusedTextEdit.insert(null, -1, -1, "Hallo Welt")
        assertEquals("Hallo Welt", r.text)
        assertEquals(10, r.cursor)
    }

    @Test
    fun insertsAtCursorInTheMiddle() {
        val r = FocusedTextEdit.insert("Hello world", 6, 6, "big ")
        assertEquals("Hello big world", r.text)
        assertEquals(10, r.cursor)
    }

    @Test
    fun replacesSelectedText() {
        val r = FocusedTextEdit.insert("Hello old world", 6, 9, "new")
        assertEquals("Hello new world", r.text)
        assertEquals(9, r.cursor)
    }

    @Test
    fun handlesReversedSelection() {
        val r = FocusedTextEdit.insert("abcdef", 4, 1, "X")
        assertEquals("aXef", r.text)
        assertEquals(2, r.cursor)
    }

    @Test
    fun invalidSelectionAppendsInsteadOfOverwriting() {
        val r = FocusedTextEdit.insert("keep me", -1, -1, " more")
        assertEquals("keep me more", r.text)
        assertEquals(12, r.cursor)
    }

    @Test
    fun outOfRangeSelectionAppends() {
        val r = FocusedTextEdit.insert("abc", 99, 0, "d")
        assertEquals("abcd", r.text)
        assertEquals(4, r.cursor)
    }
}
