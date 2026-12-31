package com.srs.android.ui

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material.icons.filled.Stop
import androidx.compose.material.icons.outlined.EditNote
import androidx.compose.material.icons.outlined.History
import androidx.compose.material.icons.outlined.Settings
import androidx.compose.material.icons.outlined.UploadFile
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import com.srs.android.audio.MeetingRecorder
import com.srs.android.audio.RecordingPipeline
import com.srs.android.data.AudioFormats
import com.srs.android.data.DebugLog
import com.srs.android.data.HealthMonitor
import com.srs.android.data.LogShipper
import com.srs.android.SrsApplication
import com.srs.android.R
import kotlinx.coroutines.flow.collectLatest

/**
 * The diagnostics-friendly main screen. Big record/stop FAB at the bottom,
 * live transcript card with a copy button in the middle, health pill in the
 * top-right, an inline diagnostics panel below the live transcript.
 *
 * The screen owns the [RecordingPipeline] (one per session, hangs off the
 * ViewModel-scoped scope), collects its events to update local UI state
 * and persist finalized transcriptions.
 */
@Composable
fun MainScreen(
    vm: SrsViewModel,
    onOpenNotes: () -> Unit,
    onOpenHistory: () -> Unit,
    onOpenSettings: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val context = LocalContext.current
    var snackbar by remember { mutableStateOf<String?>(null) }
    LaunchedEffect(Unit) {
        vm.consumeUpdatedNotice()?.let {
            snackbar = context.getString(R.string.settings_updates_updated_title, it)
        }
    }
    var lastError by remember { mutableStateOf<String?>(null) }
    var lastLatencyMs by remember { mutableStateOf<Long?>(null) }
    var lastChunkIndex by remember { mutableStateOf(0) }
    var showDebugLog by remember { mutableStateOf(false) }
    val health by vm.health.status.collectAsState()
    val bubble = rememberFloatingBubbleController(vm, LocalLifecycleOwner.current)
    val bubbleEnabled by vm.floatingBubble.collectAsState(false)
    val fileJob by vm.fileJob.collectAsState()
    val configuredDestination by vm.outputDestination.collectAsState("phone")
    val hostOutputAllowed by vm.hostOutputAllowed.collectAsState(false)
    // A stored "host" target is not usable while this device lacks the host's
    // remote-typing grant; fall back to the phone exactly like Settings/IME.
    val activeDestination =
        if (configuredDestination == "host" && !hostOutputAllowed) "phone" else configuredDestination

    // Two ways to use the app: a short dictation that lands in the focused
    // field, or a long meeting recording that is cut into segments and kept
    // in History. The meeting recorder is owned by the Application, so it
    // keeps running when this screen goes away.
    var appMode by rememberSaveable { mutableStateOf(AppMode.DICTATION.key) }
    val mode = AppMode.fromKey(appMode)
    val meeting = SrsApplication.instance.meeting

    // SAF picker for "transcribe an audio file".
    val pickAudio = rememberLauncherForActivityResult(
        ActivityResultContracts.OpenDocument()
    ) { uri -> if (uri != null) vm.transcribePickedFile(uri) }

    // One pipeline per MainScreen instance; it owns the recorder.
    val pipeline = remember(vm) {
        RecordingPipeline(
            recorder = vm.recorder,
            chunker = vm.chunker,
            api = vm.api,
            token = { vm.token },
            language = { vm.language.value },
            debugLog = vm.debugLog,
            chunkSecondsMillis = vm.chunkMillis.value.toLong(),
            // Remote mode must actually reach the PC from the app too: the
            // final upload carries the host-paste header, previews stay local.
            pendingStore = vm.pending,
            jobTarget = { vm.jobTarget() },
            hostOutputAllowed = { vm.hostOutputNow() },
            // Unknown (first check still running) = try now; known offline,
            // auth or server problem = park immediately.
            hostReady = {
                when (val s = vm.health.status.value) {
                    is HealthMonitor.Status.Ok -> s.ready
                    // Idle means the monitor is stopped (hidden app): never
                    // blind-retry uploads until health is actually observed.
                    HealthMonitor.Status.Idle -> false
                    else -> false
                }
            },
            previewAllowed = { (vm.health.status.value as? HealthMonitor.Status.Ok)?.let { it.ready && !it.busy } == true },
            retryPriority = { SrsApplication.instance.hasVisibleActivity },
            retryTick = SrsApplication.instance.pendingRetryTicks,
            mediaFocus = SrsApplication.instance.mediaFocus,
            // The pipeline is the single writer of user-visible history; this
            // dedupes the in-app path against the IME path.
            persistTranscript = { job, text -> SrsApplication.instance.persistJobTranscript(job, text) },
        )
    }
    val pipelineState by pipeline.state.collectAsState()
    val liveFromPipeline by pipeline.liveText.collectAsState()
    val debugEntries by vm.debugLog.events.collectAsState(emptyList())
    val sendingLogs by vm.settings.sendingLogs.collectAsState()
    // The LogShipper is always created in SrsApplication.onCreate before the
    // Activity composes, so it is safe to read here.
    val shipperStatus by SrsApplication.instance.logShipper!!.status.collectAsState()

    // As soon as the host transitions INTO Ok, retry any dictations the
    // pipeline saved while it was unreachable. `wasHostOk` starts false so an
    // already-healthy host also drains its pending queue on first compose.
    var wasHostOk by remember { mutableStateOf(false) }
    LaunchedEffect(health) {
        // Wait for the model to be READY, not merely reachable: an upload
        // during a cold load would just wait out the whole load (or time out).
        val isOk = (health as? HealthMonitor.Status.Ok)?.ready == true
        val transitioned = isOk && !wasHostOk
        wasHostOk = isOk
        if (transitioned) pipeline.flushPending()
    }

    LaunchedEffect(pipeline) {
        pipeline.events.collectLatest { ev ->
            when (ev) {
                is RecordingPipeline.Event.Transcribed -> {
                    if (!ev.partial) {
                        // The pipeline persists the final text itself, exactly
                        // once for both the app and the IME. Do NOT append here.
                        val finalText = liveFromPipeline.ifBlank { ev.text }
                        vm.debugLog.log(
                            DebugLog.Tag.COPY,
                            "final transcript",
                            "len=${finalText.length}",
                        )
                    } else {
                        vm.debugLog.log(
                            DebugLog.Tag.COPY,
                            "partial",
                            "len=${ev.text.length}",
                        )
                    }
                }
                is RecordingPipeline.Event.Error -> {
                    // Background recovery errors must not pop a snackbar over a
                    // live recording. While capturing, only current-session
                    // errors are surfaced (mirrors the IME status filter).
                    val state = pipeline.state.value
                    val capturing = state == RecordingPipeline.State.RECORDING ||
                        state == RecordingPipeline.State.STREAMING
                    val fromCurrentSession = ev.sessionId != null &&
                        ev.sessionId == pipeline.sessionId
                    if (!capturing || fromCurrentSession) {
                        lastError = ev.message
                        snackbar = ev.message
                    } else {
                        vm.debugLog.log(
                            DebugLog.Tag.ERROR,
                            "background audio job error (suppressed)",
                            ev.message.take(160),
                        )
                    }
                }
                is RecordingPipeline.Event.Preview -> {
                    // Interim display text from the PREVIEW mode; the pipeline
                    // already publishes it via liveText, so just trace it here.
                    vm.debugLog.log(
                        DebugLog.Tag.ASR,
                        "preview",
                        "len=${ev.text.length}",
                    )
                }
                is RecordingPipeline.Event.Recovered -> {
                    // A dictation saved while the host was unreachable, replayed
                    // once /health came back. The pipeline persists it itself.
                    vm.debugLog.log(
                        DebugLog.Tag.COPY,
                        "recovered transcript",
                        "len=${ev.text.length}",
                    )
                    vm.refreshPending()
                }
                is RecordingPipeline.Event.Parked -> {
                    vm.debugLog.log(
                        DebugLog.Tag.APP,
                        "audio parked for retry",
                        "id=${ev.sessionId} dest=${ev.destination} retryable=${ev.retryable}",
                    )
                }
                is RecordingPipeline.Event.Retrying -> {
                    vm.debugLog.log(
                        DebugLog.Tag.ASR,
                        "upload retry",
                        "attempt=${ev.attempt}/${ev.maxAttempts}",
                    )
                }
                is RecordingPipeline.Event.Uploaded -> {
                    lastLatencyMs = ev.latencyMs
                    lastChunkIndex = ev.chunkIndex
                }
                is RecordingPipeline.Event.NoSpeech -> {
                    val message = if (ev.silent)
                        context.getString(R.string.ui_no_speech_silent_mic)
                    else context.getString(R.string.ime_no_speech)
                    lastError = message
                    snackbar = message
                    vm.debugLog.log(
                        DebugLog.Tag.ASR,
                        "no speech detected",
                        "silent=${ev.silent} peak_amplitude=${ev.peakAmplitude}",
                    )
                }
                is RecordingPipeline.Event.QualityReport -> {
                    // Forward to the host log shipper when the user opted in.
                    if (vm.settings.sendingQuality.value) {
                        val json = org.json.JSONObject().apply {
                            put("language", ev.language)
                            put("audio_ms", ev.audioDurationMs)
                            put("transcribe_ms", ev.transcribeMs)
                            put("text_length", ev.textLength)
                            put("text_preview", ev.textPreview)
                            put("model", ev.model)
                            put("chunk_index", ev.chunkIndex)
                        }.toString()
                        SrsApplication.instance.logShipper?.enqueueQuality(json)
                    }
                }
            }
        }
    }

    LaunchedEffect(pipeline) {
        // Boost health polling while recording.
        pipeline.state.collect { vm.health.boost(it == RecordingPipeline.State.RECORDING || it == RecordingPipeline.State.STREAMING) }
    }

    // Any path back to IDLE (normal stop, error, or a failed start that left
    // the foreground notification dangling) tears down the RecordingService
    // so the sticky "Recording" notification never lingers.
    LaunchedEffect(pipeline) {
        pipeline.state.collect {
            if (it == RecordingPipeline.State.IDLE ||
                (it == RecordingPipeline.State.ERROR && !vm.recorder.isActive())) {
                com.srs.android.audio.RecordingService.stop(context)
            }
        }
    }

    // Surface what the meeting recorder reports. Without this a failed
    // segment or a busy upload would be silent.
    LaunchedEffect(meeting) {
        meeting.events.collect { ev ->
            when (ev) {
                is MeetingRecorder.Event.Error -> {
                    lastError = ev.message
                    snackbar = ev.message
                }
                is MeetingRecorder.Event.SegmentDone -> {
                    vm.debugLog.log(
                        DebugLog.Tag.ASR,
                        "meeting segment transcribed",
                        "index=${ev.index} len=${ev.text.length}",
                    )
                }
                is MeetingRecorder.Event.Finished -> {
                    vm.debugLog.log(DebugLog.Tag.ASR, "meeting finished")
                    vm.refreshPending()
                }
            }
        }
    }

    val scaffoldState = remember { SnackbarHostState() }
    LaunchedEffect(snackbar) { snackbar?.let { scaffoldState.showSnackbar(it); snackbar = null } }

    DisposableEffect(pipeline) {
        onDispose {
            // Make sure we never leave the recorder running in the background.
            pipeline.shutdown()
            com.srs.android.audio.RecordingService.stop(context)
        }
    }

    val recordingState = pipelineState
    val isCapturing = recordingState == RecordingPipeline.State.RECORDING ||
                      recordingState == RecordingPipeline.State.STREAMING
    val isRecording = recordingState == RecordingPipeline.State.RECORDING ||
                      recordingState == RecordingPipeline.State.STREAMING ||
                      recordingState == RecordingPipeline.State.UPLOADING

    // Keep the screen awake for the whole capture + upload, so a long
    // dictation is not interrupted by the display sleeping.
    val localView = LocalView.current
    DisposableEffect(isRecording) {
        localView.keepScreenOn = isRecording
        onDispose { localView.keepScreenOn = false }
    }

    val cancelCaptured: () -> Unit = {
        if (pipeline.discardCurrentRecording()) {
            com.srs.android.audio.RecordingService.stop(context)
            lastError = null
            snackbar = context.getString(R.string.recording_discarded)
            vm.refreshPending()
        } else if (pipeline.state.value == RecordingPipeline.State.UPLOADING) {
            snackbar = context.getString(R.string.recording_cancel_unavailable)
        }
    }

    Scaffold(
        snackbarHost = { SnackbarHost(scaffoldState) },
        topBar = {
            Surface(color = MaterialTheme.colorScheme.surface, tonalElevation = 1.dp) {
                // Both rows belong in one Column: a Surface is a Box, so two
                // sibling Rows draw on top of each other (the mode chips
                // overlapped the title and the health pill).
                Column(Modifier.fillMaxWidth()) {
                    Row(
                        Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 10.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        // No app name in the header: the status pill, the mode
                        // toggle and the action icons are what matters here.
                        HealthPill(health)
                        Spacer(Modifier.weight(1f))
                        IconButton(onClick = onOpenNotes) {
                            Icon(Icons.Outlined.EditNote, stringResource(R.string.notes_title))
                        }
                        IconButton(
                            onClick = {
                                if (isRecording) snackbar = context.getString(R.string.ui_stop_recording_first)
                                else pickAudio.launch(AudioFormats.IMPORT_MIME_TYPES)
                            }
                        ) { Icon(Icons.Outlined.UploadFile, stringResource(R.string.ui_cd_transcribe_media)) }
                        IconButton(onClick = onOpenHistory) {
                            Icon(Icons.Outlined.History, stringResource(R.string.history_title))
                        }
                        IconButton(onClick = onOpenSettings) {
                            Icon(Icons.Outlined.Settings, stringResource(R.string.settings_title))
                        }
                    }
                    // Dictation or meeting. The meeting recorder keeps running
                    // when this screen goes away, so the switch only changes what
                    // is shown, never what is captured.
                    Row(
                        Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, bottom = 8.dp),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        ModeButton(
                            label = stringResource(R.string.meeting_mode_dictation),
                            selected = mode == AppMode.DICTATION,
                        ) { appMode = AppMode.DICTATION.key }
                        ModeButton(
                            label = stringResource(R.string.meeting_mode_meeting),
                            selected = mode == AppMode.MEETING,
                        ) {
                            // A dictation that is still running must not become
                            // unreachable: finalize it before leaving the screen
                            // that owns its stop button.
                            if (isRecording) pipeline.stop()
                            appMode = AppMode.MEETING.key
                        }
                    }
                }
            }
        },
        floatingActionButton = {
            // Only the round record/stop toggle floats. Cancel now lives in
            // the transcript card so the tall FAB column no longer covers the
            // diagnostics and the debug-log switch below it.
            if (mode == AppMode.DICTATION) {
                RecordToggle(
                    state = recordingState,
                    onStart = {
                        if (!meeting.isActive && !vm.recorder.isActive() && !vm.recorder.isPaused()) {
                            if (!com.srs.android.audio.RecordingService.start(context)) {
                                vm.debugLog.log(
                                    DebugLog.Tag.RECORDER,
                                    "recording anchor not started",
                                    "caller=app",
                                )
                            }
                        }
                        // Previews are always on (display only); the final
                        // transcript is one batch upload.
                        pipeline.start(streamingMode = true)
                        val started = pipeline.state.value
                        if (started != RecordingPipeline.State.RECORDING &&
                            started != RecordingPipeline.State.STREAMING
                        ) {
                            com.srs.android.audio.RecordingService.stop(context)
                        }
                    },
                    onStop = {
                        pipeline.stop()
                        com.srs.android.audio.RecordingService.stop(context)
                    },
                    onLongPress = {
                        // Long-press toggles the floating mic, but only while no
                        // dictation is running so it can never start or stop one.
                        if (recordingState == RecordingPipeline.State.IDLE ||
                            recordingState == RecordingPipeline.State.ERROR
                        ) {
                            if (bubbleEnabled) {
                                bubble.disable()
                                snackbar = context.getString(R.string.bubble_toggle_off)
                            } else {
                                bubble.enable()
                                snackbar = when {
                                    !bubble.micAllowed -> context.getString(
                                        R.string.settings_bubble_needs_mic
                                    )
                                    !bubble.overlayAllowed -> context.getString(
                                        R.string.settings_bubble_needs_overlay
                                    )
                                    else -> context.getString(R.string.bubble_toggle_on)
                                }
                            }
                        }
                    },
                )
            }
        },
        floatingActionButtonPosition = FabPosition.Center,
        modifier = modifier,
    ) { padding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 16.dp, vertical = 16.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp),
        ) {
            if (mode == AppMode.MEETING) {
                MeetingCard(
                    recorder = meeting,
                    onCopyTranscript = { text ->
                        val ok = runCatching {
                            copyToClipboard(context, text); true
                        }.getOrDefault(false)
                        snackbar = if (ok) context.getString(R.string.meeting_copied)
                        else context.getString(R.string.ui_clipboard_write_failed)
                    },
                )
                MeetingSettings(
                    segmentMillis = vm.meetingSegmentMillis.collectAsState().value,
                    recordCalls = vm.recordCalls.collectAsState().value,
                    onSegmentMillis = { vm.setMeetingSegmentMillis(it) },
                    onRecordCalls = { vm.setRecordCalls(it) },
                )
                Spacer(Modifier.height(40.dp))
                return@Column
            }

            when (val job = fileJob) {
                is SrsViewModel.FileJob.Working -> ListItem(
                    headlineContent = { Text(stringResource(R.string.ui_transcribing_file, job.name)) },
                    supportingContent = { Text(stringResource(R.string.ui_uploading_to_host)) },
                    trailingContent = {
                        CircularProgressIndicator(modifier = Modifier.size(24.dp))
                    },
                )
                is SrsViewModel.FileJob.Done -> FileTranscriptCard(
                    name = job.name,
                    text = job.text,
                    onCopy = {
                        val ok = runCatching {
                            copyToClipboard(context, job.text); true
                        }.getOrDefault(false)
                        snackbar = if (ok) context.getString(R.string.ui_copied_chars, job.text.length)
                        else context.getString(R.string.ui_clipboard_write_failed)
                    },
                    onDismiss = { vm.clearFileJob() },
                )
                is SrsViewModel.FileJob.Failed -> LaunchedEffect(job) {
                    snackbar = context.getString(R.string.ui_file_transcription_failed, job.message)
                    vm.clearFileJob()
                }
                is SrsViewModel.FileJob.Saved -> ListItem(
                    headlineContent = { Text(job.name) },
                    supportingContent = { Text(stringResource(R.string.ui_saved_open_history, job.message)) },
                )
                is SrsViewModel.FileJob.Empty -> ListItem(
                    headlineContent = { Text(job.name) },
                    supportingContent = { Text(stringResource(R.string.ui_no_speech_audio_job_completed)) },
                )
                SrsViewModel.FileJob.Idle -> Unit
            }

            LiveTranscriptCard(
                text = liveFromPipeline,
                onCopy = {
                    val txt = liveFromPipeline
                    val ok = runCatching { copyToClipboard(context, txt); true }.getOrDefault(false)
                    vm.debugLog.log(
                        DebugLog.Tag.COPY,
                        if (ok) "copied to clipboard" else "clipboard write failed",
                        "len=${txt.length}",
                    )
                    snackbar = if (ok) context.getString(R.string.ui_copied_chars, txt.length)
                    else context.getString(R.string.ui_clipboard_write_failed)
                },
                state = pipelineState,
                destination = activeDestination,
                hostOutputAllowed = hostOutputAllowed,
                onSelectDestination = { dest ->
                    if (dest == "host" && !hostOutputAllowed) {
                        snackbar = context.getString(R.string.ime_remote_not_allowed)
                    } else {
                        // Apply to the job while it is still recording before
                        // writing the preference: Stop may follow immediately.
                        // No-op after Stop, so an upload keeps its frozen target.
                        pipeline.updateDestination(dest)
                        vm.setOutputDestination(dest)
                        vm.debugLog.log(
                            DebugLog.Tag.APP,
                            "main destination selected",
                            "dest=$dest state=${pipeline.state.value}",
                        )
                    }
                },
                onCancel = if (isCapturing) cancelCaptured else null,
            )

            DiagnosticsPanel(
                pipelineState = pipelineState,
                health = health,
                lastError = lastError,
                lastLatencyMs = lastLatencyMs,
                lastChunkIndex = lastChunkIndex,
            )

            ListItem(
                headlineContent = { Text(stringResource(R.string.settings_bubble_toggle)) },
                supportingContent = {
                    Text(
                        when {
                            !bubbleEnabled -> stringResource(R.string.settings_bubble_off)
                            !bubble.accessibilityEnabled ->
                                stringResource(R.string.settings_bubble_insert_off_short)
                            else -> stringResource(R.string.settings_bubble_on)
                        }
                    )
                },
                trailingContent = {
                    Switch(
                        checked = bubbleEnabled,
                        onCheckedChange = { want ->
                            if (want) {
                                bubble.enable()
                                when {
                                    !bubble.micAllowed -> snackbar = context.getString(
                                        R.string.settings_bubble_needs_mic
                                    )
                                    !bubble.overlayAllowed -> snackbar = context.getString(
                                        R.string.settings_bubble_needs_overlay
                                    )
                                }
                            } else {
                                bubble.disable()
                            }
                        },
                    )
                },
            )

            ListItem(
                headlineContent = { Text(stringResource(R.string.show_debug_log)) },
                trailingContent = {
                    Switch(checked = showDebugLog, onCheckedChange = { showDebugLog = it })
                },
            )

            if (showDebugLog) {
                DebugLogPanel(
                    entries = debugEntries,
                    sendingLogs = sendingLogs,
                    onToggleSendLogs = { on ->
                        vm.setSendingLogs(on)
                        if (on) SrsApplication.instance.logShipper?.start()
                    },
                    shipperStatus = shipperStatus,
                    onCopyAll = {
                        val txt = vm.debugLog.toClipboardText()
                        val ok = runCatching { copyToClipboard(context, txt); true }.getOrDefault(false)
                        vm.debugLog.log(
                            DebugLog.Tag.COPY,
                            if (ok) "debug log copied (${txt.length} chars)" else "debug log copy failed",
                        )
                        snackbar = if (ok) context.getString(R.string.ui_debug_log_copied)
                        else context.getString(R.string.ui_debug_log_copy_failed)
                    },
                    onClear = { vm.debugLog.clear() },
                )
            }

            // Room to scroll the last card clear of the floating stop button.
            Spacer(Modifier.height(if (isCapturing) 130.dp else 40.dp))
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun LiveTranscriptCard(
    text: String,
    onCopy: () -> Unit,
    state: RecordingPipeline.State,
    destination: String,
    hostOutputAllowed: Boolean,
    onSelectDestination: (String) -> Unit,
    onCancel: (() -> Unit)? = null,
) {
    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(stringResource(R.string.ui_live_transcription), style = MaterialTheme.typography.titleSmall)
                Spacer(Modifier.weight(1f))
                Text(state.name, style = MaterialTheme.typography.labelSmall)
            }
            // Destination can be changed right here, before or during a live
            // dictation. The pipeline freezes it at Stop, so switching to PC
            // or Notes while recording changes where this take is delivered.
            Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                Text(
                    stringResource(R.string.settings_dictation_target),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.65f),
                )
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    FilterChip(
                        selected = destination == "phone",
                        onClick = { onSelectDestination("phone") },
                        label = { Text(stringResource(R.string.dictation_phone)) },
                    )
                    FilterChip(
                        selected = destination == "host",
                        onClick = { onSelectDestination("host") },
                        enabled = hostOutputAllowed,
                        label = { Text(stringResource(R.string.dictation_host)) },
                    )
                    FilterChip(
                        selected = destination == "notes",
                        onClick = { onSelectDestination("notes") },
                        label = { Text(stringResource(R.string.dictation_notes)) },
                    )
                }
                if (!hostOutputAllowed) {
                    Text(
                        stringResource(R.string.dictation_host_not_allowed),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.65f),
                    )
                }
            }
            Surface(
                color = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.5f),
                shape = RoundedCornerShape(8.dp),
                modifier = Modifier
                    .fillMaxWidth()
                    .heightIn(min = 120.dp, max = 360.dp),
            ) {
                Text(
                    text = text.ifBlank { "…" },
                    modifier = Modifier
                        .verticalScroll(rememberScrollState())
                        .padding(12.dp),
                    style = MaterialTheme.typography.bodyLarge,
                    fontFamily = FontFamily.Monospace,
                )
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                CopyButton(text = text, onCopy = onCopy)
                Spacer(Modifier.weight(1f))
                if (onCancel != null) {
                    OutlinedButton(onClick = onCancel) {
                        Icon(Icons.Filled.Close, contentDescription = null)
                        Spacer(Modifier.width(6.dp))
                        Text(stringResource(R.string.cancel_recording))
                    }
                }
            }
        }
    }
}

@Composable
private fun FileTranscriptCard(
    name: String,
    text: String,
    onCopy: () -> Unit,
    onDismiss: () -> Unit,
) {
    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(stringResource(R.string.ui_file_transcript), style = MaterialTheme.typography.titleSmall)
                Spacer(Modifier.weight(1f))
                IconButton(onClick = onDismiss) {
                    Icon(Icons.Default.Close, stringResource(R.string.ui_cd_dismiss))
                }
            }
            Text(name, style = MaterialTheme.typography.labelSmall)
            Surface(
                color = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.5f),
                shape = RoundedCornerShape(8.dp),
                modifier = Modifier
                    .fillMaxWidth()
                    .heightIn(min = 80.dp, max = 360.dp),
            ) {
                Text(
                    text = text,
                    modifier = Modifier
                        .verticalScroll(rememberScrollState())
                        .padding(12.dp),
                    style = MaterialTheme.typography.bodyLarge,
                    fontFamily = FontFamily.Monospace,
                )
            }
            Row {
                CopyButton(text = text, onCopy = onCopy)
                Spacer(Modifier.weight(1f))
            }
        }
    }
}

private fun copyToClipboard(ctx: Context, text: String) {
    if (text.isBlank()) return
    val clipboard = ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
    clipboard.setPrimaryClip(ClipData.newPlainText("transcription", text))
}

/**
 * The two ways to use the app. The switch only changes what is on screen; a
 * running meeting keeps recording in the background either way.
 */
enum class AppMode(val key: String) {
    DICTATION("dictation"),
    MEETING("meeting");

    companion object {
        fun fromKey(key: String?): AppMode = when (key) {
            MEETING.key -> MEETING
            else -> DICTATION
        }
    }
}

/**
 * One segment of the mode switch. The active one is a filled primary button
 * and the other is outlined; previously the active one was rendered disabled
 * (grey), which made the selected mode look like the unavailable one.
 */
@Composable
private fun ModeButton(label: String, selected: Boolean, onSelect: () -> Unit) {
    if (selected) {
        Button(onClick = onSelect) { Text(label) }
    } else {
        OutlinedButton(onClick = onSelect) { Text(label) }
    }
}
