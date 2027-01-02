package com.srs.android.ime

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class EditorEpochTrackerTest {
    @Test
    fun sameFieldRestartKeepsTheEpoch() {
        val tracker = EditorEpochTracker()
        val first = tracker.onStartInput("com.example.app", fieldId = 42, restarting = false)
        // Compose/WebView restartInput: new InputConnection, same editor.
        assertEquals(first, tracker.onStartInput("com.example.app", 42, restarting = true))
        assertEquals(first, tracker.onStartInput("com.example.app", 42, restarting = true))
    }

    @Test
    fun nonRestartingStartAlwaysBumpsEvenForTheSameField() {
        val tracker = EditorEpochTracker()
        val first = tracker.onStartInput("com.example.app", 42, restarting = false)
        val second = tracker.onStartInput("com.example.app", 42, restarting = false)
        assertNotEquals(first, second)
        assertTrue(second > first)
    }

    @Test
    fun restartingWithADifferentPackageOrFieldBumps() {
        val tracker = EditorEpochTracker()
        val first = tracker.onStartInput("com.example.app", 42, restarting = false)
        val otherPackage = tracker.onStartInput("com.other.app", 42, restarting = true)
        assertTrue(otherPackage > first)
        val otherField = tracker.onStartInput("com.other.app", 7, restarting = true)
        assertTrue(otherField > otherPackage)
    }

    @Test
    fun nullEditorInfoNeverCountsAsTheSameEditor() {
        val tracker = EditorEpochTracker()
        val first = tracker.onStartInput(null, 0, restarting = false)
        val second = tracker.onStartInput(null, 0, restarting = true)
        assertTrue(second > first)
    }

    @Test
    fun firstRestartingStartWithNoPreviousEditorBumps() {
        val tracker = EditorEpochTracker()
        val first = tracker.onStartInput("com.example.app", 1, restarting = true)
        assertEquals(1L, first)
        assertEquals(tracker.epoch, first)
    }

    @Test
    fun finishAlwaysBumps() {
        val tracker = EditorEpochTracker()
        val first = tracker.onStartInput("com.example.app", 3, restarting = false)
        val finished = tracker.onFinishInput()
        assertTrue(finished > first)
        val next = tracker.onStartInput("com.example.app", 3, restarting = false)
        assertTrue(next > finished)
    }
}
