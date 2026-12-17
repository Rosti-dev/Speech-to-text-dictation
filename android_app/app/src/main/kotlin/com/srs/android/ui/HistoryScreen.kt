package com.srs.android.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.outlined.ContentCopy
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.NoteAdd
import androidx.compose.material3.*
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.srs.android.R
import com.srs.android.data.AudioFormats
import com.srs.android.data.PendingStore
import com.srs.android.data.PendingStore.PendingItem
import com.srs.android.data.TranscriptEntry
import kotlinx.coroutines.launch
import java.text.DateFormat
import java.util.Date
import java.util.Locale

/**
 * History has two sections:
 *
 *  - **Saved recordings** - failed dictations parked by the pipeline (audio),
 *    each with "Transcribe now" / delete and a section-wide "Delete all".
 *  - **Transcripts** - the persisted text history, each row copyable /
 *    deletable, with a section-wide "Clear all".
 *
 * Both destructive bulk actions ask for confirmation; single-row deletes are
 * immediate. Transient [SrsViewModel.pendingMessage]s surface as a Snackbar.
 */
@Composable
@OptIn(ExperimentalMaterial3Api::class)
fun HistoryScreen(
    vm: SrsViewModel,
    onBack: () -> Unit,
    onCopy: (String) -> Unit,
    modifier: Modifier = Modifier,
) {
    val history by vm.history.collectAsState()
    val pendingItems by vm.pendingItems.collectAsState()
    val pendingMessage by vm.pendingMessage.collectAsState()
    val hostOutputAllowed by vm.hostOutputAllowed.collectAsState(false)
    val selectedPending = remember { mutableStateListOf<String>() }

    val snackbarHostState = remember { SnackbarHostState() }
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var confirmClearHistory by remember { mutableStateOf(false) }
    var confirmDeleteAll by remember { mutableStateOf(false) }

    // Pick up anything parked since the ViewModel last listed the queue.
    LaunchedEffect(Unit) { vm.refreshPending() }

    LaunchedEffect(pendingMessage) {
        val message = pendingMessage
        if (message != null) {
            snackbarHostState.showSnackbar(message)
            vm.clearPendingMessage()
        }
    }

    if (confirmClearHistory) {
        AlertDialog(
            onDismissRequest = { confirmClearHistory = false },
            title = { Text(stringResource(R.string.history_confirm_clear_title)) },
            text = { Text(stringResource(R.string.history_confirm_clear_text)) },
            confirmButton = {
                TextButton(onClick = {
                    vm.clearHistory()
                    confirmClearHistory = false
                }) { Text(stringResource(R.string.history_clear_all)) }
            },
            dismissButton = {
                TextButton(onClick = { confirmClearHistory = false }) {
                    Text(stringResource(R.string.history_cancel))
                }
            },
        )
    }

    if (confirmDeleteAll) {
        AlertDialog(
            onDismissRequest = { confirmDeleteAll = false },
            title = { Text(stringResource(R.string.history_confirm_delete_all_title)) },
            text = { Text(stringResource(R.string.history_confirm_delete_all_text)) },
            confirmButton = {
                TextButton(onClick = {
                    vm.deleteAllPending()
                    confirmDeleteAll = false
                }) { Text(stringResource(R.string.history_delete_all)) }
            },
            dismissButton = {
                TextButton(onClick = { confirmDeleteAll = false }) {
                    Text(stringResource(R.string.history_cancel))
                }
            },
        )
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(stringResource(R.string.history_title)) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = stringResource(R.string.ui_cd_back))
                    }
                },
            )
        },
        snackbarHost = { SnackbarHost(snackbarHostState) },
        modifier = modifier.fillMaxSize(),
    ) { padding ->
        TranscriptsTab(
            history = history,
            pendingItems = pendingItems,
            onCopy = onCopy,
            onDeleteEntry = { vm.deleteEntry(it) },
            onDeleteMeeting = { entries -> entries.forEach { vm.deleteEntry(it.id) } },
            onTranscribeTo = { item, dest -> vm.retryPendingTo(item, dest) },
            hostOutputAllowed = hostOutputAllowed,
            selectedIds = selectedPending,
            onTranscribeSelected = { items, dest ->
                vm.retryPendingTo(items, dest)
                selectedPending.clear()
            },
            onDeleteSelected = { items ->
                items.forEach { vm.deletePending(it) }
                selectedPending.clear()
            },
            onDeletePending = { vm.deletePending(it) },
            onSaveAsNote = { text ->
                vm.addNote(text)
                scope.launch {
                    snackbarHostState.showSnackbar(
                        context.getString(R.string.notes_saved_as_note)
                    )
                }
            },
            onClearHistory = { confirmClearHistory = true },
            onDeleteAllPending = { confirmDeleteAll = true },
            modifier = Modifier.fillMaxSize().padding(padding),
        )
    }
}

/**
 * Transcripts plus parked recordings. Extracted from [HistoryScreen] so the
 * Notes tab can share the same Scaffold and snackbar host.
 */
@Composable
private fun TranscriptsTab(
    history: List<TranscriptEntry>,
    pendingItems: List<PendingItem>,
    onCopy: (String) -> Unit,
    onDeleteEntry: (Long) -> Unit,
    onDeleteMeeting: (List<TranscriptEntry>) -> Unit,
    onTranscribeTo: (PendingItem, String) -> Unit,
    hostOutputAllowed: Boolean,
    selectedIds: MutableList<String>,
    onTranscribeSelected: (List<PendingItem>, String) -> Unit,
    onDeleteSelected: (List<PendingItem>) -> Unit,
    onDeletePending: (PendingItem) -> Unit,
    onSaveAsNote: (String) -> Unit,
    onClearHistory: () -> Unit,
    onDeleteAllPending: () -> Unit,
    modifier: Modifier = Modifier,
) {
    if (history.isEmpty() && pendingItems.isEmpty()) {
        Box(
            modifier.fillMaxSize(),
            contentAlignment = Alignment.Center,
        ) {
            Text(
                stringResource(R.string.no_transcripts_yet),
                color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
            )
        }
        return
    }
    LazyColumn(
        modifier = modifier
            .fillMaxSize()
            .padding(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        if (pendingItems.isNotEmpty()) {
            val selectedItems = pendingItems.filter { it.requestId in selectedIds }
            item(key = "pending_section") {
                SectionHeader(
                    title = stringResource(
                        R.string.history_saved_section,
                        pendingItems.size,
                    ),
                    action = stringResource(R.string.history_delete_all),
                    onAction = onDeleteAllPending,
                )
            }
            if (selectedItems.isNotEmpty()) {
                item(key = "pending_selection_bar") {
                    PendingSelectionBar(
                        count = selectedItems.size,
                        hostOutputAllowed = hostOutputAllowed,
                        allCalls = selectedItems.all { it.job.source == PendingStore.SOURCE_CALL },
                        // Recommend the original destination when all selected
                        // recordings share one; mixed selections highlight none.
                        recommended = selectedItems.map { it.job.target.destination }
                            .distinct().singleOrNull(),
                        onClear = { selectedIds.clear() },
                        onTranscribe = { dest -> onTranscribeSelected(selectedItems, dest) },
                        onDelete = { onDeleteSelected(selectedItems) },
                    )
                }
            }
            items(pendingItems, key = { it.file.absolutePath }) { item ->
                PendingRow(
                    item = item,
                    hostOutputAllowed = hostOutputAllowed,
                    selected = item.requestId in selectedIds,
                    onToggleSelected = { checked ->
                        if (checked) {
                            if (item.requestId !in selectedIds) selectedIds.add(item.requestId)
                        } else {
                            selectedIds.remove(item.requestId)
                        }
                    },
                    onTranscribeTo = { destination ->
                        selectedIds.remove(item.requestId)
                        onTranscribeTo(item, destination)
                    },
                    onDelete = {
                        selectedIds.remove(item.requestId)
                        onDeletePending(item)
                    },
                )
            }
        }

        if (history.isNotEmpty()) {
            item(key = "transcripts_section") {
                SectionHeader(
                    title = stringResource(R.string.history_transcripts_section),
                    action = stringResource(R.string.history_clear_all),
                    onAction = onClearHistory,
                )
            }
            items(buildHistoryList(history), key = { keyOf(it) }) { item ->
                when (item) {
                    is HistoryListItem.Single -> HistoryRow(
                        entry = item.entry,
                        onCopy = onCopy,
                        onDelete = { onDeleteEntry(item.entry.id) },
                        onSaveAsNote = { onSaveAsNote(item.entry.text) },
                    )
                    is HistoryListItem.Group -> MeetingRow(
                        entries = item.entries,
                        onCopy = onCopy,
                        onDelete = { onDeleteMeeting(item.entries) },
                        onSaveAsNote = {
                            onSaveAsNote(item.entries.joinToString("\n") { it.text })
                        },
                    )
                }
            }
        }
    }
}

@Composable
private fun SectionHeader(
    title: String,
    action: String,
    onAction: () -> Unit,
) {
    Row(
        modifier = Modifier.fillMaxWidth().padding(top = 4.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(
            title,
            style = MaterialTheme.typography.titleSmall,
            modifier = Modifier.weight(1f),
        )
        TextButton(onClick = onAction) { Text(action) }
    }
}

@Composable
private fun DestinationButton(
    label: String,
    recommended: Boolean,
    onClick: () -> Unit,
    enabled: Boolean = true,
) {
    val padding = PaddingValues(horizontal = 12.dp, vertical = 4.dp)
    // The recording's original destination is rendered filled, so the
    // recommendation is visible at a glance without extra text.
    if (recommended) {
        FilledTonalButton(onClick = onClick, enabled = enabled, contentPadding = padding) {
            Text(label)
        }
    } else {
        TextButton(onClick = onClick, enabled = enabled, contentPadding = padding) {
            Text(label)
        }
    }
}

@Composable
private fun PendingSelectionBar(
    count: Int,
    hostOutputAllowed: Boolean,
    allCalls: Boolean,
    recommended: String?,
    onClear: () -> Unit,
    onTranscribe: (String) -> Unit,
    onDelete: () -> Unit,
) {
    Surface(
        color = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.5f),
        shape = RoundedCornerShape(12.dp),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(Modifier.padding(horizontal = 8.dp, vertical = 4.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    stringResource(R.string.history_selected_count, count),
                    style = MaterialTheme.typography.labelLarge,
                    modifier = Modifier.weight(1f),
                )
                TextButton(onClick = onClear) {
                    Text(stringResource(R.string.history_clear_selection))
                }
            }
            Row {
                if (allCalls) {
                    // Call transcripts always become notes, never PC or editor.
                    DestinationButton(
                        label = stringResource(R.string.history_transcribe_notes),
                        recommended = true,
                        onClick = { onTranscribe("notes") },
                    )
                } else {
                    DestinationButton(
                        label = stringResource(R.string.history_transcribe_pc),
                        recommended = recommended == "host",
                        enabled = hostOutputAllowed,
                        onClick = { onTranscribe("host") },
                    )
                    DestinationButton(
                        label = stringResource(R.string.history_transcribe_phone),
                        recommended = recommended == "phone",
                        onClick = { onTranscribe("phone") },
                    )
                    DestinationButton(
                        label = stringResource(R.string.history_transcribe_notes),
                        recommended = recommended == "notes",
                        onClick = { onTranscribe("notes") },
                    )
                }
                TextButton(onClick = onDelete) {
                    Text(
                        stringResource(R.string.history_delete),
                        color = MaterialTheme.colorScheme.error,
                    )
                }
            }
        }
    }
}

@Composable
private fun PendingRow(
    item: PendingItem,
    hostOutputAllowed: Boolean,
    selected: Boolean,
    onToggleSelected: (Boolean) -> Unit,
    onTranscribeTo: (String) -> Unit,
    onDelete: () -> Unit,
) {
    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = Modifier.fillMaxWidth(),
    ) {
        Row(
            Modifier.padding(start = 2.dp, end = 4.dp, top = 6.dp, bottom = 6.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            // Tick several parked recordings and process them together with
            // the bar above the list (PC, Phone, Notes, Delete).
            Checkbox(checked = selected, onCheckedChange = onToggleSelected)
            Column(
                Modifier.weight(1f),
                verticalArrangement = Arrangement.spacedBy(2.dp),
            ) {
                Text(
                    DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT)
                        .format(Date(item.createdAtMs)),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                )
                Text(
                    (item.estimatedDurationMs?.let { duration -> stringResource(
                        R.string.history_pending_duration_fmt,
                        formatDuration(duration),
                    ) } ?: item.job.displayName) + " · " + destinationLabel(item.destination),
                    style = MaterialTheme.typography.bodySmall,
                )
                // Container of the parked upload, so MP4/MKV/OGG jobs are
                // recognizable in the list.
                if (item.job.source == PendingStore.SOURCE_IMPORT) {
                    Text(
                        AudioFormats.labelFor(item.job.format),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                    )
                }
                item.job.error?.let { Text(it, style = MaterialTheme.typography.labelSmall) }
                // Choose where a recording that was not transcribed at capture
                // time should go: PC, phone, or Notes.
                val recommended = item.job.target.destination
                Row {
                    if (item.job.source == PendingStore.SOURCE_CALL) {
                        // Call transcripts always become notes, never PC or editor.
                        DestinationButton(
                            label = stringResource(R.string.history_transcribe_notes),
                            recommended = true,
                            onClick = { onTranscribeTo("notes") },
                        )
                    } else {
                        DestinationButton(
                            label = stringResource(R.string.history_transcribe_pc),
                            recommended = recommended == "host",
                            enabled = hostOutputAllowed,
                            onClick = { onTranscribeTo("host") },
                        )
                        DestinationButton(
                            label = stringResource(R.string.history_transcribe_phone),
                            recommended = recommended == "phone",
                            onClick = { onTranscribeTo("phone") },
                        )
                        DestinationButton(
                            label = stringResource(R.string.history_transcribe_notes),
                            recommended = recommended == "notes",
                            onClick = { onTranscribeTo("notes") },
                        )
                    }
                }
            }
            IconButton(onClick = onDelete) {
                Icon(
                    Icons.Outlined.Delete,
                    contentDescription = stringResource(R.string.history_delete),
                )
            }
        }
    }
}

@Composable
private fun HistoryRow(
    entry: TranscriptEntry,
    onCopy: (String) -> Unit,
    onDelete: () -> Unit,
    onSaveAsNote: () -> Unit,
) {
    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT)
                        .format(Date(entry.createdAtMs)),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                )
                if (entry.deviceName.isNotBlank()) {
                    Spacer(Modifier.width(8.dp))
                    Text("· ${entry.deviceName}", style = MaterialTheme.typography.labelSmall)
                }
                Spacer(Modifier.weight(1f))
                IconButton(onClick = onSaveAsNote) {
                    Icon(
                        Icons.Outlined.NoteAdd,
                        contentDescription = stringResource(R.string.notes_save_as_note),
                    )
                }
                IconButton(onClick = { onCopy(entry.text) }) {
                    Icon(Icons.Outlined.ContentCopy, contentDescription = stringResource(R.string.ui_copy))
                }
                IconButton(onClick = onDelete) {
                    Icon(Icons.Outlined.Delete, contentDescription = stringResource(R.string.history_delete))
                }
            }
            Text(
                entry.text,
                style = MaterialTheme.typography.bodyMedium,
                overflow = TextOverflow.Ellipsis,
                maxLines = 6,
            )
        }
    }
}

/**
 * One row in the transcript list. A meeting is several segments that belong
 * together, so it is shown as one card with the parts in chronological order
 * instead of a dozen separate entries.
 */
private sealed interface HistoryListItem {
    data class Single(val entry: TranscriptEntry) : HistoryListItem
    data class Group(val id: String, val entries: List<TranscriptEntry>) : HistoryListItem
}

private fun keyOf(item: HistoryListItem): String = when (item) {
    is HistoryListItem.Single -> "entry_${item.entry.id}"
    is HistoryListItem.Group -> "group_${item.id}"
}

/**
 * Collapse entries that share a [TranscriptEntry.groupId]. [entries] is
 * newest-first, so the first time a group is seen is its newest segment; the
 * group is placed there and its parts are returned in chronological order.
 */
private fun buildHistoryList(entries: List<TranscriptEntry>): List<HistoryListItem> {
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

@Composable
private fun MeetingRow(
    entries: List<TranscriptEntry>,
    onCopy: (String) -> Unit,
    onDelete: () -> Unit,
    onSaveAsNote: () -> Unit,
) {
    val text = entries.joinToString("\n") { it.text }
    val started = entries.firstOrNull()?.createdAtMs ?: 0L
    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text(
                        stringResource(R.string.history_meeting_title),
                        style = MaterialTheme.typography.labelLarge,
                    )
                    Text(
                        DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT)
                            .format(Date(started)) +
                            " · " + stringResource(R.string.history_meeting_segments, entries.size),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                    )
                }
                IconButton(onClick = onSaveAsNote) {
                    Icon(
                        Icons.Outlined.NoteAdd,
                        contentDescription = stringResource(R.string.notes_save_as_note),
                    )
                }
                IconButton(onClick = { onCopy(text) }) {
                    Icon(
                        Icons.Outlined.ContentCopy,
                        contentDescription = stringResource(R.string.history_meeting_copy),
                    )
                }
                IconButton(onClick = onDelete) {
                    Icon(Icons.Outlined.Delete, contentDescription = stringResource(R.string.history_delete))
                }
            }
            Text(
                text,
                style = MaterialTheme.typography.bodyMedium,
                overflow = TextOverflow.Ellipsis,
                maxLines = 10,
            )
        }
    }
}

/** `m:ss` estimate from the 32 kbps Opus file size. */
private fun formatDuration(durationMs: Long): String {
    val totalSeconds = (durationMs / 1000L).coerceAtLeast(0L)
    return String.format(Locale.US, "%d:%02d", totalSeconds / 60, totalSeconds % 60)
}

@Composable
private fun destinationLabel(destination: String): String = when (destination) {
    "host" -> stringResource(R.string.ime_to_pc)
    "notes" -> stringResource(R.string.history_transcribe_notes)
    else -> stringResource(R.string.ime_to_phone)
}
