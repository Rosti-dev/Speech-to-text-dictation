package com.srs.android.ui

import android.Manifest
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.provider.Settings
import android.widget.Toast
import androidx.activity.compose.ManagedActivityResultLauncher
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.MutableState
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.Stable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.LifecycleOwner
import com.srs.android.R
import com.srs.android.audio.CallMicAccess
import com.srs.android.overlay.FloatingBubbleService
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.withContext

/**
 * Shared floating-mic toggle state and enable flow, used by both the main
 * screen and Settings. Owns permission checks, the enable walk-through
 * (microphone then "display over other apps"), and the persist-then-start
 * effect with rollback. The UI only reads the state flags and calls
 * [enable]/[disable]/[cancelPendingEnable]/[openOverlaySettings].
 */
@Stable
class FloatingBubbleController internal constructor(
    private val vm: SrsViewModel,
    private val context: Context,
    initialResumed: Boolean,
    private val wantedState: MutableState<Boolean>,
    private val awaitingOverlayState: MutableState<Boolean>,
) {
    var micAllowed: Boolean by mutableStateOf(FloatingBubbleService.hasMicPermission(context))
        private set
    var overlayAllowed: Boolean by mutableStateOf(FloatingBubbleService.hasOverlayPermission(context))
        private set
    var accessibilityEnabled: Boolean by mutableStateOf(CallMicAccess.isEnabled(context))
        private set
    var resumed: Boolean by mutableStateOf(initialResumed)
        private set

    /** True while the user asked for the bubble and the permission walk is underway. */
    var wanted: Boolean
        get() = wantedState.value
        set(value) { wantedState.value = value }

    /**
     * True while the system "display over other apps" screen was opened for the
     * enable flow. On return, a still-missing permission cancels the abandoned
     * request instead of auto-enabling on a later unrelated grant.
     */
    var awaitingOverlay: Boolean
        get() = awaitingOverlayState.value
        set(value) { awaitingOverlayState.value = value }

    internal var micLauncher: ManagedActivityResultLauncher<String, Boolean>? = null

    /** Re-read the microphone, overlay and accessibility states. */
    fun refresh() {
        micAllowed = FloatingBubbleService.hasMicPermission(context)
        overlayAllowed = FloatingBubbleService.hasOverlayPermission(context)
        accessibilityEnabled = CallMicAccess.isEnabled(context)
    }

    fun onResume() {
        resumed = true
        if (awaitingOverlay) {
            awaitingOverlay = false
            if (!FloatingBubbleService.hasOverlayPermission(context)) {
                wanted = false
            }
        }
        refresh()
    }

    fun onPause() {
        resumed = false
    }

    fun onMicPermissionResult(granted: Boolean) {
        refresh()
        if (!granted) {
            wanted = false
        } else if (wanted && !overlayAllowed) {
            // Continue straight to "display over other apps" after the mic grant.
            awaitingOverlay = true
            openOverlaySettings()
        }
    }

    fun enable() {
        wanted = true
        if (!micAllowed) {
            micLauncher?.launch(Manifest.permission.RECORD_AUDIO)
        } else if (!overlayAllowed) {
            awaitingOverlay = true
            openOverlaySettings()
        }
        // All permissions present: the resumed effect persists and starts.
    }

    fun disable() {
        wanted = false
        vm.setFloatingBubble(false)
        FloatingBubbleService.stop(context)
    }

    fun openOverlaySettings() {
        runCatching {
            context.startActivity(
                Intent(
                    Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:${context.packageName}"),
                ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            )
        }.onFailure {
            runCatching {
                context.startActivity(
                    Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION)
                        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                )
            }
        }
    }

    /** The standalone overlay-permission button must not re-enable an abandoned request. */
    fun cancelPendingEnable() {
        wanted = false
        awaitingOverlay = false
    }

    /**
     * Persist first, then start, so a quick off-toggle can never race an old
     * pending "on" preference into an unintended restart. Runs in a
     * non-cancellable block because a key change (including the state change
     * at the end) cancels the LaunchedEffect; cancelling mid-write could leave
     * the preference behind the started service. If the service cannot be
     * started, roll the preference back.
     */
    suspend fun persistAndStartIfReady() = withContext(NonCancellable) {
        if (!resumed || !wanted || !micAllowed || !overlayAllowed) return@withContext
        try {
            vm.settings.setFloatingBubble(true)
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            // Best effort; the service start below validates the runnable state.
        }
        // The user toggled off while the write was in flight: our "true" may
        // have landed after their "false", so restore the off preference and
        // never start the service.
        if (!wanted) {
            runCatching { vm.settings.setFloatingBubble(false) }
            return@withContext
        }
        if (!FloatingBubbleService.start(context)) {
            try {
                vm.settings.setFloatingBubble(false)
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                // Rollback is best effort; the start already failed.
            }
            Toast.makeText(context, R.string.bubble_start_failed, Toast.LENGTH_LONG).show()
        }
        wanted = false
    }
}

@Composable
fun rememberFloatingBubbleController(
    vm: SrsViewModel,
    lifecycleOwner: LifecycleOwner,
): FloatingBubbleController {
    val context = LocalContext.current
    val wantedState = rememberSaveable { mutableStateOf(false) }
    val awaitingOverlayState = rememberSaveable { mutableStateOf(false) }
    val controller = remember(vm, lifecycleOwner, context) {
        FloatingBubbleController(
            vm = vm,
            context = context,
            initialResumed = lifecycleOwner.lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED),
            wantedState = wantedState,
            awaitingOverlayState = awaitingOverlayState,
        )
    }
    val micLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted -> controller.onMicPermissionResult(granted) }
    SideEffect { controller.micLauncher = micLauncher }

    DisposableEffect(lifecycleOwner, controller) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_RESUME -> controller.onResume()
                Lifecycle.Event.ON_PAUSE -> controller.onPause()
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    LaunchedEffect(
        controller.resumed,
        controller.wanted,
        controller.micAllowed,
        controller.overlayAllowed,
    ) {
        controller.persistAndStartIfReady()
    }
    return controller
}
