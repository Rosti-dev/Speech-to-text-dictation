package com.srs.android.overlay

/** Pure horizontal geometry for the floating bubble, including half-hidden edge resting. */
internal object BubbleGeometry {

    /**
     * Clamps x while dragging or restoring from prefs. The bubble may rest half
     * hidden past either edge: the range is [left - size/2, right - size/2].
     */
    fun clampX(x: Int, size: Int, boundsLeft: Int, boundsRight: Int): Int {
        val half = size / 2
        val min = boundsLeft - half
        val max = maxOf(min, boundsRight - half)
        return x.coerceIn(min, max)
    }

    /**
     * Snaps a released bubble to the half-hidden left or right rest position
     * when its centre is in the outer half at that edge; otherwise keeps it
     * fully inside the usable bounds.
     */
    fun snapX(x: Int, size: Int, boundsLeft: Int, boundsRight: Int): Int {
        val half = size / 2
        val center = x + half
        return when {
            center <= boundsLeft + half -> boundsLeft - half
            center >= boundsRight - half -> boundsRight - half
            else -> x.coerceIn(boundsLeft, maxOf(boundsLeft, boundsRight - size))
        }
    }
}
