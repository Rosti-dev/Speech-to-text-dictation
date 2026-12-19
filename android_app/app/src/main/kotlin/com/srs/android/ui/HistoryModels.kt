package com.srs.android.ui

import com.srs.android.data.TranscriptEntry

/**
 * One row in the transcript list. A meeting is several segments that belong
 * together, so it is shown as one card with the parts in chronological order
 * instead of a dozen separate entries.
 */
internal sealed interface HistoryListItem {
    data class Single(val entry: TranscriptEntry) : HistoryListItem
    data class Group(val id: String, val entries: List<TranscriptEntry>) : HistoryListItem
}

internal fun keyOf(item: HistoryListItem): String = when (item) {
    is HistoryListItem.Single -> "entry_${item.entry.id}"
    is HistoryListItem.Group -> "group_${item.id}"
}

/**
 * Collapse entries that share a [TranscriptEntry.groupId]. [entries] is
 * newest-first, so the first time a group is seen is its newest segment; the
 * group is placed there and its parts are returned in chronological order.
 */
internal fun buildHistoryList(entries: List<TranscriptEntry>): List<HistoryListItem> {
    val out = mutableListOf<HistoryListItem>()
    val done = mutableSetOf<String>()
    for (entry in entries) {
        val group = entry.groupId
        if (group == null) {
            out.add(HistoryListItem.Single(entry))
            continue
        }
        if (!done.add(group)) continue
        val parts = entries.filter { it.groupId == group }.sortedBy { it.id }
        out.add(HistoryListItem.Group(group, parts))
    }
    return out
}
