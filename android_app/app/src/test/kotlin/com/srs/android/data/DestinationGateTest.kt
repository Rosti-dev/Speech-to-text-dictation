package com.srs.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pure JVM tests for the fail-closed Host PC destination gate shared by the
 * settings, UI, IME, pipeline, meeting recorder and pending store.
 */
class DestinationGateTest {

    @Test
    fun `live host answer wins over the remembered grant`() {
        assertTrue(DestinationGate.hostAllowed(liveAllowed = true, rememberedGrant = false))
        assertFalse(DestinationGate.hostAllowed(liveAllowed = false, rememberedGrant = true))
    }

    @Test
    fun `no live host answer falls back to the remembered grant`() {
        assertTrue(DestinationGate.hostAllowed(liveAllowed = null, rememberedGrant = true))
        assertFalse(DestinationGate.hostAllowed(liveAllowed = null, rememberedGrant = false))
    }

    @Test
    fun `effective destination falls back to phone only for host when denied`() {
        assertEquals("host", DestinationGate.effectiveDestination("host", hostAllowed = true))
        assertEquals("phone", DestinationGate.effectiveDestination("host", hostAllowed = false))
        assertEquals("phone", DestinationGate.effectiveDestination("phone", hostAllowed = true))
        assertEquals("phone", DestinationGate.effectiveDestination("phone", hostAllowed = false))
        assertEquals("notes", DestinationGate.effectiveDestination("notes", hostAllowed = true))
        assertEquals("notes", DestinationGate.effectiveDestination("notes", hostAllowed = false))
    }

    @Test
    fun `remote keys are only allowed when the effective destination is host`() {
        assertTrue(DestinationGate.remoteKeysAllowed("host", hostAllowed = true))
        assertFalse(DestinationGate.remoteKeysAllowed("host", hostAllowed = false))
        assertFalse(DestinationGate.remoteKeysAllowed("phone", hostAllowed = true))
        assertFalse(DestinationGate.remoteKeysAllowed("notes", hostAllowed = true))
        assertFalse(DestinationGate.remoteKeysAllowed("notes", hostAllowed = false))
    }

    @Test
    fun `host uploads are gated but phone and notes jobs always upload`() {
        assertTrue(DestinationGate.hostUploadAllowed("host", allowHost = true))
        assertFalse(DestinationGate.hostUploadAllowed("host", allowHost = false))
        assertTrue(DestinationGate.hostUploadAllowed("phone", allowHost = false))
        assertTrue(DestinationGate.hostUploadAllowed("notes", allowHost = false))
        assertTrue(DestinationGate.hostUploadAllowed("phone", allowHost = true))
        assertTrue(DestinationGate.hostUploadAllowed("notes", allowHost = true))
    }
}
