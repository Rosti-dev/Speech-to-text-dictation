package com.srs.android.ui

import android.content.Intent
import android.widget.Toast
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.MoreVert
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Stop
import androidx.compose.material.icons.outlined.ContentCopy
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.srs.android.R
import com.srs.android.SrsApplication
import com.srs.android.audio.CallAudioPlayer
import com.srs.android.audio.RecordingPipeline
import com.srs.android.audio.RecordingService
import com.srs.android.data.CallAudioStore
import com.srs.android.data.HealthMonitor
import com.srs.android.data.NoteEntry
import com.srs.android.data.NotesExporter
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.DateFormat
import java.util.Date
import java.util.Locale

/**
 * Top-level Notes screen (not hidden inside History).
 *
 * Notes are local plain-text entries with an optional headline. The round
 * microphone button records a voice note: previews are display-only and the
 * final batch transcript is saved as a new note. Export, Share and Email work
 * as before; none of this touches the host's desktop output.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun NotesScreen(
    vm: SrsViewModel,
    onBack: () -> Unit,
    onCopy: (String) -> Unit,
    modifier: Modifier = Modifier,
) {
    val notes by vm.notes.collectAsState()
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val snackbarHostState = remember { SnackbarHostState() }

    var adding by remember { mutableStateOf(false) }
    var editing by remember { mutableStateOf<NoteEntry?>(null) }
    var confirmClear by remember { mutableStateOf(false) }
    var menuOpen by remember { mutableStateOf(false) }
    // 0 = Notes, 1 = Calls. Call transcripts share the note store but are
    // shown in their own tab, separate from ordinary notes.
    var tab by rememberSaveable { mutableIntStateOf(0) }
    val visibleNotes = if (tab == 1) notes.filter { it.callGroupId != null }
    else notes.filter { it.callGroupId == null }

    // Voice note: a dedicated pipeline whose final transcript becomes a note.
    val pipeline = remember(vm) {
        RecordingPipeline(
            recorder = vm.recorder,
            chunker = vm.chunker,
            api = vm.api,
            token = { vm.token },
            language = { vm.language.value },
            debugLog = vm.debugLog,
            chunkSecondsMillis = vm.chunkMillis.value.toLong(),
            pendingStore = vm.pending,
            // Voice notes always target Notes. This pipeline does not scan the
            // shared pending queue (other pipelines own recovery), so parked
            // call/meeting jobs can never be saved as plain notes here.
            jobTarget = { vm.jobTarget().copy(destination = "notes") },
            hostReady = {
                when (val s = vm.health.status.value) {
                    is HealthMonitor.Status.Ok -> s.ready
                    HealthMonitor.Status.Idle -> true
                    else -> false
                }
            },
            previewAllowed = { (vm.health.status.value as? HealthMonitor.Status.Ok)?.let { it.ready && !it.busy } == true },
            recoverPending = false,
            mediaFocus = SrsApplication.instance.mediaFocus,
            persistTranscript = { job, text -> SrsApplication.instance.persistJobTranscript(job, text) },
        )
    }
    val pipelineState by pipeline.state.collectAsState()
    val liveText by pipeline.liveText.collectAsState()
    val voiceBusy = pipelineState != RecordingPipeline.State.IDLE
    val playback by CallAudioPlayer.state.collectAsState()
    val transcribingCall by vm.callTranscribing.collectAsState()
    val transcribeMessage by vm.callTranscribeMessage.collectAsState()

    LaunchedEffect(transcribeMessage) {
        transcribeMessage?.let {
            snackbarHostState.showSnackbar(it)
            vm.clearCallTranscribeMessage()
        }
    }
    LaunchedEffect(playback.error, playback.callId) {
        if (playback.error) {
            Toast.makeText(context, R.string.notes_call_audio_failed, Toast.LENGTH_SHORT).show()
            CallAudioPlayer.clearError()
        }
    }
    DisposableEffect(Unit) {
        onDispose {
            CallAudioPlayer.stop()
            pipeline.shutdown()
            RecordingService.stop(context)
        }
    }
    LaunchedEffect(pipeline) {
        pipeline.events.collect { ev ->
            if (ev is RecordingPipeline.Event.Transcribed && !ev.partial) {
                scope.launch {
                    snackbarHostState.showSnackbar(context.getString(R.string.notes_voice_saved))
                }
            }
        }
    }

    fun exportFile() {
        scope.launch {
            val name = withContext(Dispatchers.IO) {
                NotesExporter.saveToDownloads(
                    context,
                    vm.notesMarkdown(),
                    System.currentTimeMillis(),
                )
            }
            snackbarHostState.showSnackbar(
                if (name != null) context.getString(R.string.notes_export_saved, name)
                else context.getString(R.string.notes_export_failed)
            )
        }
    }

    fun shareNotes() {
        scope.launch {
            val text = withContext(Dispatchers.IO) { vm.notesMarkdown() }
            val intent = NotesExporter.shareIntent(text)
            runCatching {
                context.startActivity(
                    Intent.createChooser(intent, context.getString(R.string.notes_share))
                )
            }.onFailure {
                snackbarHostState.showSnackbar(context.getString(R.string.notes_share_failed))
            }
        }
    }

    fun emailNotes() {
        scope.launch {
            val text = withContext(Dispatchers.IO) { vm.notesMarkdown() }
            runCatching {
                context.startActivity(
                    Intent.createChooser(
                        NotesExporter.emailIntent(text),
                        context.getString(R.string.notes_email),
                    )
                )
            }.onFailure {
                snackbarHostState.showSnackbar(context.getString(R.string.notes_no_mail_app))
            }
        }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(stringResource(R.string.notes_title)) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = stringResource(R.string.ui_cd_back),
                        )
                    }
                },
            )
        },
        snackbarHost = { SnackbarHost(snackbarHostState) },
        floatingActionButton = {
            // The microphone records a voice note; not offered in the Calls tab.
            if (tab == 0) {
                RecordToggle(
                    state = pipelineState,
                    onStart = {
                        RecordingService.start(context)
                        pipeline.start(streamingMode = true)
                    },
                    onStop = {
                        pipeline.stop()
                        RecordingService.stop(context)
                    },
                )
            }
        },
        floatingActionButtonPosition = FabPosition.Center,
        modifier = modifier.fillMaxSize(),
    ) { padding ->
        Column(
            Modifier
                .fillMaxSize()
                .padding(padding),
        ) {
            TabRow(selectedTabIndex = tab) {
                Tab(
                    selected = tab == 0,
                    onClick = { tab = 0 },
                    text = { Text(stringResource(R.string.notes_title)) },
                )
                Tab(
                    selected = tab == 1,
                    onClick = { tab = 1 },
                    text = { Text(stringResource(R.string.notes_tab_calls)) },
                )
            }
            if (tab == 0) {
            Row(
                Modifier
                    .fillMaxWidth()
                    .padding(start = 16.dp, end = 4.dp, top = 8.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                FilledTonalButton(onClick = { adding = true }) {
                    Icon(
                        Icons.Filled.Add,
                        contentDescription = null,
                        modifier = Modifier.size(18.dp),
                    )
                    Spacer(Modifier.width(6.dp))
                    Text(stringResource(R.string.notes_new))
                }
                Spacer(Modifier.weight(1f))
                Box {
                    IconButton(onClick = { menuOpen = true }) {
                        Icon(
                            Icons.Filled.MoreVert,
                            contentDescription = stringResource(R.string.notes_more),
                        )
                    }
                    DropdownMenu(
                        expanded = menuOpen,
                        onDismissRequest = { menuOpen = false },
                    ) {
                        DropdownMenuItem(
                            text = { Text(stringResource(R.string.notes_export_file)) },
                            enabled = notes.isNotEmpty(),
                            onClick = { menuOpen = false; exportFile() },
                        )
                        DropdownMenuItem(
                            text = { Text(stringResource(R.string.notes_share)) },
                            enabled = notes.isNotEmpty(),
                            onClick = { menuOpen = false; shareNotes() },
                        )
                        DropdownMenuItem(
                            text = { Text(stringResource(R.string.notes_email)) },
                            enabled = notes.isNotEmpty(),
                            onClick = { menuOpen = false; emailNotes() },
                        )
                        HorizontalDivider()
                        DropdownMenuItem(
                            text = {
                                Text(
                                    stringResource(R.string.notes_delete_all),
                                    color = MaterialTheme.colorScheme.error,
                                )
                            },
                            enabled = notes.isNotEmpty(),
                            onClick = { menuOpen = false; confirmClear = true },
                        )
                    }
                }
            }
            Text(
                stringResource(R.string.notes_voice_hint),
                style = MaterialTheme.typography.labelSmall,
                color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                modifier = Modifier.padding(horizontal = 16.dp),
            )
            if (voiceBusy) {
                Surface(
                    color = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.5f),
                    shape = RoundedCornerShape(8.dp),
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 16.dp, vertical = 8.dp),
                ) {
                    Text(
                        liveText.ifBlank { "…" },
                        modifier = Modifier.padding(12.dp),
                        style = MaterialTheme.typography.bodyMedium,
                        fontFamily = FontFamily.Monospace,
                    )
                }
            }
            }

            if (visibleNotes.isEmpty()) {
                Box(
                    Modifier
                        .fillMaxSize()
                        .padding(24.dp),
                    contentAlignment = Alignment.Center,
                ) {
                    Text(
                        stringResource(
                            if (tab == 1) R.string.notes_calls_empty else R.string.notes_empty
                        ),
                        textAlign = TextAlign.Center,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                    )
                }
            } else {
                LazyColumn(
                    modifier = Modifier.fillMaxSize(),
                    // Bottom room so the last note can scroll above the mic.
                    contentPadding = PaddingValues(
                        start = 16.dp, end = 16.dp, top = 8.dp,
                        bottom = if (tab == 0) 130.dp else 16.dp,
                    ),
                    verticalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    items(visibleNotes, key = { it.id }) { note ->
                        val callId = note.callGroupId
                        NoteCard(
                            note = note,
                            playback = playback,
                            transcribing = callId != null && transcribingCall == callId,
                            onEdit = { editing = note },
                            onCopy = { onCopy(note.text) },
                            onToggleAudio = {
                                if (callId != null) {
                                    CallAudioPlayer.toggle(context, callId, note.callAudio)
                                }
                            },
                            onTranscribe = { vm.transcribeCallAudio(note) },
                            onDelete = {
                                if (callId != null && playback.callId == callId) {
                                    CallAudioPlayer.stop()
                                }
                                vm.deleteNote(note.id)
                            },
                        )
                    }
                }
            }
        }
    }

    if (adding || editing != null) {
        NoteEditorDialog(
            initial = editing,
            onDismiss = { adding = false; editing = null },
            onSave = { title, text ->
                val current = editing
                if (current == null) vm.addNote(text, title) else vm.updateNote(current.id, text, title)
                adding = false
                editing = null
            },
        )
    }

    if (confirmClear) {
        AlertDialog(
            onDismissRequest = { confirmClear = false },
            title = { Text(stringResource(R.string.notes_confirm_delete_all_title)) },
            text = { Text(stringResource(R.string.notes_confirm_delete_all_text)) },
            confirmButton = {
                TextButton(onClick = {
                    CallAudioPlayer.stop()
                    vm.clearNotes()
                    confirmClear = false
                }) {
                    Text(stringResource(R.string.notes_delete_all))
                }
            },
            dismissButton = {
                TextButton(onClick = { confirmClear = false }) {
                    Text(stringResource(R.string.notes_cancel))
                }
            },
        )
    }
}

@Composable
private fun NoteCard(
    note: NoteEntry,
    playback: CallAudioPlayer.State,
    transcribing: Boolean,
    onEdit: () -> Unit,
    onCopy: () -> Unit,
    onToggleAudio: () -> Unit,
    onTranscribe: () -> Unit,
    onDelete: () -> Unit,
) {
    val context = LocalContext.current
    val isCall = note.callGroupId != null
    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onEdit),
    ) {
        Column(
            Modifier.padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT)
                        .format(Date(note.callStartedAtMs ?: note.createdAtMs)),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                    modifier = Modifier.weight(1f),
                )
                if (note.updatedAtMs != note.createdAtMs) {
                    Text(
                        stringResource(R.string.notes_edited),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                    )
                }
            }
            if (note.title.isNotBlank()) {
                Text(
                    note.title,
                    style = MaterialTheme.typography.titleMedium,
                    fontWeight = FontWeight.SemiBold,
                    overflow = TextOverflow.Ellipsis,
                    maxLines = 2,
                )
            }
            if (isCall) {
                val withName = note.callWith?.takeIf { it.isNotBlank() }
                Text(
                    stringResource(
                        R.string.notes_call_with,
                        withName ?: stringResource(R.string.notes_call_unknown),
                    ),
                    style = MaterialTheme.typography.bodySmall,
                    fontWeight = FontWeight.Medium,
                )
                val appLabel = note.callApp?.takeIf { it.isNotBlank() }
                if (appLabel != null) {
                    Text(
                        appLabel,
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.65f),
                    )
                }
            }
            if (note.text.isBlank() && isCall) {
                Text(
                    stringResource(R.string.notes_call_no_text),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                )
            } else {
                Text(
                    note.text,
                    style = MaterialTheme.typography.bodyMedium,
                    overflow = TextOverflow.Ellipsis,
                    maxLines = 8,
                )
            }
            if (isCall && note.callAudio.isNotEmpty()) {
                val bytes = CallAudioStore(context.filesDir).totalBytes(note.callAudio)
                val playingThis = playback.playing && playback.callId == note.callGroupId
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    Text(
                        stringResource(
                            R.string.notes_call_audio_kept,
                            note.callAudio.size,
                            formatAudioSize(bytes),
                        ),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.65f),
                        modifier = Modifier.weight(1f),
                    )
                    // Short single-line label + fixed min height: long
                    // translations used to wrap into a tall, clipped button.
                    FilledTonalButton(
                        onClick = onToggleAudio,
                        contentPadding = PaddingValues(horizontal = 12.dp, vertical = 4.dp),
                        modifier = Modifier.heightIn(min = 36.dp),
                    ) {
                        Icon(
                            if (playingThis) Icons.Filled.Stop else Icons.Filled.PlayArrow,
                            contentDescription = null,
                            modifier = Modifier.size(18.dp),
                        )
                        Spacer(Modifier.width(4.dp))
                        Text(
                            stringResource(
                                if (playingThis) R.string.notes_call_stop_audio
                                else R.string.notes_call_play
                            ),
                            maxLines = 1,
                            softWrap = false,
                        )
                    }
                }
            }
            if (isCall && note.callAudio.isNotEmpty() && note.text.isBlank()) {
                FilledTonalButton(
                    onClick = onTranscribe,
                    enabled = !transcribing,
                    modifier = Modifier
                        .fillMaxWidth()
                        .heightIn(min = 40.dp),
                    contentPadding = PaddingValues(horizontal = 12.dp, vertical = 6.dp),
                ) {
                    if (transcribing) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(16.dp),
                            strokeWidth = 2.dp,
                        )
                        Spacer(Modifier.width(8.dp))
                    }
                    Text(
                        stringResource(
                            if (transcribing) R.string.notes_call_transcribing
                            else R.string.notes_call_transcribe
                        ),
                        maxLines = 1,
                        softWrap = false,
                    )
                }
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                TextButton(onClick = onEdit) {
                    Text(stringResource(R.string.notes_edit))
                }
                Spacer(Modifier.weight(1f))
                IconButton(onClick = onCopy) {
                    Icon(
                        Icons.Outlined.ContentCopy,
                        contentDescription = stringResource(R.string.ui_copy),
                    )
                }
                IconButton(onClick = onDelete) {
                    Icon(
                        Icons.Outlined.Delete,
                        contentDescription = stringResource(R.string.notes_delete),
                    )
                }
            }
        }
    }
}

private fun formatAudioSize(bytes: Long): String = when {
    bytes >= 1024L * 1024L -> String.format(Locale.US, "%.1f MB", bytes / (1024.0 * 1024.0))
    bytes >= 1024L -> "${(bytes / 1024L).coerceAtLeast(1L)} KB"
    else -> "$bytes B"
}

@Composable
private fun NoteEditorDialog(
    initial: NoteEntry?,
    onDismiss: () -> Unit,
    onSave: (String, String) -> Unit,
) {
    var title by remember(initial?.id) { mutableStateOf(initial?.title.orEmpty()) }
    var text by remember(initial?.id) { mutableStateOf(initial?.text.orEmpty()) }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = {
            Text(
                stringResource(
                    if (initial == null) R.string.notes_editor_new_title
                    else R.string.notes_editor_edit_title
                )
            )
        },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                OutlinedTextField(
                    value = title,
                    onValueChange = { title = it },
                    label = { Text(stringResource(R.string.notes_headline_label)) },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = text,
                    onValueChange = { text = it },
                    placeholder = { Text(stringResource(R.string.notes_editor_hint)) },
                    modifier = Modifier
                        .fillMaxWidth()
                        .heightIn(min = 150.dp, max = 280.dp),
                    maxLines = 12,
                )
            }
        },
        confirmButton = {
            TextButton(
                onClick = { onSave(title, text) },
                enabled = text.isNotBlank() || initial?.callGroupId != null,
            ) {
                Text(stringResource(R.string.notes_save))
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) {
                Text(stringResource(R.string.notes_cancel))
            }
        },
    )
}
