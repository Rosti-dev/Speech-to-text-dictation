package com.srs.android.overlay

import org.junit.Assert.assertEquals
import org.junit.Test

class BubbleGeometryTest {

    // Typical usable bounds: 0..1080 wide, 56px bubble (half = 28).
    private val size = 56
    private val left = 0
    private val right = 1080

    @Test
    fun snapLeftEdgeToHalfHiddenLeft() {
        assertEquals(left - 28, BubbleGeometry.snapX(0, size, left, right))
        // Dragged into the half allowance past the left edge snaps back to half hidden.
        assertEquals(left - 28, BubbleGeometry.snapX(left - 28, size, left, right))
        // Centre exactly on the left edge boundary (x + 28 == left + 28).
        assertEquals(left - 28, BubbleGeometry.snapX(left, size, left, right))
        // Just inside the edge (centre past the boundary) stays fully visible.
        assertEquals(left + 1, BubbleGeometry.snapX(left + 1, size, left, right))
    }

    @Test
    fun snapRightEdgeToHalfHiddenRight() {
        assertEquals(right - 28, BubbleGeometry.snapX(right - size, size, left, right))
        assertEquals(right - 28, BubbleGeometry.snapX(right - 20, size, left, right))
        // Centre exactly on the right edge boundary.
        assertEquals(right - 28, BubbleGeometry.snapX(right - 28, size, left, right))
    }

    @Test
    fun snapMiddleStaysFullyInside() {
        assertEquals(500, BubbleGeometry.snapX(500, size, left, right))
        // One pixel inside the left edge stays where it was dropped.
        assertEquals(left + 1, BubbleGeometry.snapX(left + 1, size, left, right))
        // One pixel before the right snap threshold stays inside.
        assertEquals(right - size - 1, BubbleGeometry.snapX(right - size - 1, size, left, right))
    }

    @Test
    fun dragClampAllowsHalfHiddenEdges() {
        assertEquals(left - 28, BubbleGeometry.clampX(-500, size, left, right))
        assertEquals(right - 28, BubbleGeometry.clampX(5000, size, left, right))
        assertEquals(400, BubbleGeometry.clampX(400, size, left, right))
        // A half-hidden position is preserved during drag/load.
        assertEquals(left - 28, BubbleGeometry.clampX(left - 28, size, left, right))
        assertEquals(right - 28, BubbleGeometry.clampX(right - 28, size, left, right))
    }

    @Test
    fun persistedHalfHiddenLoadIsAccepted() {
        // Saved left-half-hidden x = -size/2 survives restore.
        assertEquals(-28, BubbleGeometry.clampX(-28, size, left, right))
        // Saved right-half-hidden x = boundsRight - size/2 survives restore.
        assertEquals(right - 28, BubbleGeometry.clampX(right - 28, size, left, right))
        // A stale coordinate far outside the new bounds is pulled back in.
        assertEquals(left - 28, BubbleGeometry.clampX(-900, size, left, right))
        assertEquals(right - 28, BubbleGeometry.clampX(9000, size, left, right))
    }
}
