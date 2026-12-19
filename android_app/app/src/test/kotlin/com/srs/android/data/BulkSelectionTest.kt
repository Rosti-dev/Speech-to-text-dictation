package com.srs.android.data

import com.srs.android.ui.HistoryListItem
import com.srs.android.ui.buildHistoryList
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.LocalDate
import java.time.ZoneId

class BulkSelectionTest {

    private val now = 1_000_000_000_000L
    private val utc = ZoneId.of("UTC")

    @Test
    fun `rolling presets include exact boundary and now`() {
        assertEquals(86_400_000L, DAY_MS)
        val presets = listOf(
            DatePreset.LAST_24H to 1L,
            DatePreset.LAST_7D to 7L,
            DatePreset.LAST_30D to 30L,
            DatePreset.LAST_90D to 90L,
        )
        for ((preset, days) in presets) {
            val window = days * DAY_MS
            assertTrue("$preset exact boundary included", BulkSelection.matchesPreset(now - window, preset, now, utc))
            assertFalse("$preset 1ms before boundary excluded", BulkSelection.matchesPreset(now - window - 1, preset, now, utc))
            assertTrue("$preset now included", BulkSelection.matchesPreset(now, preset, now, utc))
            assertTrue("$preset future timestamp included", BulkSelection.matchesPreset(now + 5_000, preset, now, utc))
        }
    }

    @Test
    fun `all preset matches every timestamp`() {
        assertTrue(BulkSelection.matchesPreset(Long.MIN_VALUE, DatePreset.ALL, now, utc))
        assertTrue(BulkSelection.matchesPreset(now, DatePreset.ALL, now, utc))
        assertTrue(BulkSelection.matchesPreset(Long.MAX_VALUE, DatePreset.ALL, now, utc))
    }

    @Test
    fun `custom range covers whole local days in zone`() {
        val zone = ZoneId.of("Europe/Berlin")
        val from = LocalDate.of(2024, 3, 10)
        val to = LocalDate.of(2024, 3, 11)
        val start = from.atStartOfDay(zone).toInstant().toEpochMilli()
        val endExclusive = to.plusDays(1).atStartOfDay(zone).toInstant().toEpochMilli()
        assertTrue(BulkSelection.matchesPreset(start, DatePreset.CUSTOM, now, zone, from, to))
        assertFalse(BulkSelection.matchesPreset(start - 1, DatePreset.CUSTOM, now, zone, from, to))
        assertTrue(BulkSelection.matchesPreset(endExclusive - 1, DatePreset.CUSTOM, now, zone, from, to))
        assertFalse(BulkSelection.matchesPreset(endExclusive, DatePreset.CUSTOM, now, zone, from, to))
    }

    @Test
    fun `custom range rejects invalid or missing dates`() {
        val from = LocalDate.of(2024, 5, 10)
        val to = LocalDate.of(2024, 5, 11)
        assertFalse(BulkSelection.matchesPreset(now, DatePreset.CUSTOM, now, utc, from = to, to = from))
        assertFalse(BulkSelection.matchesPreset(now, DatePreset.CUSTOM, now, utc, from = from, to = null))
        assertFalse(BulkSelection.matchesPreset(now, DatePreset.CUSTOM, now, utc, from = null, to = to))
        assertFalse(BulkSelection.matchesPreset(now, DatePreset.CUSTOM, now, utc))
    }

    @Test
    fun `note timestamp prefers call start for call notes`() {
        val plain = NoteEntry(id = 1, text = "n", createdAtMs = 1000, updatedAtMs = 1000)
        val call = NoteEntry(
            id = 2,
            text = "c",
            createdAtMs = 2000,
            updatedAtMs = 2000,
            callGroupId = "call",
            callStartedAtMs = 500,
        )
        assertEquals(1000L, BulkSelection.noteTimestamp(plain))
        assertEquals(500L, BulkSelection.noteTimestamp(call))
        assertEquals(2000L, BulkSelection.noteTimestamp(call.copy(callStartedAtMs = null)))
    }

    @Test
    fun `select history ids handles single rows`() {
        val singleOld = TranscriptEntry(
            id = 1,
            text = "old",
            createdAtMs = now - 2 * DAY_MS,
            language = "auto",
            deviceName = "",
        )
        val singleNew = TranscriptEntry(
            id = 2,
            text = "new",
            createdAtMs = now - 1_000,
            language = "auto",
            deviceName = "",
        )
        val rows = buildHistoryList(listOf(singleNew, singleOld))
        assertEquals(setOf(2L), BulkSelection.selectHistoryIds(rows, DatePreset.LAST_24H, now, utc))
        assertEquals(setOf(1L, 2L), BulkSelection.selectHistoryIds(rows, DatePreset.ALL, now, utc))
    }

    @Test
    fun `group representative is first part and selecting group returns all ids`() {
        // Parts are sorted by id; id 10 is the first part with the newer
        // timestamp (inside 24h), id 11 is older (outside 24h).
        val partFirst = TranscriptEntry(
            id = 10,
            text = "a",
            createdAtMs = now - 1_000,
            language = "auto",
            deviceName = "",
            groupId = "g",
        )
        val partSecond = TranscriptEntry(
            id = 11,
            text = "b",
            createdAtMs = now - 3 * DAY_MS,
            language = "auto",
            deviceName = "",
            groupId = "g",
        )
        val rows = buildHistoryList(listOf(partFirst, partSecond))
        assertEquals(1, rows.size)
        val group = rows.single() as HistoryListItem.Group
        assertEquals(now - 1_000, BulkSelection.historyRowTimestamp(group))
        assertEquals(listOf(10L, 11L), BulkSelection.historyRowIds(group))
        // The representative is inside the window, so the whole group is
        // selected even though one part is older than the window.
        assertEquals(setOf(10L, 11L), BulkSelection.selectHistoryIds(rows, DatePreset.LAST_24H, now, utc))
    }

    @Test
    fun `group follows representative even when another part is in range`() {
        val zone = ZoneId.of("UTC")
        val day = LocalDate.of(2024, 1, 10)
        val rangeStart = day.atStartOfDay(zone).toInstant().toEpochMilli()
        val inRange = rangeStart + 60_000
        val afterRange = rangeStart + 2 * DAY_MS
        // First part by id is newer than the custom range, second part is in
        // it: the group still follows the representative (not selected).
        val firstPart = TranscriptEntry(
            id = 1,
            text = "late",
            createdAtMs = afterRange,
            language = "auto",
            deviceName = "",
            groupId = "g",
        )
        val secondPart = TranscriptEntry(
            id = 2,
            text = "in range",
            createdAtMs = inRange,
            language = "auto",
            deviceName = "",
            groupId = "g",
        )
        val rows = buildHistoryList(listOf(firstPart, secondPart))
        assertEquals(afterRange, BulkSelection.historyRowTimestamp(rows.single()))
        assertEquals(emptySet<Long>(), BulkSelection.selectHistoryIds(rows, DatePreset.CUSTOM, now, zone, day, day))
    }

    @Test
    fun `select note ids uses display timestamps for notes and calls`() {
        val plainInside = NoteEntry(
            id = 1,
            text = "p",
            createdAtMs = now - 1_000,
            updatedAtMs = now - 1_000,
        )
        val plainOutside = NoteEntry(
            id = 2,
            text = "p2",
            createdAtMs = now - 10 * DAY_MS,
            updatedAtMs = now - 10 * DAY_MS,
        )
        // Call notes use callStartedAtMs when present.
        val callStartInside = NoteEntry(
            id = 3,
            text = "c",
            createdAtMs = now - 10 * DAY_MS,
            updatedAtMs = now - 10 * DAY_MS,
            callGroupId = "c1",
            callStartedAtMs = now - 1_000,
        )
        val callStartOutside = NoteEntry(
            id = 4,
            text = "c2",
            createdAtMs = now - 1_000,
            updatedAtMs = now - 1_000,
            callGroupId = "c2",
            callStartedAtMs = now - 10 * DAY_MS,
        )
        val notes = listOf(plainInside, plainOutside, callStartInside, callStartOutside)
        assertEquals(setOf(1L, 3L), BulkSelection.selectNoteIds(notes, DatePreset.LAST_24H, now, utc))
        assertEquals(setOf(1L, 2L, 3L, 4L), BulkSelection.selectNoteIds(notes, DatePreset.ALL, now, utc))
    }
}
