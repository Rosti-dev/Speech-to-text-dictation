package com.srs.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class DebugLogShipperTest {
    @Test
    fun sequenceNumbersAreMonotonicAcrossRingRollover() {
        val log = DebugLog()
        for (i in 1..205) log.log(DebugLog.Tag.APP, "entry $i")
        val entries = log.events.value
        // The ring keeps only the newest 200 entries ...
        assertEquals(200, entries.size)
        assertEquals("entry 6", entries.first().message)
        assertEquals("entry 205", entries.last().message)
        // ... but sequence numbers keep increasing instead of restarting.
        assertEquals(6L, entries.first().seq)
        assertEquals(205L, entries.last().seq)
        assertEquals(entries.map { it.seq }.sorted(), entries.map { it.seq })
    }

    @Test
    fun clearKeepsSequenceNumbersIncreasing() {
        val log = DebugLog()
        log.log(DebugLog.Tag.APP, "one")
        log.log(DebugLog.Tag.APP, "two")
        val before = log.events.value.last().seq
        log.clear()
        assertTrue(log.events.value.isEmpty())
        log.log(DebugLog.Tag.APP, "three")
        assertEquals(before + 1, log.events.value.single().seq)
    }

    @Test
    fun freshEntriesKeepsShippingAfterTheRingWraps() {
        fun entry(seq: Long) = DebugLog.Entry(seq, seq, DebugLog.Tag.APP, "e$seq")
        val full = (1L..200L).map(::entry)
        // Initial start: everything in the ring is new.
        assertEquals(200, LogShipper.freshEntries(full, 0L).size)
        // Cursor at the newest sequence: nothing new yet.
        assertTrue(LogShipper.freshEntries(full, 200L).isEmpty())
        // The ring wraps (entry 1 rolled off, 201 appended) and the old
        // index-based cursor would see nothing: sequence filtering still
        // finds exactly the new entry.
        val wrapped = (2L..201L).map(::entry)
        assertEquals(listOf(201L), LogShipper.freshEntries(wrapped, 200L).map { it.seq })
        // A cleared log replays nothing; the next logged entry has a higher seq.
        assertTrue(LogShipper.freshEntries(emptyList(), 201L).isEmpty())
        assertEquals(listOf(202L), LogShipper.freshEntries(listOf(entry(202L)), 201L).map { it.seq })
    }

    @Test
    fun removeSentDropsOnlyTheSentSequenceAfterOverflowTrim() {
        fun entry(seq: Long) = DebugLog.Entry(seq, seq, DebugLog.Tag.APP, "e$seq")
        val queue = ArrayDeque((1L..5L).map(::entry))
        // The overflow trim dropped entry 1 while entry 2 was in flight.
        queue.removeFirst()
        assertTrue(LogShipper.removeSent(queue, 2L))
        assertEquals(listOf(3L, 4L, 5L), queue.map { it.seq })
        // An entry already trimmed away is not there to remove: no wrong entry
        // (the current head) may be dropped instead.
        assertFalse(LogShipper.removeSent(queue, 1L))
        assertEquals(listOf(3L, 4L, 5L), queue.map { it.seq })
    }
}
