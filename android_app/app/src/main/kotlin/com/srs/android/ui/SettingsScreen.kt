package com.srs.android.ui

import android.Manifest
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import android.widget.Toast
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.*
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.password
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import com.srs.android.BuildConfig
import com.srs.android.R
import com.srs.android.SrsApplication
import com.srs.android.audio.CallAppCatalog
import com.srs.android.data.CallerExclusions
import com.srs.android.data.HealthMonitor
import com.srs.android.data.HostUrl
import com.srs.android.data.LocaleHelper
import com.srs.android.data.NotesExporter
import com.srs.android.data.SettingsStore
import com.srs.android.data.UpdatePolicy
import com.srs.android.data.UpdateStatePolicy
import com.srs.android.ui.SrsViewModel.SaveUpdateResult
import com.srs.android.ui.SrsViewModel.UpdateUiState
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale
import kotlin.math.roundToInt

/**
 * Lightweight in-app settings surface: dictation target, keyboard setup,
 * streaming toggle, language code, editable host/port/device, re-pair /
 * disconnect.
 *
 * Most of the time the user lives on MainScreen. Settings opens via the
 * overflow menu when the user wants to change the streaming mode, the
 * language, where dictation lands (this phone vs the host PC), how to set the
 * app up as a keyboard, or re-pair when the host identity changed or the
 * pairing was reset.
 */
@Composable
@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
fun SettingsScreen(
    vm: SrsViewModel,
    onBack: () -> Unit,
    onUnpair: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val language by vm.language.collectAsState(initial = "auto")
    val host by vm.host.collectAsState()
    val port by vm.port.collectAsState()
    val deviceName by vm.deviceName.collectAsState()
    val isPaired by vm.isPaired.collectAsState()
    val pairRole by vm.pairRole.collectAsState()
    val pairScopes by vm.pairScopes.collectAsState()
    val healthStatus by vm.health.status.collectAsState()
    val outputDestination by vm.outputDestination.collectAsState("phone")
    val hostOutputAllowed by vm.hostOutputAllowed.collectAsState(false)
    val ignoredCallApps by vm.ignoredCallApps.collectAsState(emptySet())
    val excludedCallers by vm.excludedCallers.collectAsState()
    val excludedCallerParseErrors by vm.excludedCallerParseErrors.collectAsState()
    val recordCalls by vm.recordCalls.collectAsState(false)
    val pauseMediaOnRecord by vm.pauseMediaOnRecord.collectAsState(true)
    val callAudioRetentionDays by vm.callAudioRetentionDays.collectAsState(30)
    val callAudioMaxMb by vm.callAudioMaxMb.collectAsState(1024)
    val sendingLogs by vm.settings.sendingLogs.collectAsState()
    val sendingQuality by vm.settings.sendingQuality.collectAsState()
    val keyboardHeightFraction by vm.keyboardHeightFraction.collectAsState()
    val autoStart by vm.autoStart.collectAsState()
    val livePreview by vm.livePreview.collectAsState()
    val compactKeyboard by vm.compactKeyboard.collectAsState()
    val metadataRetentionDays by vm.metadataRetentionDays.collectAsState()
    val uiLanguage by vm.uiLanguage.collectAsState()
    val fillerCleanup by vm.fillerCleanup.collectAsState()
    val micTest by vm.micTest.collectAsState()
    val bubbleEnabled by vm.floatingBubble.collectAsState(false)
    val externalCopies by vm.externalCopies.collectAsState()
    val externalCopyStatus by vm.externalCopyStatus.collectAsState()
    val updateUiState by vm.updateUiState.collectAsState()
    val updateAutoCheck by vm.updateAutoCheck.collectAsState()
    val updateAutoInstall by vm.updateAutoInstall.collectAsState()
    val updateInfo by vm.updateInfo.collectAsState()
    val updateRepoRaw by vm.updateRepoRaw.collectAsState()
    var repoDraft by remember { mutableStateOf("") }
    var repoLoaded by remember { mutableStateOf(false) }
    var repoEdited by remember { mutableStateOf(false) }
    var repoFocused by remember { mutableStateOf(false) }
    var tokenDraft by remember { mutableStateOf("") }
    var tokenEdited by remember { mutableStateOf(false) }
    var saveResultError by remember { mutableStateOf<SaveUpdateResult?>(null) }

    LaunchedEffect(updateRepoRaw) {
        if (!repoLoaded) {
            repoDraft = updateRepoRaw.ifBlank { UpdatePolicy.DEFAULT_REPO }
            repoLoaded = true
        } else if (!repoEdited && !repoFocused) {
            repoDraft = updateRepoRaw.ifBlank { UpdatePolicy.DEFAULT_REPO }
        }
    }
    LaunchedEffect(Unit) {
        val loaded = vm.loadUpdateTokenDraft()
        if (!tokenEdited) tokenDraft = loaded
    }

    var languageDraft by remember(language) { mutableStateOf(language) }

    var hostDraft by remember(host) { mutableStateOf(host) }
    var portDraft by remember(port) { mutableStateOf(port.toString()) }
    var deviceDraft by remember(deviceName) { mutableStateOf(deviceName) }
    var heightDraft by remember(keyboardHeightFraction) { mutableStateOf(keyboardHeightFraction) }

    val context = LocalContext.current
    val versionText = remember { appVersionText(context) }
    val updatedText = remember { appUpdatedText(context) }

    // Changing the app language has to rebuild the whole UI. On Android 13+
    // the platform does it for us; on older releases we recreate the Activity
    // ourselves, because only the Activity can be rebuilt.
    fun selectLanguage(tag: String) {
        vm.setUiLanguage(tag)
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
            context.findActivity()?.recreate()
        }
    }
    val lifecycleOwner = LocalLifecycleOwner.current
    val bubble = rememberFloatingBubbleController(vm, lifecycleOwner)
    var resumed by remember {
        mutableStateOf(lifecycleOwner.lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED))
    }
    val app = SrsApplication.instance
    val uiScope = rememberCoroutineScope()
    val callExemptionEnabled = bubble.accessibilityEnabled
    var installAllowed by remember {
        mutableStateOf(context.packageManager.canRequestPackageInstalls())
    }
    var callLogAllowed by remember {
        mutableStateOf(
            ContextCompat.checkSelfPermission(context, Manifest.permission.READ_CALL_LOG) ==
                PackageManager.PERMISSION_GRANTED
        )
    }
    var contactsAllowed by remember {
        mutableStateOf(
            ContextCompat.checkSelfPermission(context, Manifest.permission.READ_CONTACTS) ==
                PackageManager.PERMISSION_GRANTED
        )
    }
    var showAppPicker by remember { mutableStateOf(false) }
    var appList by remember { mutableStateOf<List<CallAppCatalog.AppChoice>>(emptyList()) }
    var appQuery by remember { mutableStateOf("") }
    var showExcludedClearConfirm by remember { mutableStateOf(false) }
    var showExcludedAdd by remember { mutableStateOf(false) }
    var excludedNumberDraft by remember { mutableStateOf("") }
    var excludedNumberError by remember { mutableStateOf(false) }
    var diagRecords by remember { mutableStateOf(0) }
    var diagBytes by remember { mutableStateOf(0L) }
    var callAudioBytes by remember { mutableStateOf(0L) }
    var callAudioFiles by remember { mutableStateOf(0) }

    fun refreshDiagStats() {
        diagRecords = app.callDiagnostics.lineCount()
        diagBytes = app.callDiagnostics.sizeBytes()
    }
    fun refreshCallAudioStats() {
        uiScope.launch {
            val (bytes, files) = withContext(Dispatchers.IO) {
                app.callAudio.totalBytes() to app.callAudio.totalFileCount()
            }
            callAudioBytes = bytes
            callAudioFiles = files
        }
    }
    fun refreshPermissions() {
        bubble.refresh()
        callLogAllowed = ContextCompat.checkSelfPermission(
            context, Manifest.permission.READ_CALL_LOG
        ) == PackageManager.PERMISSION_GRANTED
        contactsAllowed = ContextCompat.checkSelfPermission(
            context, Manifest.permission.READ_CONTACTS
        ) == PackageManager.PERMISSION_GRANTED
        installAllowed = context.packageManager.canRequestPackageInstalls()
    }
    val callMetadataLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { refreshPermissions() }
    LaunchedEffect(showAppPicker) {
        if (showAppPicker && appList.isEmpty()) {
            appList = withContext(Dispatchers.IO) {
                CallAppCatalog.launchableApps(context, ignoredCallApps)
            }
        }
    }
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_RESUME -> {
                    resumed = true
                    refreshPermissions()
                }
                Lifecycle.Event.ON_PAUSE -> resumed = false
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    val openUpdateInstallSettings: () -> Unit = {
        runCatching {
            context.startActivity(
                Intent(
                    Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:${context.packageName}"),
                ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            )
        }
    }
    val openReleaseUrl: (String) -> Unit = { url ->
        runCatching {
            context.startActivity(
                Intent(Intent.ACTION_VIEW, Uri.parse(url))
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            )
        }
    }
    LaunchedEffect(resumed) {
        // Poll only while the screen is actually resumed. While the system
        // permission screen is on top, no binder polling and no FGS start can
        // happen from the background.
        if (!resumed) return@LaunchedEffect
        refreshDiagStats()
        refreshCallAudioStats()
        while (true) {
            refreshPermissions()
            vm.refreshUpdateInstallBlocked()
            delay(1_000L)
        }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(stringResource(R.string.settings_title)) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = stringResource(R.string.ui_cd_back))
                    }
                },
            )
        },
        modifier = modifier.fillMaxSize(),
    ) { padding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .verticalScroll(rememberScrollState())
                .padding(24.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp),
        ) {
            Section(stringResource(R.string.settings_dictation_target)) {
                val effectiveDestination =
                    if (outputDestination == "host" && !hostOutputAllowed) "phone" else outputDestination
                RadioButtonRow(
                    selected = effectiveDestination == "phone",
                    title = stringResource(R.string.dictation_phone),
                    subtitle = stringResource(R.string.dictation_phone_desc),
                    onSelect = { vm.setOutputDestination("phone") },
                )
                RadioButtonRow(
                    selected = effectiveDestination == "host",
                    title = stringResource(R.string.dictation_host),
                    subtitle = if (hostOutputAllowed) stringResource(R.string.dictation_host_desc)
                    else stringResource(R.string.dictation_host_not_allowed),
                    onSelect = { if (hostOutputAllowed) vm.setOutputDestination("host") },
                    enabled = hostOutputAllowed,
                )
                RadioButtonRow(
                    selected = effectiveDestination == "notes",
                    title = stringResource(R.string.dictation_notes),
                    subtitle = stringResource(R.string.dictation_notes_desc),
                    onSelect = { vm.setOutputDestination("notes") },
                )
            }

            Section(stringResource(R.string.settings_recording_section)) {
                ListItem(
                    headlineContent = { Text(stringResource(R.string.settings_pause_media)) },
                    supportingContent = { Text(stringResource(R.string.settings_pause_media_desc)) },
                    trailingContent = {
                        Switch(
                            checked = pauseMediaOnRecord,
                            onCheckedChange = { vm.setPauseMediaOnRecord(it) },
                        )
                    },
                )
            }

            Section(stringResource(R.string.settings_call_recording_section)) {
                ListItem(
                    headlineContent = { Text(stringResource(R.string.meeting_record_calls)) },
                    supportingContent = { Text(stringResource(R.string.meeting_record_calls_desc)) },
                    trailingContent = {
                        Switch(checked = recordCalls, onCheckedChange = { vm.setRecordCalls(it) })
                    },
                )
                if (!callExemptionEnabled) {
                    // Android silences the microphone in call mode without the
                    // accessibility-service exemption; recording would be silent.
                    Text(
                        stringResource(R.string.settings_call_mic_disabled),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                    OutlinedButton(
                        onClick = {
                            context.startActivity(
                                Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)
                                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                            )
                        },
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text(stringResource(R.string.settings_call_mic_open))
                    }
                }
                Text(
                    stringResource(R.string.settings_call_apps_title),
                    style = MaterialTheme.typography.titleSmall,
                )
                Text(
                    stringResource(R.string.settings_call_apps_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                if (ignoredCallApps.isEmpty()) {
                    Text(
                        stringResource(R.string.settings_no_ignored_call_apps),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                } else {
                    ignoredCallApps
                        .sortedBy { (CallAppCatalog.appLabel(context, it) ?: it).lowercase() }
                        .forEach { pkg ->
                            val label = CallAppCatalog.appLabel(context, pkg) ?: pkg
                            Row(verticalAlignment = Alignment.CenterVertically) {
                                Column(Modifier.weight(1f)) {
                                    Text(label, style = MaterialTheme.typography.bodyMedium)
                                    if (label != pkg) {
                                        Text(
                                            pkg,
                                            style = MaterialTheme.typography.labelSmall,
                                            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                                        )
                                    }
                                }
                                TextButton(onClick = { vm.unignoreCallApp(pkg) }) {
                                    Text(stringResource(R.string.settings_remove))
                                }
                            }
                        }
                    TextButton(onClick = { vm.clearIgnoredCallApps() }) {
                        Text(stringResource(R.string.settings_clear_ignored_call_apps))
                    }
                }
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Button(onClick = { showAppPicker = true }) {
                        Text(stringResource(R.string.settings_call_apps_choose))
                    }
                }
                Text(
                    stringResource(R.string.settings_call_excluded_title),
                    style = MaterialTheme.typography.titleSmall,
                )
                Text(
                    stringResource(R.string.settings_call_excluded_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                if (excludedCallerParseErrors > 0) {
                    Text(
                        stringResource(
                            R.string.settings_call_excluded_invalid_saved,
                            excludedCallerParseErrors,
                        ),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                }
                if (excludedCallers.isEmpty()) {
                    Text(
                        stringResource(R.string.settings_no_excluded_callers),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                } else {
                    excludedCallers.forEach { entry ->
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Column(Modifier.weight(1f)) {
                                Text(entry.label, style = MaterialTheme.typography.bodyMedium)
                                val secondary = listOfNotNull(
                                    entry.number?.takeIf { it.isNotBlank() && it != entry.label },
                                    entry.name?.takeIf { it.isNotBlank() && it != entry.label },
                                ).distinct().joinToString(" · ")
                                if (secondary.isNotEmpty()) {
                                    Text(
                                        secondary,
                                        style = MaterialTheme.typography.labelSmall,
                                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                                    )
                                }
                            }
                            TextButton(onClick = { vm.unexcludeCaller(entry) }) {
                                Text(stringResource(R.string.settings_remove))
                            }
                        }
                    }
                    TextButton(onClick = { showExcludedClearConfirm = true }) {
                        Text(stringResource(R.string.settings_call_excluded_clear))
                    }
                }
                OutlinedButton(
                    onClick = {
                        excludedNumberDraft = ""
                        excludedNumberError = false
                        showExcludedAdd = true
                    },
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(stringResource(R.string.settings_call_excluded_add))
                }
                Text(
                    stringResource(R.string.settings_call_metadata_title),
                    style = MaterialTheme.typography.titleSmall,
                )
                Text(
                    stringResource(R.string.settings_call_metadata_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                Text(
                    stringResource(
                        R.string.settings_call_metadata_status,
                        stringResource(if (callLogAllowed) R.string.yes else R.string.no),
                        stringResource(if (contactsAllowed) R.string.yes else R.string.no),
                    ),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                if (!callLogAllowed || !contactsAllowed) {
                    OutlinedButton(
                        onClick = {
                            callMetadataLauncher.launch(
                                arrayOf(
                                    Manifest.permission.READ_CALL_LOG,
                                    Manifest.permission.READ_CONTACTS,
                                )
                            )
                        },
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text(stringResource(R.string.settings_call_metadata_grant))
                    }
                }
            }

            Section(stringResource(R.string.settings_call_audio_title)) {
                Text(
                    stringResource(R.string.settings_call_audio_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                Text(
                    stringResource(
                        R.string.settings_call_audio_usage,
                        formatCallAudioSize(callAudioBytes),
                        callAudioFiles,
                    ),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.primary,
                )
                Text(
                    stringResource(R.string.settings_call_audio_retention),
                    style = MaterialTheme.typography.titleSmall,
                )
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    for (days in listOf(30, 90, 180, 365, 0)) {
                        val label = if (days == 0) {
                            stringResource(R.string.settings_retention_never)
                        } else {
                            stringResource(R.string.settings_retention_days, days)
                        }
                        if (callAudioRetentionDays == days) {
                            Button(onClick = {}) { Text(label) }
                        } else {
                            OutlinedButton(onClick = {
                                uiScope.launch {
                                    vm.updateCallAudioRetentionDays(days)
                                    refreshCallAudioStats()
                                }
                            }) { Text(label) }
                        }
                    }
                }
                Text(
                    stringResource(R.string.settings_call_audio_limit),
                    style = MaterialTheme.typography.titleSmall,
                )
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    for (mb in listOf(100, 250, 500, 1024, 2048, 5120, 0)) {
                        val label = if (mb == 0) {
                            stringResource(R.string.settings_call_audio_unlimited)
                        } else {
                            callAudioLimitLabel(mb)
                        }
                        if (callAudioMaxMb == mb) {
                            Button(onClick = {}) { Text(label) }
                        } else {
                            OutlinedButton(onClick = {
                                uiScope.launch {
                                    vm.updateCallAudioMaxMb(mb)
                                    refreshCallAudioStats()
                                }
                            }) { Text(label) }
                        }
                    }
                }
                OutlinedButton(
                    onClick = {
                        uiScope.launch {
                            vm.clearCallAudioNow()
                            refreshCallAudioStats()
                            Toast.makeText(
                                context,
                                R.string.settings_call_audio_cleared,
                                Toast.LENGTH_SHORT,
                            ).show()
                        }
                    },
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(stringResource(R.string.settings_call_audio_clear))
                }
            }

            Section(stringResource(R.string.settings_external_section)) {
                Text(
                    stringResource(R.string.settings_external_toggle_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                ListItem(
                    headlineContent = { Text(stringResource(R.string.settings_external_toggle)) },
                    trailingContent = {
                        Switch(
                            checked = externalCopies,
                            onCheckedChange = { vm.setExternalCopies(it) },
                        )
                    },
                )
                when (val st = externalCopyStatus) {
                    SrsViewModel.ExternalCopyStatus.Idle -> Unit
                    is SrsViewModel.ExternalCopyStatus.Copying -> Text(
                        stringResource(R.string.settings_external_copying, st.done, st.total),
                        style = MaterialTheme.typography.bodySmall,
                    )
                    is SrsViewModel.ExternalCopyStatus.Done -> Text(
                        stringResource(R.string.settings_external_copied, st.copied),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.primary,
                    )
                    is SrsViewModel.ExternalCopyStatus.Error -> Text(
                        stringResource(R.string.settings_external_copy_failed, st.message),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                }
                OutlinedButton(
                    onClick = { vm.copyEverythingNow() },
                    enabled = externalCopies &&
                        externalCopyStatus !is SrsViewModel.ExternalCopyStatus.Copying,
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(stringResource(R.string.settings_external_copy_now))
                }
            }

            Section(stringResource(R.string.settings_call_diagnostics_title)) {
                Text(
                    stringResource(R.string.settings_call_diagnostics_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                if (diagRecords == 0) {
                    Text(
                        stringResource(R.string.settings_call_diagnostics_empty),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                } else {
                    Text(
                        stringResource(
                            R.string.settings_call_diagnostics_stats,
                            diagRecords,
                            (diagBytes / 1024L).coerceAtLeast(1L).toInt(),
                        ),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                }
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedButton(
                        onClick = {
                            uiScope.launch {
                                val text = withContext(Dispatchers.IO) {
                                    app.callDiagnostics.loadText()
                                }
                                if (text.isBlank()) {
                                    Toast.makeText(
                                        context,
                                        R.string.settings_call_diagnostics_empty,
                                        Toast.LENGTH_SHORT,
                                    ).show()
                                } else {
                                    val ok = runCatching {
                                        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE)
                                            as ClipboardManager
                                        cm.setPrimaryClip(
                                            ClipData.newPlainText("VoxNote call diagnostics", text)
                                        )
                                        true
                                    }.getOrDefault(false)
                                    Toast.makeText(
                                        context,
                                        if (ok) R.string.settings_call_diagnostics_copied
                                        else R.string.settings_call_diagnostics_failed,
                                        Toast.LENGTH_SHORT,
                                    ).show()
                                }
                            }
                        },
                    ) {
                        Text(stringResource(R.string.ui_copy))
                    }
                    OutlinedButton(
                        onClick = {
                            uiScope.launch {
                                val text = withContext(Dispatchers.IO) {
                                    app.callDiagnostics.loadText()
                                }
                                if (text.isBlank()) {
                                    Toast.makeText(
                                        context,
                                        R.string.settings_call_diagnostics_empty,
                                        Toast.LENGTH_SHORT,
                                    ).show()
                                } else {
                                    val name = withContext(Dispatchers.IO) {
                                        NotesExporter.saveCallDiagnosticsToDownloads(
                                            context, text, System.currentTimeMillis()
                                        )
                                    }
                                    Toast.makeText(
                                        context,
                                        if (name != null) {
                                            context.getString(
                                                R.string.settings_call_diagnostics_exported, name
                                            )
                                        } else {
                                            context.getString(R.string.settings_call_diagnostics_failed)
                                        },
                                        Toast.LENGTH_SHORT,
                                    ).show()
                                    refreshDiagStats()
                                }
                            }
                        },
                    ) {
                        Text(stringResource(R.string.settings_call_diagnostics_export))
                    }
                    OutlinedButton(
                        onClick = {
                            app.callDiagnostics.clear()
                            refreshDiagStats()
                        },
                    ) {
                        Text(stringResource(R.string.ui_clear))
                    }
                }
            }

            Section(stringResource(R.string.settings_keyboard_setup)) {
                Button(
                    onClick = {
                        context.startActivity(
                            Intent(Settings.ACTION_INPUT_METHOD_SETTINGS)
                                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        )
                    },
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(stringResource(R.string.enable_srs_voice_input))
                }
                Text(
                    stringResource(R.string.keyboard_step_two),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
            }

            Section(stringResource(R.string.kb_settings_section)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(
                        stringResource(R.string.kb_settings_height),
                        style = MaterialTheme.typography.bodyLarge,
                    )
                    Spacer(Modifier.weight(1f))
                    Text(
                        "${(heightDraft * 100).roundToInt()}%",
                        style = MaterialTheme.typography.bodyLarge,
                    )
                }
                Slider(
                    value = heightDraft,
                    onValueChange = { heightDraft = it },
                    onValueChangeFinished = { vm.setKeyboardHeightFraction(heightDraft) },
                    valueRange = 0.15f..0.55f,
                    steps = 39,
                    enabled = !compactKeyboard,
                )
                Text(
                    stringResource(R.string.kb_settings_height_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                ListItem(
                    headlineContent = { Text(stringResource(R.string.kb_settings_compact)) },
                    supportingContent = { Text(stringResource(R.string.kb_settings_compact_desc)) },
                    trailingContent = {
                        Switch(checked = compactKeyboard, onCheckedChange = { vm.setCompactKeyboard(it) })
                    },
                )
                ListItem(
                    headlineContent = { Text(stringResource(R.string.kb_settings_autostart)) },
                    supportingContent = { Text(stringResource(R.string.kb_settings_autostart_desc)) },
                    trailingContent = {
                        Switch(checked = autoStart, onCheckedChange = { vm.setAutoStart(it) })
                    },
                )
                ListItem(
                    headlineContent = { Text(stringResource(R.string.kb_settings_livepreview)) },
                    supportingContent = { Text(stringResource(R.string.kb_settings_livepreview_desc)) },
                    trailingContent = {
                        Switch(checked = livePreview, onCheckedChange = { vm.setLivePreview(it) })
                    },
                )
                ListItem(
                    headlineContent = { Text(stringResource(R.string.kb_settings_filler)) },
                    supportingContent = { Text(stringResource(R.string.kb_settings_filler_desc)) },
                    trailingContent = {
                        Switch(checked = fillerCleanup, onCheckedChange = { vm.setFillerCleanup(it) })
                    },
                )
            }

            Section(stringResource(R.string.settings_bubble_section)) {
                Text(
                    stringResource(R.string.settings_bubble_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                ListItem(
                    headlineContent = { Text(stringResource(R.string.settings_bubble_toggle)) },
                    supportingContent = {
                        Text(
                            stringResource(
                                if (bubbleEnabled) R.string.settings_bubble_on
                                else R.string.settings_bubble_off
                            )
                        )
                    },
                    trailingContent = {
                        Switch(
                            checked = bubbleEnabled,
                            onCheckedChange = { want ->
                                if (want) bubble.enable() else bubble.disable()
                            },
                        )
                    },
                )
                if (!bubble.micAllowed) {
                    Text(
                        stringResource(R.string.settings_bubble_needs_mic),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                }
                if (!bubble.overlayAllowed) {
                    Text(
                        stringResource(R.string.settings_bubble_needs_overlay),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                    Button(
                        onClick = {
                            // This standalone button only grants the permission;
                            // it must not turn an abandoned enable request back on.
                            bubble.cancelPendingEnable()
                            bubble.openOverlaySettings()
                        },
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text(stringResource(R.string.settings_bubble_open_overlay))
                    }
                }
                if (callExemptionEnabled) {
                    Text(
                        stringResource(R.string.settings_bubble_insert_on),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.primary,
                    )
                } else {
                    Text(
                        stringResource(R.string.settings_bubble_needs_accessibility),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                    OutlinedButton(
                        onClick = {
                            context.startActivity(
                                Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)
                                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                            )
                        },
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text(stringResource(R.string.settings_bubble_open_accessibility))
                    }
                }
            }

            Section(stringResource(R.string.settings_ui_language)) {
                Text(
                    stringResource(R.string.settings_ui_language_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    LanguageButton(
                        label = stringResource(R.string.settings_ui_language_system),
                        selected = uiLanguage == LocaleHelper.SYSTEM,
                    ) { selectLanguage(LocaleHelper.SYSTEM) }
                    for (tag in LocaleHelper.SUPPORTED) {
                        LanguageButton(
                            label = stringResource(languageLabelFor(tag)),
                            selected = uiLanguage == tag,
                        ) { selectLanguage(tag) }
                    }
                }
            }

            Section(stringResource(R.string.connection)) {
                val hostEntryDraft = HostUrl.parseEntry(hostDraft)
                val hostDraftInvalid = hostDraft.isNotBlank() && hostEntryDraft == null
                val inlinePortDraft = hostEntryDraft?.port
                val portDraftInt = portDraft.toIntOrNull()
                val effectivePortDraft = if (inlinePortDraft != null && portDraft == port.toString()) {
                    inlinePortDraft
                } else {
                    portDraftInt ?: port
                }
                val connectionValid = hostEntryDraft != null &&
                    effectivePortDraft in 1..65535
                OutlinedTextField(
                    value = hostDraft,
                    onValueChange = { hostDraft = it },
                    label = { Text(stringResource(R.string.host)) },
                    placeholder = { Text("https://192.168.1.50") },
                    singleLine = true,
                    isError = hostDraftInvalid,
                    supportingText = if (hostDraftInvalid) {
                        { Text(stringResource(R.string.settings_host_invalid)) }
                    } else {
                        null
                    },
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = portDraft,
                    onValueChange = { portDraft = it.filter(Char::isDigit).take(5) },
                    label = { Text(stringResource(R.string.port)) },
                    singleLine = true,
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = deviceDraft,
                    onValueChange = { deviceDraft = it },
                    label = { Text(stringResource(R.string.device_name)) },
                    placeholder = { Text("android") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(
                        stringResource(R.string.paired),
                        style = MaterialTheme.typography.bodySmall,
                    )
                    Spacer(Modifier.width(6.dp))
                    Text(
                        stringResource(if (isPaired) R.string.yes else R.string.no),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                    )
                    Spacer(Modifier.weight(1f))
                }
                if (isPaired) {
                    val roleText = when (pairRole) {
                        "owner" -> stringResource(R.string.ui_pair_role_owner)
                        "guest" -> stringResource(R.string.ui_pair_role_guest)
                        else -> pairRole
                    }
                    if (roleText.isNotBlank()) {
                        Text(
                            stringResource(R.string.settings_pair_role, roleText),
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                        )
                    }
                    if (pairScopes.isNotEmpty()) {
                        val scopeLabels = ArrayList<String>(pairScopes.size)
                        for (scope in pairScopes) {
                            scopeLabels.add(
                                when (scope) {
                                    "transcribe" -> stringResource(R.string.settings_scope_transcribe)
                                    "remote_output" -> stringResource(R.string.settings_scope_remote_output)
                                    else -> scope
                                }
                            )
                        }
                        Text(
                            stringResource(R.string.settings_pair_scopes, scopeLabels.joinToString(", ")),
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                        )
                    }
                }
                if (healthStatus is HealthMonitor.Status.IdentityProblem) {
                    Text(
                        stringResource(R.string.host_identity_changed),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                }
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Button(
                        onClick = {
                            val entry = hostEntryDraft ?: return@Button
                            val inlinePort = entry.port
                            val effectivePort = if (inlinePort != null &&
                                portDraft == port.toString()
                            ) {
                                inlinePort
                            } else {
                                portDraftInt ?: port
                            }
                            if (effectivePort !in 1..65535) return@Button
                            vm.setHostPortDevice(
                                h = entry.host,
                                p = effectivePort,
                                d = deviceDraft,
                            )
                            portDraft = effectivePort.toString()
                        },
                        enabled = connectionValid,
                    ) {
                        Text(stringResource(R.string.save_connection))
                    }
                    OutlinedButton(onClick = onUnpair, enabled = isPaired) {
                        Text(stringResource(R.string.disconnect))
                    }
                }
            }

            Section(stringResource(R.string.ui_section_language)) {
                OutlinedTextField(
                    value = languageDraft,
                    onValueChange = { languageDraft = it.take(8).lowercase() },
                    label = { Text(stringResource(R.string.ui_language_label_history_only)) },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Row {
                    Button(onClick = { vm.setLanguage(languageDraft) }) {
                        Text(stringResource(R.string.ui_save_language))
                    }
                }
            }

            Section(stringResource(R.string.ui_section_chunk_length)) {
                Text(
                    stringResource(R.string.ui_chunk_length_desc),
                    style = MaterialTheme.typography.bodySmall,
                )
                val chunk by vm.chunkMillis.collectAsState()
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    for (opt in listOf(2000, 4000, 8000)) {
                        val selected = chunk == opt
                        OutlinedButton(
                            onClick = { vm.setChunkMillis(opt) },
                            enabled = !selected,
                        ) {
                            Text("${opt / 1000}s")
                        }
                    }
                }
            }

            Section(stringResource(R.string.settings_call_mic)) {
                Text(
                    stringResource(R.string.settings_call_mic_desc),
                    style = MaterialTheme.typography.bodySmall,
                )
                Text(
                    stringResource(
                        if (callExemptionEnabled) R.string.settings_call_mic_enabled
                        else R.string.settings_call_mic_disabled
                    ),
                    style = MaterialTheme.typography.bodySmall,
                    color = if (callExemptionEnabled) MaterialTheme.colorScheme.primary
                            else MaterialTheme.colorScheme.error,
                )
                Button(
                    onClick = {
                        context.startActivity(
                            Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)
                                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        )
                    },
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(stringResource(R.string.settings_call_mic_open))
                }
                OutlinedButton(
                    onClick = {
                        context.startActivity(
                            Intent(
                                Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                                android.net.Uri.parse("package:${context.packageName}")
                            ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        )
                    },
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(stringResource(R.string.settings_call_mic_app_info))
                }
                if (!callExemptionEnabled) {
                    Text(
                        stringResource(R.string.settings_call_mic_restricted),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                }
            }

            Section(stringResource(R.string.ui_section_mic_test)) {
                Text(
                    stringResource(R.string.ui_mic_test_desc),
                    style = MaterialTheme.typography.bodySmall,
                )
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Button(
                        onClick = { vm.runMicTest() },
                        enabled = micTest !is SrsViewModel.MicTest.Running,
                    ) {
                        Text(
                            if (micTest is SrsViewModel.MicTest.Running) {
                                stringResource(R.string.ime_recording)
                            } else {
                                stringResource(R.string.ui_test_microphone_3s)
                            }
                        )
                    }
                    if (micTest is SrsViewModel.MicTest.Done || micTest is SrsViewModel.MicTest.Failed) {
                        OutlinedButton(onClick = { vm.clearMicTest() }) {
                            Text(stringResource(R.string.ui_clear))
                        }
                    }
                }
                when (val result = micTest) {
                    SrsViewModel.MicTest.Idle -> Unit
                    SrsViewModel.MicTest.Running -> Text(
                        stringResource(R.string.ui_listening_speak_normally),
                        style = MaterialTheme.typography.bodySmall,
                    )
                    is SrsViewModel.MicTest.Done -> Text(
                        if (result.peak > 0)
                            stringResource(
                                R.string.ui_mic_ok,
                                result.peak,
                                result.source,
                                if (result.inCall) stringResource(R.string.ui_mic_call_active) else "",
                                if (result.callExemptionEnabled) stringResource(R.string.ui_toggle_on)
                                else stringResource(R.string.ui_toggle_off),
                            )
                        else
                            stringResource(
                                R.string.ui_mic_no_signal,
                                result.source,
                                if (result.inCall) stringResource(R.string.ui_mic_call_active) else "",
                                if (result.callExemptionEnabled) stringResource(R.string.ui_toggle_on)
                                else stringResource(R.string.ui_toggle_off),
                            ),
                        style = MaterialTheme.typography.bodySmall,
                        color = if (result.peak > 0) MaterialTheme.colorScheme.primary
                                else MaterialTheme.colorScheme.error,
                    )
                    is SrsViewModel.MicTest.Failed -> Text(
                        stringResource(R.string.ui_mic_test_failed, result.message),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                }
            }

            Section(stringResource(R.string.settings_retention)) {
                Text(
                    stringResource(R.string.settings_retention_desc),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    for (days in listOf(30, 90, 180)) {
                        RetentionButton(days, metadataRetentionDays) { vm.setMetadataRetentionDays(it) }
                    }
                }
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    for (days in listOf(365, 0)) {
                        RetentionButton(days, metadataRetentionDays) { vm.setMetadataRetentionDays(it) }
                    }
                }
            }

            Section(stringResource(R.string.ui_section_diagnostic_sharing)) {
                ListItem(
                    headlineContent = { Text(stringResource(R.string.ui_send_debug_logs)) },
                    supportingContent = {
                        Text(stringResource(R.string.ui_send_debug_logs_desc))
                    },
                    trailingContent = {
                        Switch(checked = sendingLogs, onCheckedChange = { vm.setSendingLogs(it) })
                    },
                )
                ListItem(
                    headlineContent = { Text(stringResource(R.string.ui_send_quality_reports)) },
                    supportingContent = {
                        Text(stringResource(R.string.ui_send_quality_reports_desc))
                    },
                    trailingContent = {
                        Switch(checked = sendingQuality, onCheckedChange = { vm.setSendingQuality(it) })
                    },
                )
            }

            Section(stringResource(R.string.settings_updates_title)) {
                ListItem(
                    headlineContent = {
                        Text(stringResource(R.string.settings_updates_auto_title))
                    },
                    supportingContent = {
                        Text(stringResource(R.string.settings_updates_auto_desc))
                    },
                    trailingContent = {
                        Switch(
                            checked = updateAutoCheck,
                            onCheckedChange = { vm.setUpdateAutoCheck(it) },
                        )
                    },
                )
                ListItem(
                    headlineContent = {
                        Text(stringResource(R.string.settings_updates_auto_install_title))
                    },
                    supportingContent = {
                        Text(stringResource(R.string.settings_updates_auto_install_desc))
                    },
                    trailingContent = {
                        Switch(
                            checked = updateAutoInstall,
                            onCheckedChange = { vm.setUpdateAutoInstall(it) },
                        )
                    },
                )
                if (updateInfo.lastCheckedAtMs > 0L) {
                    Text(
                        stringResource(
                            R.string.settings_updates_last_checked,
                            formatUpdateDateTime(updateInfo.lastCheckedAtMs),
                        ),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                } else {
                    Text(
                        stringResource(R.string.settings_updates_never_checked),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                }
                when (updateInfo.lastOutcome) {
                    "uptodate" -> Text(
                        stringResource(
                            R.string.settings_updates_last_result_up_to_date,
                            updateInfo.lastTag.ifBlank { "1.0" },
                        ),
                        style = MaterialTheme.typography.bodySmall,
                    )
                    "available" -> Text(
                        stringResource(
                            R.string.settings_updates_last_result_available,
                            updateInfo.lastTag,
                        ),
                        style = MaterialTheme.typography.bodySmall,
                    )
                    "error" -> Text(
                        stringResource(
                            R.string.settings_updates_last_result_error,
                            updateInfo.lastMessage,
                        ),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                }
                when (val st = updateUiState) {
                    UpdateUiState.Idle -> Unit
                    UpdateUiState.Checking -> Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(18.dp),
                            strokeWidth = 2.dp,
                        )
                        Text(
                            stringResource(R.string.settings_updates_checking),
                            style = MaterialTheme.typography.bodySmall,
                        )
                    }
                    is UpdateUiState.UpToDate -> Column(
                        verticalArrangement = Arrangement.spacedBy(2.dp),
                    ) {
                        Text(stringResource(R.string.settings_updates_up_to_date))
                        if (st.tag.isNotBlank()) {
                            Text(
                                stringResource(
                                    R.string.settings_updates_up_to_date_detail,
                                    st.tag,
                                    UpdateStatePolicy.versionLabel(
                                        BuildConfig.VERSION_CODE.toLong()
                                    ),
                                ),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                            )
                        }
                        vm.latestReleaseUrl()?.let { url ->
                            TextButton(onClick = { openReleaseUrl(url) }) {
                                Text(stringResource(R.string.settings_updates_open_release))
                            }
                        }
                    }
                    is UpdateUiState.Available -> {
                        val versionCode = st.versionCode
                        Text(
                            if (versionCode != null) {
                                stringResource(
                                    R.string.settings_updates_available_build,
                                    versionCode,
                                    st.tag,
                                )
                            } else {
                                stringResource(R.string.settings_updates_available, st.tag)
                            }
                        )
                        Text(
                            stringResource(
                                R.string.settings_updates_size,
                                st.assetName,
                                formatCallAudioSize(st.sizeBytes),
                            ),
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                        )
                        if (installAllowed) {
                            Button(onClick = { vm.downloadAndInstallUpdate() }) {
                                Text(stringResource(R.string.settings_updates_download_install))
                            }
                        } else {
                            Text(
                                stringResource(R.string.settings_updates_need_permission),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.error,
                            )
                            OutlinedButton(onClick = openUpdateInstallSettings) {
                                Text(stringResource(R.string.settings_updates_allow_installs))
                            }
                        }
                        vm.latestReleaseUrl()?.let { url ->
                            TextButton(onClick = { openReleaseUrl(url) }) {
                                Text(stringResource(R.string.settings_updates_open_release))
                            }
                        }
                    }
                    is UpdateUiState.Downloading -> {
                        if (st.totalBytes > 0) {
                            val progress =
                                (st.doneBytes.toFloat() / st.totalBytes.toFloat())
                                    .coerceIn(0f, 1f)
                            LinearProgressIndicator(
                                progress = { progress },
                                modifier = Modifier.fillMaxWidth(),
                            )
                        } else {
                            LinearProgressIndicator(modifier = Modifier.fillMaxWidth())
                        }
                        val totalText =
                            if (st.totalBytes > 0) formatCallAudioSize(st.totalBytes) else "?"
                        Text(
                            stringResource(
                                R.string.settings_updates_downloading,
                                formatCallAudioSize(st.doneBytes),
                                totalText,
                            ),
                            style = MaterialTheme.typography.bodySmall,
                        )
                    }
                    is UpdateUiState.Ready -> Column(
                        verticalArrangement = Arrangement.spacedBy(4.dp),
                    ) {
                        Text(
                            stringResource(
                                R.string.settings_updates_ready_title,
                                st.targetName,
                            )
                        )
                        if (st.cancelled) {
                            Text(
                                stringResource(R.string.settings_updates_install_cancelled),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.error,
                            )
                        }
                        Text(
                            stringResource(
                                if (updateAutoInstall) {
                                    R.string.settings_updates_ready_auto_on
                                } else {
                                    R.string.settings_updates_ready_auto_off
                                }
                            ),
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                        )
                        Button(
                            onClick = { vm.installReadyUpdate() },
                            enabled = !st.blockedByRecording,
                        ) {
                            Text(stringResource(R.string.settings_updates_install_now))
                        }
                        if (st.blockedByRecording) {
                            Text(
                                stringResource(R.string.settings_updates_install_blocked_recording),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.error,
                            )
                        }
                    }
                    UpdateUiState.AwaitingUser -> Text(
                        stringResource(R.string.settings_updates_awaiting_user),
                        style = MaterialTheme.typography.bodySmall,
                    )
                    UpdateUiState.Installing -> Text(
                        stringResource(R.string.settings_updates_installing_short),
                        style = MaterialTheme.typography.bodySmall,
                    )
                    UpdateUiState.NeedPermission -> {
                        if (installAllowed) {
                            Button(onClick = { vm.downloadAndInstallUpdate() }) {
                                Text(stringResource(R.string.settings_updates_download_install))
                            }
                        } else {
                            Text(
                                stringResource(R.string.settings_updates_need_permission),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.error,
                            )
                            OutlinedButton(onClick = openUpdateInstallSettings) {
                                Text(stringResource(R.string.settings_updates_allow_installs))
                            }
                        }
                    }
                    is UpdateUiState.Installed -> Text(
                        stringResource(R.string.settings_updates_installed),
                        color = MaterialTheme.colorScheme.primary,
                    )
                    is UpdateUiState.Updated -> Column(
                        verticalArrangement = Arrangement.spacedBy(2.dp),
                    ) {
                        Text(
                            stringResource(R.string.settings_updates_updated_title, st.toName),
                            color = MaterialTheme.colorScheme.primary,
                        )
                        if (st.fromName != null) {
                            Text(
                                stringResource(
                                    R.string.settings_updates_updated_from,
                                    st.fromName,
                                ),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                            )
                        }
                    }
                    is UpdateUiState.Error -> Text(
                        stringResource(R.string.settings_updates_error, st.message),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                }
                Row {
                    TextButton(
                        onClick = { vm.checkForUpdates(manual = true) },
                        enabled = updateUiState !is UpdateUiState.Checking &&
                            updateUiState !is UpdateUiState.Downloading &&
                            updateUiState !is UpdateUiState.Installing,
                    ) {
                        Text(stringResource(R.string.settings_updates_check_now))
                    }
                }
                Text(
                    stringResource(R.string.settings_updates_source_title),
                    style = MaterialTheme.typography.titleSmall,
                )
                val repoLocalInvalid =
                    repoDraft.isNotBlank() && UpdatePolicy.normalizeRepo(repoDraft) == null
                val repoInvalid = repoLocalInvalid || saveResultError == SaveUpdateResult.INVALID_REPO
                val tokenInvalid = saveResultError == SaveUpdateResult.INVALID_TOKEN
                OutlinedTextField(
                    value = repoDraft,
                    onValueChange = {
                        repoDraft = it
                        repoEdited = true
                        saveResultError = null
                    },
                    label = { Text(stringResource(R.string.settings_updates_repo_label)) },
                    placeholder = { Text(UpdatePolicy.DEFAULT_REPO) },
                    supportingText = {
                        Text(
                            stringResource(
                                if (repoInvalid) {
                                    R.string.settings_updates_repo_invalid
                                } else {
                                    R.string.settings_updates_repo_hint
                                }
                            )
                        )
                    },
                    isError = repoInvalid,
                    singleLine = true,
                    modifier = Modifier
                        .fillMaxWidth()
                        .onFocusChanged { repoFocused = it.isFocused },
                )
                OutlinedTextField(
                    value = tokenDraft,
                    onValueChange = {
                        tokenDraft = it
                        tokenEdited = true
                        saveResultError = null
                    },
                    label = { Text(stringResource(R.string.settings_updates_token_label)) },
                    supportingText = {
                        Text(
                            stringResource(
                                if (tokenInvalid) {
                                    R.string.settings_updates_token_invalid
                                } else {
                                    R.string.settings_updates_token_hint
                                }
                            )
                        )
                    },
                    isError = tokenInvalid,
                    visualTransformation = PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                    singleLine = true,
                    modifier = Modifier
                        .fillMaxWidth()
                        .semantics { password() },
                )
                OutlinedButton(
                    onClick = {
                        uiScope.launch {
                            val result = vm.saveUpdateSource(repoDraft, tokenDraft, tokenEdited)
                            if (result == SaveUpdateResult.OK) {
                                saveResultError = null
                                repoEdited = false
                                val trimmed = repoDraft.trim()
                                repoDraft = if (trimmed.isEmpty()) {
                                    ""
                                } else {
                                    UpdatePolicy.normalizeRepo(trimmed) ?: ""
                                }
                                tokenEdited = false
                            } else {
                                saveResultError = result
                            }
                        }
                    },
                    enabled = !repoLocalInvalid,
                ) {
                    Text(stringResource(R.string.settings_updates_source_save))
                }
                if (saveResultError == SaveUpdateResult.SAVE_FAILED) {
                    Text(
                        stringResource(R.string.settings_updates_source_failed),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                }
            }

            // The build number, so a bug report says which APK is installed.
            ListItem(
                headlineContent = { Text(stringResource(R.string.settings_version)) },
                supportingContent = {
                    Column {
                        Text(versionText)
                        if (updatedText.isNotBlank()) {
                            Text(stringResource(R.string.settings_updated_on, updatedText))
                        }
                    }
                },
            )
        }
    }

    if (showAppPicker) {
        val query = appQuery.trim().lowercase()
        val filteredApps = if (query.isEmpty()) appList else appList.filter {
            it.label.lowercase().contains(query) || it.packageName.lowercase().contains(query)
        }
        AlertDialog(
            onDismissRequest = { showAppPicker = false },
            title = { Text(stringResource(R.string.settings_call_apps_title)) },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedTextField(
                        value = appQuery,
                        onValueChange = { appQuery = it },
                        label = { Text(stringResource(R.string.settings_call_apps_search)) },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                    if (appList.isEmpty()) {
                        Text(
                            stringResource(R.string.settings_call_apps_none),
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                        )
                    } else if (filteredApps.isEmpty()) {
                        Text(
                            stringResource(R.string.settings_call_apps_none),
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                        )
                    } else {
                        LazyColumn(
                            modifier = Modifier.heightIn(max = 380.dp),
                            verticalArrangement = Arrangement.spacedBy(2.dp),
                        ) {
                            items(filteredApps, key = { it.packageName }) { choice ->
                                Row(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .padding(vertical = 2.dp),
                                    verticalAlignment = Alignment.CenterVertically,
                                ) {
                                    Column(Modifier.weight(1f)) {
                                        Text(
                                            choice.label,
                                            style = MaterialTheme.typography.bodyMedium,
                                            maxLines = 1,
                                            overflow = TextOverflow.Ellipsis,
                                        )
                                        Text(
                                            choice.packageName,
                                            style = MaterialTheme.typography.labelSmall,
                                            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                                            maxLines = 1,
                                            overflow = TextOverflow.Ellipsis,
                                        )
                                    }
                                    Switch(
                                        checked = choice.packageName !in ignoredCallApps,
                                        onCheckedChange = { record ->
                                            if (record) vm.unignoreCallApp(choice.packageName)
                                            else vm.ignoreCallApp(choice.packageName)
                                        },
                                    )
                                }
                            }
                        }
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { showAppPicker = false }) {
                    Text(stringResource(R.string.settings_close))
                }
            },
        )
    }

    if (showExcludedClearConfirm) {
        AlertDialog(
            onDismissRequest = { showExcludedClearConfirm = false },
            title = { Text(stringResource(R.string.settings_call_excluded_clear_title)) },
            text = { Text(stringResource(R.string.settings_call_excluded_clear_confirm)) },
            confirmButton = {
                TextButton(onClick = {
                    showExcludedClearConfirm = false
                    vm.clearExcludedCallers()
                }) {
                    Text(stringResource(R.string.settings_call_excluded_clear))
                }
            },
            dismissButton = {
                TextButton(onClick = { showExcludedClearConfirm = false }) {
                    Text(stringResource(R.string.notes_cancel))
                }
            },
        )
    }

    if (showExcludedAdd) {
        AlertDialog(
            onDismissRequest = { showExcludedAdd = false },
            title = { Text(stringResource(R.string.settings_call_excluded_add)) },
            text = {
                OutlinedTextField(
                    value = excludedNumberDraft,
                    onValueChange = {
                        excludedNumberDraft = it
                        if (excludedNumberError) excludedNumberError = false
                    },
                    label = { Text(stringResource(R.string.settings_call_excluded_number_hint)) },
                    singleLine = true,
                    isError = excludedNumberError,
                    supportingText = if (excludedNumberError) {
                        { Text(stringResource(R.string.settings_call_excluded_invalid)) }
                    } else {
                        null
                    },
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Phone),
                    modifier = Modifier.fillMaxWidth(),
                )
            },
            confirmButton = {
                TextButton(onClick = {
                    val entry = CallerExclusions.entryForNumberInput(excludedNumberDraft)
                    if (entry == null) {
                        excludedNumberError = true
                    } else {
                        vm.excludeCaller(entry)
                        showExcludedAdd = false
                        excludedNumberDraft = ""
                        excludedNumberError = false
                    }
                }) {
                    Text(stringResource(R.string.settings_call_excluded_add))
                }
            },
            dismissButton = {
                TextButton(onClick = {
                    showExcludedAdd = false
                    excludedNumberError = false
                }) {
                    Text(stringResource(R.string.notes_cancel))
                }
            },
        )
    }
}

private fun formatUpdateDateTime(ms: Long): String = runCatching {
    DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm", Locale.getDefault())
        .format(Instant.ofEpochMilli(ms).atZone(ZoneId.systemDefault()))
}.getOrDefault("")

private fun formatCallAudioSize(bytes: Long): String = when {
    bytes >= 1024L * 1024L * 1024L ->
        String.format(Locale.US, "%.2f GB", bytes / (1024.0 * 1024.0 * 1024.0))
    bytes >= 1024L * 1024L ->
        String.format(Locale.US, "%.1f MB", bytes / (1024.0 * 1024.0))
    bytes >= 1024L -> "${(bytes / 1024L).coerceAtLeast(1L)} KB"
    else -> "$bytes B"
}

private fun callAudioLimitLabel(mb: Int): String =
    if (mb >= 1024 && mb % 1024 == 0) "${mb / 1024} GB" else "$mb MB"

/** Local "yyyy-MM-dd HH:mm" of when the installed APK was last updated. */
private fun appUpdatedText(context: Context): String = try {
    val info = context.packageManager.getPackageInfo(context.packageName, 0)
    formatUpdateDateTime(info.lastUpdateTime)
} catch (_: Exception) {
    ""
}

/** "1.1 (2)" - the version name and the version code. */
private fun appVersionText(context: Context): String = try {
    val info = context.packageManager.getPackageInfo(context.packageName, 0)
    val name = info.versionName ?: "?"
    val code = if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.P) {
        info.longVersionCode.toString()
    } else {
        @Suppress("DEPRECATION") info.versionCode.toString()
    }
    "$name ($code)"
} catch (_: Exception) {
    "?"
}

@Composable
private fun Section(title: String, content: @Composable ColumnScope.() -> Unit) {
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text(title, style = MaterialTheme.typography.titleSmall)
        content()
    }
}

/** Maps a language tag to the string that shows that language's own name. */
private fun languageLabelFor(tag: String): Int = when (tag) {
    "de" -> R.string.settings_ui_language_de
    "ru" -> R.string.settings_ui_language_ru
    "uk" -> R.string.settings_ui_language_uk
    else -> R.string.settings_ui_language_en
}

/**
 * One app-language option. The selected one is disabled so the row shows
 * where the app currently is without an extra "selected" indicator.
 */
@Composable
private fun LanguageButton(label: String, selected: Boolean, onSelect: () -> Unit) {
    OutlinedButton(onClick = onSelect, enabled = !selected) {
        Text(label)
    }
}

@Composable
private fun RetentionButton(days: Int, selected: Int, onSelect: (Int) -> Unit) {
    OutlinedButton(onClick = { onSelect(days) }, enabled = days != selected) {
        Text(
            if (days == 0) stringResource(R.string.settings_retention_never)
            else stringResource(R.string.settings_retention_days, days)
        )
    }
}

@Composable
private fun RadioButtonRow(
    selected: Boolean,
    title: String,
    subtitle: String,
    onSelect: () -> Unit,
    enabled: Boolean = true,
) {
    Row(
        Modifier
            .fillMaxWidth()
            .selectable(
                selected = selected,
                enabled = enabled,
                onClick = onSelect,
            )
            .padding(vertical = 6.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        RadioButton(selected = selected, onClick = onSelect, enabled = enabled)
        Spacer(Modifier.width(8.dp))
        Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Text(
                title,
                style = MaterialTheme.typography.bodyLarge,
                color = if (enabled) MaterialTheme.colorScheme.onSurface
                else MaterialTheme.colorScheme.onSurface.copy(alpha = 0.38f),
            )
            Text(
                subtitle,
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurface.copy(alpha = if (enabled) 0.7f else 0.38f),
            )
        }
    }
}
