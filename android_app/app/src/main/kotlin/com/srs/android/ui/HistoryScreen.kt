package com.srs.android.ui

import android.content.Intent
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.outlined.ContentCopy
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.NoteAdd
import androidx.compose.material3.*
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.listSaver
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.srs.android.R
import com.srs.android.data.AudioFormats
import com.srs.android.data.BulkExport
import com.srs.android.data.BulkSelection
import com.srs.android.data.DatePreset
import com.srs.android.data.NotesExporter
import com.srs.android.data.PendingStore
import com.srs.android.data.PendingStore.PendingItem
import com.srs.android.data.TranscriptEntry
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.DateFormat
import java.time.LocalDate
import java.time.ZoneId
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
    val historyLoaded by vm.historyLoaded.collectAsState()
    val pendingItems by vm.pendingItems.collectAsState()
    val pendingMessage by vm.pendingMessage.collectAsState()
    val hostOutputAllowed by vm.hostOutputAllowed.collectAsState(false)
    val selectedPending = remember { mutableStateListOf<String>() }
    var selectingTranscripts by rememberSaveable { mutableStateOf(false) }
    var selectedTranscriptIds by rememberSaveable(
        stateSaver = listSaver<Set<Long>, Long>(
            save = { it.toList() },
            restore = { it.toSet() },
        ),
    ) { mutableStateOf<Set<Long>>(emptySet()) }

    val snackbarHostState = remember { SnackbarHostState() }
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var confirmClearHistory by remember { mutableStateOf(false) }
    var confirmDeleteAll by remember { mutableStateOf(false) }

    BackHandler(enabled = selectingTranscripts) {
        selectingTranscripts = false
        selectedTranscriptIds = emptySet()
    }

    val enterTranscriptSelection: (Set<Long>) -> Unit = { ids ->
        selectedPending.clear()
        selectedTranscriptIds = if (selectingTranscripts) selectedTranscriptIds + ids else ids
        selectingTranscripts = true
    }
    val exitTranscriptSelection: () -> Unit = {
        selectingTranscripts = false
        selectedTranscriptIds = emptySet()
    }

    // Pick up anything parked since the ViewModel last listed the queue.
    LaunchedEffect(Unit) { vm.refreshPending() }

    LaunchedEffect(history, historyLoaded) {
        if (!historyLoaded) return@LaunchedEffect
        val valid = history.map { it.id }.toSet()
        if (selectedTranscriptIds.any { it !in valid }) {
            selectedTranscriptIds = selectedTranscriptIds intersect valid
        }
    }

    LaunchedEffect(pendingMessage) {
        val message = pendingMessage
        if (message != null) {
            vm.clearPendingMessage()
            snackbarHostState.showSnackbar(message)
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
                    selectingTranscripts = false
                    selectedTranscriptIds = emptySet()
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
            selectingTranscripts = selectingTranscripts,
            selectedTranscriptIds = selectedTranscriptIds,
            onEnterTranscriptSelection = enterTranscriptSelection,
            onExitTranscriptSelection = exitTranscriptSelection,
            onSelectedTranscriptIdsChange = { selectedTranscriptIds = it },
            onDeleteTranscripts = { ids -> vm.deleteEntries(ids) },
            snackbarHostState = snackbarHostState,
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
    selectingTranscripts: Boolean,
    selectedTranscriptIds: Set<Long>,
    onEnterTranscriptSelection: (Set<Long>) -> Unit,
    onExitTranscriptSelection: () -> Unit,
    onSelectedTranscriptIdsChange: (Set<Long>) -> Unit,
    onDeleteTranscripts: (Set<Long>) -> Unit,
    snackbarHostState: SnackbarHostState,
    modifier: Modifier = Modifier,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var showDateRangeDialog by remember { mutableStateOf(false) }
    var confirmDeleteSelectedTranscripts by remember { mutableStateOf(false) }

    fun applyPreset(preset: DatePreset, from: LocalDate? = null, to: LocalDate? = null) {
        val nowMs = System.currentTimeMillis()
        val zone = ZoneId.systemDefault()
        val ids = BulkSelection.selectHistoryIds(
            rows = buildHistoryList(history),
            preset = preset,
            nowMs = nowMs,
            zone = zone,
            from = from,
            to = to,
        )
        onSelectedTranscriptIdsChange(ids)
    }

    fun selectedEntries(): List<TranscriptEntry> {
        val ids = selectedTranscriptIds
        return buildHistoryList(history).flatMap { row ->
            when (row) {
                is HistoryListItem.Single ->
                    if (row.entry.id in ids) listOf(row.entry) else emptyList()
                is HistoryListItem.Group -> row.entries.filter { it.id in ids }
            }
        }
    }

    fun toggleRow(ids: Set<Long>) {
        if (ids.isEmpty()) return
        val allSelected = ids.all { it in selectedTranscriptIds }
        onSelectedTranscriptIdsChange(
            if (allSelected) selectedTranscriptIds - ids else selectedTranscriptIds + ids
        )
    }

    fun copySelected() {
        if (selectedTranscriptIds.isEmpty()) return
        val entries = selectedEntries()
        scope.launch {
            val text = withContext(Dispatchers.IO) { BulkExport.combinedTranscriptText(entries) }
            if (text.length > 100_000) {
                val now = System.currentTimeMillis()
                val name = withContext(Dispatchers.IO) {
                    NotesExporter.saveTranscriptsJsonToDownloads(
                        context,
                        BulkExport.transcriptsJson(entries, now),
                        now,
                    )
                }
                snackbarHostState.showSnackbar(
                    if (name != null) context.getString(R.string.ui_copy_too_large_saved, name)
                    else context.getString(R.string.ui_export_failed)
                )
                return@launch
            }
            onCopy(text)
        }
    }

    fun shareSelected() {
        if (selectedTranscriptIds.isEmpty()) return
        val entries = selectedEntries()
        scope.launch {
            val text = withContext(Dispatchers.IO) { BulkExport.combinedTranscriptText(entries) }
            if (text.length > 100_000) {
                val now = System.currentTimeMillis()
                val name = withContext(Dispatchers.IO) {
                    NotesExporter.saveTranscriptsJsonToDownloads(
                        context,
                        BulkExport.transcriptsJson(entries, now),
                        now,
                    )
                }
                snackbarHostState.showSnackbar(
                    if (name != null) context.getString(R.string.ui_share_too_large_saved, name)
                    else context.getString(R.string.ui_export_failed)
                )
                return@launch
            }
            val started = runCatching {
                context.startActivity(
                    Intent.createChooser(
                        NotesExporter.shareIntent(text),
                        context.getString(R.string.ui_share),
                    )
                )
            }
            if (started.isFailure) {
                val now = System.currentTimeMillis()
                val name = withContext(Dispatchers.IO) {
                    NotesExporter.saveTranscriptsJsonToDownloads(
                        context,
                        BulkExport.transcriptsJson(entries, now),
                        now,
                    )
                }
                snackbarHostState.showSnackbar(
                    if (name != null) context.getString(R.string.ui_share_failed_saved, name)
                    else context.getString(R.string.ui_export_failed)
                )
            }
        }
    }

    fun exportSelectedJson() {
        if (selectedTranscriptIds.isEmpty()) return
        val entries = selectedEntries()
        scope.launch {
            val now = System.currentTimeMillis()
            val name = withContext(Dispatchers.IO) {
                NotesExporter.saveTranscriptsJsonToDownloads(
                    context,
                    BulkExport.transcriptsJson(entries, now),
                    now,
                )
            }
            snackbarHostState.showSnackbar(
                if (name != null) context.getString(R.string.ui_export_saved, name)
                else context.getString(R.string.ui_export_failed)
            )
        }
    }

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
                            if (selectingTranscripts) onExitTranscriptSelection()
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
                    secondaryAction = stringResource(R.string.ui_select),
                    secondaryEnabled = !selectingTranscripts,
                    onSecondaryAction = { onEnterTranscriptSelection(emptySet()) },
                )
            }
            if (selectingTranscripts) {
                item(key = "transcript_selection_bar") {
                    TranscriptSelectionBar(
                        count = selectedTranscriptIds.size,
                        hasSelection = selectedTranscriptIds.isNotEmpty(),
                        onClose = onExitTranscriptSelection,
                        onApplyPreset = { preset -> applyPreset(preset) },
                        onCustomRange = { showDateRangeDialog = true },
                        onCopy = { copySelected() },
                        onShare = { shareSelected() },
                        onExportJson = { exportSelectedJson() },
                        onDelete = { confirmDeleteSelectedTranscripts = true },
                    )
                }
            }
            items(buildHistoryList(history), key = { keyOf(it) }) { item ->
                val rowIds = BulkSelection.historyRowIds(item).toSet()
                val rowSelected = rowIds.isNotEmpty() && selectedTranscriptIds.containsAll(rowIds)
                val onToggleSelected = { toggleRow(rowIds) }
                val onLongPress = { onEnterTranscriptSelection(rowIds) }
                when (item) {
                    is HistoryListItem.Single -> HistoryRow(
                        entry = item.entry,
                        selecting = selectingTranscripts,
                        selected = rowSelected,
                        onCopy = onCopy,
                        onDelete = { onDeleteEntry(item.entry.id) },
                        onSaveAsNote = { onSaveAsNote(item.entry.text) },
                        onToggleSelected = onToggleSelected,
                        onLongPress = onLongPress,
                    )
                    is HistoryListItem.Group -> MeetingRow(
                        entries = item.entries,
                        selecting = selectingTranscripts,
                        selected = rowSelected,
                        onCopy = onCopy,
                        onDelete = { onDeleteMeeting(item.entries) },
                        onSaveAsNote = {
                            onSaveAsNote(item.entries.joinToString("\n") { it.text })
                        },
                        onToggleSelected = onToggleSelected,
                        onLongPress = onLongPress,
                    )
                }
            }
        }
    }

    if (showDateRangeDialog) {
        DateRangeDialog(
            onDismiss = { showDateRangeDialog = false },
            onApply = { from, to ->
                showDateRangeDialog = false
                applyPreset(DatePreset.CUSTOM, from, to)
            },
        )
    }

    if (confirmDeleteSelectedTranscripts) {
        AlertDialog(
            onDismissRequest = { confirmDeleteSelectedTranscripts = false },
            title = { Text(stringResource(R.string.history_confirm_delete_selected_title)) },
            text = {
                Text(
                    stringResource(
                        R.string.history_confirm_delete_selected_text,
                        selectedTranscriptIds.size,
                    )
                )
            },
            confirmButton = {
                TextButton(onClick = {
                    val ids = selectedTranscriptIds
                    confirmDeleteSelectedTranscripts = false
                    onDeleteTranscripts(ids)
                    onExitTranscriptSelection()
                }) { Text(stringResource(R.string.history_delete)) }
            },
            dismissButton = {
                TextButton(onClick = { confirmDeleteSelectedTranscripts = false }) {
                    Text(stringResource(R.string.history_cancel))
                }
            },
        )
    }
}

@Composable
private fun SectionHeader(
    title: String,
    action: String,
    onAction: () -> Unit,
    secondaryAction: String? = null,
    secondaryEnabled: Boolean = true,
    onSecondaryAction: (() -> Unit)? = null,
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
        if (secondaryAction != null && onSecondaryAction != null) {
            TextButton(onClick = onSecondaryAction, enabled = secondaryEnabled) {
                Text(secondaryAction)
            }
        }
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
private fun TranscriptSelectionBar(
    count: Int,
    hasSelection: Boolean,
    onClose: () -> Unit,
    onApplyPreset: (DatePreset) -> Unit,
    onCustomRange: () -> Unit,
    onCopy: () -> Unit,
    onShare: () -> Unit,
    onExportJson: () -> Unit,
    onDelete: () -> Unit,
) {
    var dateMenuOpen by remember { mutableStateOf(false) }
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
                IconButton(onClick = onClose) {
                    Icon(
                        Icons.Filled.Close,
                        contentDescription = stringResource(R.string.ui_close),
                    )
                }
            }
            Row(
                Modifier.horizontalScroll(rememberScrollState()),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Box {
                    TextButton(onClick = { dateMenuOpen = true }) {
                        Text(stringResource(R.string.ui_select_by_date))
                    }
                    DropdownMenu(
                        expanded = dateMenuOpen,
                        onDismissRequest = { dateMenuOpen = false },
                    ) {
                        DropdownMenuItem(
                            text = { Text(stringResource(R.string.ui_preset_last_24h)) },
                            onClick = {
                                dateMenuOpen = false
                                onApplyPreset(DatePreset.LAST_24H)
                            },
                        )
                        DropdownMenuItem(
                            text = { Text(stringResource(R.string.ui_preset_last_7d)) },
                            onClick = {
                                dateMenuOpen = false
                                onApplyPreset(DatePreset.LAST_7D)
                            },
                        )
                        DropdownMenuItem(
                            text = { Text(stringResource(R.string.ui_preset_last_30d)) },
                            onClick = {
                                dateMenuOpen = false
                                onApplyPreset(DatePreset.LAST_30D)
                            },
                        )
                        DropdownMenuItem(
                            text = { Text(stringResource(R.string.ui_preset_last_90d)) },
                            onClick = {
                                dateMenuOpen = false
                                onApplyPreset(DatePreset.LAST_90D)
                            },
                        )
                        HorizontalDivider()
                        DropdownMenuItem(
                            text = { Text(stringResource(R.string.ui_preset_custom)) },
                            onClick = {
                                dateMenuOpen = false
                                onCustomRange()
                            },
                        )
                        DropdownMenuItem(
                            text = { Text(stringResource(R.string.ui_select_all)) },
                            onClick = {
                                dateMenuOpen = false
                                onApplyPreset(DatePreset.ALL)
                            },
                        )
                    }
                }
                TextButton(onClick = { onApplyPreset(DatePreset.ALL) }) {
                    Text(stringResource(R.string.ui_select_all))
                }
                TextButton(onClick = onCopy, enabled = hasSelection) {
                    Text(stringResource(R.string.ui_copy))
                }
                TextButton(onClick = onShare, enabled = hasSelection) {
                    Text(stringResource(R.string.ui_share))
                }
                TextButton(onClick = onExportJson, enabled = hasSelection) {
                    Text(stringResource(R.string.ui_export_json))
                }
                TextButton(onClick = onDelete, enabled = hasSelection) {
                    Text(
                        stringResource(R.string.ui_delete),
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

@OptIn(ExperimentalFoundationApi::class)
@Composable
private fun HistoryRow(
    entry: TranscriptEntry,
    selecting: Boolean,
    selected: Boolean,
    onCopy: (String) -> Unit,
    onDelete: () -> Unit,
    onSaveAsNote: () -> Unit,
    onToggleSelected: () -> Unit,
    onLongPress: () -> Unit,
) {
    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = Modifier
            .fillMaxWidth()
            .combinedClickable(
                onClick = { if (selecting) onToggleSelected() },
                onLongClick = onLongPress,
            ),
    ) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                if (selecting) {
                    Checkbox(
                        checked = selected,
                        onCheckedChange = { onToggleSelected() },
                    )
                }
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
                if (!selecting) {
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

@OptIn(ExperimentalFoundationApi::class)
@Composable
private fun MeetingRow(
    entries: List<TranscriptEntry>,
    selecting: Boolean,
    selected: Boolean,
    onCopy: (String) -> Unit,
    onDelete: () -> Unit,
    onSaveAsNote: () -> Unit,
    onToggleSelected: () -> Unit,
    onLongPress: () -> Unit,
) {
    val text = entries.joinToString("\n") { it.text }
    val started = entries.firstOrNull()?.createdAtMs ?: 0L
    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = Modifier
            .fillMaxWidth()
            .combinedClickable(
                onClick = { if (selecting) onToggleSelected() },
                onLongClick = onLongPress,
            ),
    ) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                if (selecting) {
                    Checkbox(
                        checked = selected,
                        onCheckedChange = { onToggleSelected() },
                    )
                }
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
                if (!selecting) {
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
