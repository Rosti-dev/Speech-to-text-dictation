package com.srs.android.data

import com.srs.android.ui.HistoryListItem
import java.time.LocalDate
import java.time.ZoneId

/** Quick date filters offered by the multi-select bars. */
enum class DatePreset { LAST_24H, LAST_7D, LAST_30D, LAST_90D, CUSTOM, ALL }

internal const val DAY_MS = 86_400_000L

/** Pure selection rules shared by the History and Notes multi-select bars. */
object BulkSelection {

    /**
     * Whether [timestampMs] falls into the window described by [preset].
     *
     * Rolling presets (`LAST_*`) are measured back from the captured [nowMs].
     * `CUSTOM` covers whole local days in [zone], inclusive of both [from] and
     * [to]; an invalid or incomplete range matches nothing. [nowMs], [zone] and
     * the range are parameters so tests are deterministic.
     */
    fun matchesPreset(
        timestampMs: Long,
        preset: DatePreset,
        nowMs: Long,
        zone: ZoneId,
        from: LocalDate? = null,
        to: LocalDate? = null,
    ): Boolean = when (preset) {
        DatePreset.LAST_24H -> timestampMs >= nowMs - DAY_MS
        DatePreset.LAST_7D -> timestampMs >= nowMs - 7 * DAY_MS
        DatePreset.LAST_30D -> timestampMs >= nowMs - 30 * DAY_MS
        DatePreset.LAST_90D -> timestampMs >= nowMs - 90 * DAY_MS
        DatePreset.ALL -> true
        DatePreset.CUSTOM -> {
            if (from == null || to == null || from.isAfter(to)) {
                false
            } else {
                val start = from.atStartOfDay(zone).toInstant().toEpochMilli()
                val endExclusive = to.plusDays(1).atStartOfDay(zone).toInstant().toEpochMilli()
                timestampMs >= start && timestampMs < endExclusive
            }
        }
    }

    /** Timestamp that represents a History row: its own entry or the group start. */
    internal fun historyRowTimestamp(item: HistoryListItem): Long = when (item) {
        is HistoryListItem.Single -> item.entry.createdAtMs
        is HistoryListItem.Group -> item.entries.firstOrNull()?.createdAtMs ?: 0L
    }

    /** All transcript ids covered by a History row (a meeting includes every part). */
    internal fun historyRowIds(item: HistoryListItem): List<Long> = when (item) {
        is HistoryListItem.Single -> listOf(item.entry.id)
        is HistoryListItem.Group -> item.entries.map { it.id }
    }

    /** Union of ids of every History row matching [preset]. */
    internal fun selectHistoryIds(
        rows: List<HistoryListItem>,
        preset: DatePreset,
        nowMs: Long,
        zone: ZoneId,
        from: LocalDate? = null,
        to: LocalDate? = null,
    ): Set<Long> = rows
        .filter { matchesPreset(historyRowTimestamp(it), preset, nowMs, zone, from, to) }
        .flatMap { historyRowIds(it) }
        .toSet()

    /** Timestamp a note is displayed and exported by (call start when present). */
    fun noteTimestamp(note: NoteEntry): Long = note.callStartedAtMs ?: note.createdAtMs

    /** Ids of every note matching [preset] (works for Notes and Calls tabs). */
    fun selectNoteIds(
        notes: List<NoteEntry>,
        preset: DatePreset,
        nowMs: Long,
        zone: ZoneId,
        from: LocalDate? = null,
        to: LocalDate? = null,
    ): Set<Long> = notes
        .filter { matchesPreset(noteTimestamp(it), preset, nowMs, zone, from, to) }
        .map { it.id }
        .toSet()
}
