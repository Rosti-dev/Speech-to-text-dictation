package com.srs.android.overlay

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class BubbleDismissTest {

    @Test
    fun bottomClampedBubbleIsArmed() {
        // At the bottom clamp: top + height == boundsBottom (444 + 56 == 500).
        assertTrue(BubbleDismiss.isArmed(top = 444, height = 56, boundsBottom = 500, zonePx = 16))
    }

    @Test
    fun twentyDpAboveBottomIsNotArmed() {
        // 20dp above the bottom edge, outside the 16px dismiss zone.
        assertFalse(BubbleDismiss.isArmed(top = 424, height = 56, boundsBottom = 500, zonePx = 16))
    }

    @Test
    fun exactBoundaryIsArmed() {
        // top + height == boundsBottom - zonePx is exactly at the zone edge.
        assertTrue(BubbleDismiss.isArmed(top = 428, height = 56, boundsBottom = 500, zonePx = 16))
        assertFalse(BubbleDismiss.isArmed(top = 427, height = 56, boundsBottom = 500, zonePx = 16))
    }
}
