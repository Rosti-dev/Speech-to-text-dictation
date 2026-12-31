package com.srs.android

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.viewmodel.compose.viewModel
import com.srs.android.data.LocaleHelper
import com.srs.android.overlay.FloatingBubbleService
import kotlinx.coroutines.launch
import com.srs.android.ui.*
import com.srs.android.ui.theme.SrsTheme

/**
 * The single Activity that hosts Pairing / Main / History / Settings screens
 * routed by local UI state, backed by one ViewModel.
 *
 * Launch mode is singleTask so re-launching the app from the launcher while
 * it's already running surfaces the existing instance (which matches the
 * "starts with the same settings" requirement - the ViewModel survives).
 */
class MainActivity : ComponentActivity() {

    companion object {
        /** Intent extra used by the IME's history button to deep-link a screen. */
        const val EXTRA_OPEN_SCREEN = "open_screen"
        const val SCREEN_HISTORY = "history"
        /** Intent extra set by the update-ready notification to start installing. */
        const val EXTRA_INSTALL_UPDATE = "install_update"
    }

    /**
     * Screen requested by an incoming intent (e.g., the IME history button).
     * Consumed by the composition once, so it never fights user navigation.
     */
    private val requestedScreen = mutableStateOf<String?>(null)

    /**
     * Update install requested by the update-ready notification (content tap
     * or Install action). Consumed once like [requestedScreen].
     */
    private val requestedInstallUpdate = mutableStateOf(false)

    /**
     * Apply the user's app language. On Android 13+ the platform recreates the
     * UI by itself; on older releases we wrap the base context and recreate
     * the Activity by hand after a change.
     */
    override fun attachBaseContext(newBase: Context) {
        super.attachBaseContext(LocaleHelper.wrap(newBase))
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        requestedScreen.value = intent?.getStringExtra(EXTRA_OPEN_SCREEN)
        requestedInstallUpdate.value =
            intent?.getBooleanExtra(EXTRA_INSTALL_UPDATE, false) == true

        // --- Runtime permissions ---------------------------------------
        val required = mutableListOf(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            required.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        val permsLauncher = registerForActivityResult(
            ActivityResultContracts.RequestMultiplePermissions()
        ) { /* The user will see the request at runtime; status is checked
               at the point of use by Compose. */ }
        val missing = required.filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (missing.isNotEmpty()) {
            permsLauncher.launch(missing.toTypedArray())
        }

        setContent {
            SrsTheme {
                Surface(
                    modifier = Modifier.fillMaxSize(),
                    color = MaterialTheme.colorScheme.background,
                ) {
                    val app = application as SrsApplication
                    var crash by remember { mutableStateOf(app.lastCrashText) }
                    val crashText = crash
                    if (crashText != null) {
                        // The report is composed BEFORE the ViewModel and the
                        // normal screens: if the first screen is what crashes,
                        // the stack trace is still the first thing shown.
                        CrashReportScreen(
                            text = crashText,
                            onCopy = { text ->
                                // A huge clip can exceed the system clipboard's
                                // transaction limit; never crash on copy.
                                runCatching {
                                    val cm = getSystemService(Context.CLIPBOARD_SERVICE)
                                        as android.content.ClipboardManager
                                    cm.setPrimaryClip(
                                        android.content.ClipData.newPlainText("crash", text)
                                    )
                                }
                            },
                            onDismiss = {
                                app.clearLastCrash()
                                crash = null
                            },
                        )
                    } else {
                        VoxNoteContent(
                            app = app,
                            requestedScreen = requestedScreen,
                            requestedInstallUpdate = requestedInstallUpdate,
                            // Drop the deep-link extra once consumed so a
                            // rotation / re-create cannot re-trigger the install.
                            consumeInstallExtra = { intent?.removeExtra(EXTRA_INSTALL_UPDATE) },
                            copyToClipboard = { label, text ->
                                // A huge clip can exceed the system clipboard's
                                // transaction limit; never crash on copy.
                                runCatching {
                                    val cm = getSystemService(Context.CLIPBOARD_SERVICE)
                                        as android.content.ClipboardManager
                                    cm.setPrimaryClip(
                                        android.content.ClipData.newPlainText(label, text)
                                    )
                                }
                            },
                        )
                    }
                }
            }
        }
    }

    override fun onResume() {
        super.onResume()
        // Restore the opt-in floating mic after an app update, process restart
        // or return from granting overlay permission. Starting it here (while
        // an Activity is visible) is what allows the microphone FGS to run.
        val app = application as SrsApplication
        lifecycleScope.launch {
            // Read the stored preference from disk; the StateFlow placeholder
            // is false until DataStore's first emission and would race this.
            val enabled = runCatching { app.settings.loadFloatingBubble() }.getOrDefault(false)
            when {
                enabled && lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED) -> {
                    if (FloatingBubbleService.canRun(this@MainActivity)) {
                        FloatingBubbleService.start(this@MainActivity)
                    } else {
                        FloatingBubbleService.stop(this@MainActivity)
                    }
                }
                !enabled -> FloatingBubbleService.stop(this@MainActivity)
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        requestedScreen.value = intent.getStringExtra(EXTRA_OPEN_SCREEN)
        requestedInstallUpdate.value =
            intent.getBooleanExtra(EXTRA_INSTALL_UPDATE, false)
    }
}

private sealed interface Screen {
    val key: String

    data object Main : Screen {
        override val key = "main"
    }

    data object Pairing : Screen {
        override val key = "pairing"
    }

    data object History : Screen {
        override val key = "history"
    }

    data object Notes : Screen {
        override val key = "notes"
    }

    data object Settings : Screen {
        override val key = "settings"
    }

    companion object {
        fun fromKey(key: String?): Screen = when (key) {
            Pairing.key -> Pairing
            History.key -> History
            Notes.key -> Notes
            Settings.key -> Settings
            else -> Main
        }
    }
}

/** The normal app UI: Pairing / Main / History / Settings. */
@Composable
private fun VoxNoteContent(
    app: SrsApplication,
    requestedScreen: MutableState<String?>,
    requestedInstallUpdate: MutableState<Boolean>,
    consumeInstallExtra: () -> Unit,
    copyToClipboard: (String, String) -> Unit,
) {
    val vm: SrsViewModel = viewModel(
        factory = SrsViewModelFactory(app)
    )

    // Stop health polling and pending-queue retries while the
    // activity is in the background; resume them on return.
    val lifecycleOwner = LocalLifecycleOwner.current
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_START -> vm.onUiVisible()
                Lifecycle.Event.ON_STOP -> vm.onUiHidden()
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    val isPaired by vm.isPaired.collectAsState()
    // rememberSaveable: rotation / process recreation keeps the
    // screen. Reported: Settings "auto-closed" after leaving to
    // the system keyboard settings and coming back, because the
    // state was a plain remember {}.
    var screenKey by rememberSaveable { mutableStateOf(Screen.Main.key) }
    val screen = Screen.fromKey(screenKey)

    // Deep link from the IME history button (singleTask →
    // onNewIntent). Route once, then consume.
    val requested by requestedScreen
    LaunchedEffect(requested) {
        when (requested) {
            MainActivity.SCREEN_HISTORY -> screenKey = Screen.History.key
        }
        if (requested != null) requestedScreen.value = null
    }

    // Tap on the update-ready notification (content or Install action):
    // open Settings, start the verified install flow, then consume.
    val installRequested by requestedInstallUpdate
    LaunchedEffect(installRequested) {
        if (installRequested) {
            screenKey = Screen.Settings.key
            vm.installReadyFromNotification()
            requestedInstallUpdate.value = false
            consumeInstallExtra()
        }
    }

    // System back: from Settings/History return to Main instead
    // of finishing the whole app (reported: back closed the app).
    BackHandler(
        enabled = screen == Screen.Settings ||
            screen == Screen.History ||
            screen == Screen.Notes
    ) { screenKey = Screen.Main.key }

    // Has the user paired AT LEAST ONCE?
    // If not, we always force the pairing screen first.
    LaunchedEffect(isPaired) {
        if (!isPaired) screenKey = Screen.Pairing.key
        else if (screen == Screen.Pairing) {
            screenKey = Screen.Main.key
        }
    }

    when (screen) {
        Screen.Main -> MainScreen(
            vm = vm,
            onOpenNotes = { screenKey = Screen.Notes.key },
            onOpenHistory = { screenKey = Screen.History.key },
            onOpenSettings = { screenKey = Screen.Settings.key },
        )
        Screen.Pairing -> PairingScreen(
            vm = vm,
            defaultHost = vm.host.value,
            defaultPort = vm.port.value,
            defaultDevice = vm.deviceName.value,
            modifier = Modifier.fillMaxSize(),
        )
        Screen.History -> HistoryScreen(
            vm = vm,
            onBack = { screenKey = Screen.Main.key },
            onCopy = { txt -> copyToClipboard("transcription", txt) },
            modifier = Modifier.fillMaxSize(),
        )
        Screen.Settings -> SettingsScreen(
            vm = vm,
            onBack = { screenKey = Screen.Main.key },
            onUnpair = { vm.unpair() },
            modifier = Modifier.fillMaxSize(),
        )
        Screen.Notes -> NotesScreen(
            vm = vm,
            onBack = { screenKey = Screen.Main.key },
            onCopy = { txt -> copyToClipboard("transcription", txt) },
            modifier = Modifier.fillMaxSize(),
        )
    }
}

/**
 * Full-screen crash report shown before anything else on the launch after a
 * crash. No ViewModel, no screens, no settings: only text and two buttons, so
 * a crash in the normal UI cannot hide the stack trace.
 */
@Composable
private fun CrashReportScreen(
    text: String,
    onCopy: (String) -> Unit,
    onDismiss: () -> Unit,
) {
    Column(
        Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(20.dp),
    ) {
        Text(
            stringResource(R.string.ui_crash_title),
            style = MaterialTheme.typography.titleLarge,
        )
        Spacer(Modifier.height(8.dp))
        Text(
            stringResource(R.string.ui_crash_body),
            style = MaterialTheme.typography.bodyMedium,
        )
        Spacer(Modifier.height(12.dp))
        Surface(
            color = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.5f),
            shape = RoundedCornerShape(8.dp),
            modifier = Modifier.fillMaxWidth(),
        ) {
            SelectionContainer {
                Text(
                    text.take(12000),
                    fontFamily = FontFamily.Monospace,
                    style = MaterialTheme.typography.labelSmall,
                    modifier = Modifier.padding(10.dp),
                )
            }
        }
        Spacer(Modifier.height(16.dp))
        Row(
            Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Button(
                onClick = { onCopy(text) },
                modifier = Modifier.weight(1f),
            ) {
                Text(stringResource(R.string.ui_crash_copy))
            }
            OutlinedButton(
                onClick = onDismiss,
                modifier = Modifier.weight(1f),
            ) {
                Text(stringResource(R.string.ui_crash_close))
            }
        }
        Spacer(Modifier.height(10.dp))
        Text(
            stringResource(R.string.ui_crash_saved_hint),
            style = MaterialTheme.typography.labelSmall,
            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
        )
    }
}
