package com.srs.android.overlay

/** Pure hit math for dragging the floating bubble down to turn it off. */
internal object BubbleDismiss {
    /** Armed only when the bubble was dragged all the way to the usable bottom edge. */
    fun isArmed(top: Int, height: Int, boundsBottom: Int, zonePx: Int): Boolean =
        top + height >= boundsBottom - zonePx
}
