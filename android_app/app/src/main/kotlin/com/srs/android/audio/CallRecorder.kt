package com.srs.android.audio

import android.content.Context
import android.media.AudioManager
import android.os.Handler
import android.os.Looper
import android.widget.Toast
import com.srs.android.R
import com.srs.android.data.DebugLog
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.util.UUID

/**
 * Starts and stops the meeting recorder around phone and VoIP calls.
 *
 * How a call is detected: Android puts the device into
 * [AudioManager.MODE_IN_CALL] for a cellular call and
 * [AudioManager.MODE_IN_COMMUNICATION] for a VoIP call. That mode is the one
 * signal that works for both kinds of call without asking for the phone
 * permission and without a privileged role.
 *
 * Per-app policy: a call from an app in [ignoredApps] is never recorded. App
 * attribution is best-effort (foreground package, noise-filtered, refined
 * while the call is active when a likely call app becomes foreground, e.g.
 * WhatsApp after answering from the lock screen). If refinement reveals an
 * ignored app mid-call, the recording is aborted.
 *
 * Ownership: the monitor only stops a recording it started (matching callId).
 * A user meeting that was already running is never hijacked or stopped.
 *
 * Mute guard: while a call recording runs, if any active recording client is
 * reported silenced (a conflicting app, here the call app, lost its
 * microphone), the recording is aborted and discarded after two consecutive
 * polls so the call is never muted.
 */
class CallRecorder(
    private val context: Context,
    private val meeting: MeetingRecorder,
    private val debugLog: DebugLog? = null,
    /** Packages whose calls are never recorded (per-app Settings). */
    private val ignoredApps: () -> Set<String> = { emptySet() },
    private val session: CallSessionManager? = null,
    /** Called when notification actions need rebuilding (Ignore this app appears). */
    private val onActiveCallPackageChanged: () -> Unit = {},
) {
    companion object {
        /** Poll interval while armed. 1.5 s is fast enough to catch a call. */
        const val POLL_MILLIS = 1_500L
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val mainHandler = Handler(Looper.getMainLooper())
    private var poller: Job? = null
    @Volatile private var noExemptionWarned = false

    /** True while the device is in a call mode. */
    @Volatile private var callActive = false
    /** Call id whose recording this monitor actually started, if any. */
    @Volatile private var recordingCallId: String? = null
    /** True when the active call belongs to an ignored/busy/aborted call. */
    @Volatile private var suppressed = false
    /** Attributed call app package for the active call. */
    @Volatile private var attributedPackage: String? = null
    /** Consecutive polls where an active recording client was silenced. */
    private var mutedStrikes = 0

    /** True while the monitor is watching for calls. */
    @Volatile var armed: Boolean = false
        private set

    /**
     * Turn the monitor on or off. Starting it while a call is already running
     * picks the call up immediately. Disabling only stops a call recording the
     * monitor owns; a user-started meeting is left alone.
     */
    fun arm(enabled: Boolean) {
        if (armed == enabled) return
        armed = enabled
        if (enabled) {
            startPoller()
        } else {
            val old = poller
            poller = null
            scope.launch {
                runCatching { old?.cancelAndJoin() }
                if (!armed) cleanupOnDisarm()
            }
        }
    }

    private fun startPoller() {
        poller?.cancel()
        poller = scope.launch {
            while (armed) {
                try {
                    val mode = currentMode()
                    val inCall = AudioSourceSelector.isCallMode(mode)
                    if (inCall != callActive) {
                        if (inCall) handleCallStart(mode) else handleCallEnd(mode)
                    } else if (callActive) {
                        handlePulse(mode)
                    }
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    debugLog?.logError("call monitor error", e)
                }
                delay(POLL_MILLIS)
            }
        }
    }

    private suspend fun handleCallStart(mode: Int) = withContext(NonCancellable) {
        callActive = true
        suppressed = false
        recordingCallId = null
        attributedPackage = null
        mutedStrikes = 0
        val rawForeground = CallAppTracker.foregroundPackage
        val foreground = CallAppCatalog.cleanForeground(context, rawForeground)
        val ignored = ignoredApps()
        // Attributed only when the package is a recognized call app or is on
        // the ignore list. Unknown apps still record, with unknown attribution,
        // until a likely call app becomes foreground during the call.
        val candidate = foreground?.takeIf {
            it in ignored || CallAppCatalog.isLikelyCallApp(context, it, ignored)
        }
        val fgAgeMs = CallAppTracker.foregroundPackageAtMs
            .takeIf { it > 0L }
            ?.let { (System.currentTimeMillis() - it).coerceAtLeast(0L) }

        if (meeting.isActive) {
            suppressed = true
            CallAppTracker.activeCallPackage = null
            onActiveCallPackageChanged()
            debugLog?.log(
                DebugLog.Tag.RECORDER,
                "call detected during active recording",
                "app=${candidate ?: "?"} fg=${foreground ?: "?"} mode=$mode",
            )
            session?.noteCallBusy(candidate, foreground, mode)
            return@withContext
        }
        if (!CallMicAccess.isEnabled(context)) {
            // Without the accessibility-service exemption Android silences the
            // microphone in call mode; do not save a silent recording/note.
            suppressed = true
            CallAppTracker.activeCallPackage = null
            onActiveCallPackageChanged()
            debugLog?.log(
                DebugLog.Tag.RECORDER,
                "call skipped (accessibility off)",
                "fg=${foreground ?: "?"} mode=$mode",
            )
            session?.noteCallSkippedNoAccessibility(foreground, mode)
            if (!noExemptionWarned) {
                noExemptionWarned = true
                mainHandler.post {
                    Toast.makeText(
                        context.applicationContext,
                        R.string.call_needs_accessibility,
                        Toast.LENGTH_LONG,
                    ).show()
                }
            }
            return@withContext
        }
        noExemptionWarned = false
        if (candidate != null && candidate in ignored) {
            suppressed = true
            CallAppTracker.activeCallPackage = null
            onActiveCallPackageChanged()
            debugLog?.log(
                DebugLog.Tag.RECORDER,
                "call ignored",
                "app=$candidate fg=${foreground ?: "?"} mode=$mode",
            )
            session?.noteIgnoredCall(candidate, foreground, mode)
            return@withContext
        }

        val begin = try {
            session?.beginCall(candidate, foreground, mode)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            debugLog?.logError("call session begin failed", e)
            null
        }
        if (begin?.excludedCaller == true) {
            suppressed = true
            recordingCallId = null
            attributedPackage = null
            CallAppTracker.activeCallPackage = null
            onActiveCallPackageChanged()
            debugLog?.log(
                DebugLog.Tag.RECORDER,
                "call excluded by caller setting",
                "call=${begin.meta.callId.take(8)} app=${candidate ?: "?"} fg=${foreground ?: "?"} mode=$mode",
            )
            return@withContext
        }
        val callId = begin?.meta?.callId ?: UUID.randomUUID().toString()
        if (!meeting.start(asCall = true, callId = callId)) {
            debugLog?.log(
                DebugLog.Tag.RECORDER,
                "call recording start failed",
                "call=${callId.take(8)} adopted=${begin?.adopted == true} app=${candidate ?: "?"} fg=${foreground ?: "?"} mode=$mode",
            )
            try {
                if (begin?.adopted == true) {
                    // Never delete an adopted prior call just because this
                    // process could not continue recording it; finalize it.
                    session?.onCallEnded(callId, foreground, mode)
                } else {
                    session?.abortCall(callId, reason = "start_failed")
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                debugLog?.logError("call session cleanup failed", e)
            }
            return@withContext
        }
        recordingCallId = callId
        attributedPackage = candidate
        CallAppTracker.activeCallPackage = candidate
        onActiveCallPackageChanged()
        debugLog?.log(
            DebugLog.Tag.RECORDER,
            "call detected",
            "call=${callId.take(8)} app=${candidate ?: "?"} fg=${foreground ?: "?"} mode=$mode fgAgeMs=${fgAgeMs ?: -1}",
        )
    }

    private suspend fun handlePulse(mode: Int) {
        val callId = recordingCallId ?: return
        if (suppressed) return
        session?.heartbeat(callId)
        val silenced = anyRecordingClientSilenced()
        if (silenced == true) {
            mutedStrikes++
            if (mutedStrikes >= 2) {
                val app = attributedPackage
                suppressed = true
                recordingCallId = null
                attributedPackage = null
                mutedStrikes = 0
                CallAppTracker.activeCallPackage = null
                onActiveCallPackageChanged()
                withContext(NonCancellable) {
                    if (meeting.meetingId == callId) runCatching { meeting.abort() }
                    try {
                        session?.abortCall(callId, reason = "call_muted")
                    } catch (e: CancellationException) {
                        throw e
                    } catch (e: Exception) {
                        debugLog?.logError("call abort after mute guard failed", e)
                    }
                }
                debugLog?.log(
                    DebugLog.Tag.RECORDER,
                    "call recording stopped (mute guard)",
                    "call=${callId.take(8)} app=${app ?: "?"} mode=$mode strikes=2",
                )
                mainHandler.post {
                    Toast.makeText(
                        context.applicationContext,
                        R.string.call_recording_stopped_muted,
                        Toast.LENGTH_LONG,
                    ).show()
                }
                return
            }
        } else {
            mutedStrikes = 0
        }
        val foreground = CallAppCatalog.cleanForeground(context, CallAppTracker.foregroundPackage)
        val ignored = ignoredApps()
        var attributed = attributedPackage
        // Refine attribution whenever a different likely call app becomes
        // foreground; a wrong initial package (or a lock-screen start) must
        // not permanently hide the real calling app.
        if (foreground != null && foreground != attributed &&
            CallAppCatalog.isLikelyCallApp(context, foreground, ignored)
        ) {
            attributed = foreground
            attributedPackage = foreground
            if (foreground in ignored) {
                suppressed = true
                mutedStrikes = 0
                recordingCallId = null
                CallAppTracker.activeCallPackage = null
                onActiveCallPackageChanged()
                if (meeting.meetingId == callId) {
                    runCatching { meeting.abort() }
                }
                // Always tombstone/cleanup, even if meeting.abort() was a no-op
                // (for example the recording already finished or failed).
                try {
                    session?.abortCall(callId, reason = "ignored_app")
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    debugLog?.logError("call abort after ignored attribution failed", e)
                }
                session?.noteIgnoredCall(foreground, foreground, mode)
                debugLog?.log(
                    DebugLog.Tag.RECORDER,
                    "call ignored after app attribution",
                    "call=${callId.take(8)} app=$foreground mode=$mode",
                )
                return
            }
            CallAppTracker.activeCallPackage = foreground
            onActiveCallPackageChanged()
            debugLog?.log(
                DebugLog.Tag.RECORDER,
                "call app attributed",
                "call=${callId.take(8)} app=$foreground mode=$mode",
            )
        }
        val excluded = session?.onCallPulse(callId, foreground, mode, attributed) == true
        if (excluded) {
            suppressed = true
            mutedStrikes = 0
            recordingCallId = null
            attributedPackage = null
            CallAppTracker.activeCallPackage = null
            onActiveCallPackageChanged()
            withContext(NonCancellable) {
                if (meeting.meetingId == callId) {
                    runCatching { meeting.abort() }
                }
                try {
                    session?.abortCall(callId, reason = "excluded_caller")
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    debugLog?.logError("call abort after exclusion failed", e)
                }
                session?.noteExcludedCall(callId, attributed ?: foreground, foreground, mode, "pulse")
            }
            debugLog?.log(
                DebugLog.Tag.RECORDER,
                "call excluded by caller setting",
                "call=${callId.take(8)} app=${attributed ?: "?"} fg=${foreground ?: "?"} mode=$mode",
            )
            return
        }
    }

    private suspend fun handleCallEnd(mode: Int) = withContext(NonCancellable) {
        val callId = recordingCallId
        val owned = callId != null && meeting.meetingId == callId
        callActive = false
        suppressed = false
        mutedStrikes = 0
        recordingCallId = null
        attributedPackage = null
        CallAppTracker.activeCallPackage = null
        onActiveCallPackageChanged()
        val cleanedForeground = CallAppCatalog.cleanForeground(context, CallAppTracker.foregroundPackage)
        if (callId != null) {
            if (owned && meeting.isActive) meeting.stop()
            try {
                session?.onCallEnded(callId, cleanedForeground, mode)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                debugLog?.logError("call session end failed", e)
            }
        }
        debugLog?.log(
            DebugLog.Tag.RECORDER,
            "call ended",
            "call=${callId?.take(8) ?: "-"} mode=$mode",
        )
    }

    private suspend fun cleanupOnDisarm() {
        val callId = recordingCallId
        val wasActive = callActive
        val owned = callId != null && meeting.meetingId == callId
        callActive = false
        suppressed = false
        mutedStrikes = 0
        recordingCallId = null
        attributedPackage = null
        CallAppTracker.activeCallPackage = null
        onActiveCallPackageChanged()
        if (wasActive && owned && meeting.isActive) {
            val mode = currentMode()
            val cleanedForeground = CallAppCatalog.cleanForeground(context, CallAppTracker.foregroundPackage)
            meeting.stop()
            if (callId != null) {
                runCatching { session?.onCallEnded(callId, cleanedForeground, mode) }
            }
        }
        if (wasActive) {
            debugLog?.log(DebugLog.Tag.RECORDER, "call monitor disarmed during call", "owned=$owned")
        }
    }

    /**
     * True when any active recording configuration reports its client as
     * silenced; null when the state cannot be read (no configs, error).
     */
    private fun anyRecordingClientSilenced(): Boolean? {
        val am = runCatching { context.getSystemService(AudioManager::class.java) }.getOrNull()
            ?: return null
        val configs = runCatching { am.activeRecordingConfigurations }.getOrNull()
            ?: return null
        if (configs.isEmpty()) return null
        return try {
            configs.any { runCatching { it.isClientSilenced }.getOrDefault(false) }
        } catch (_: Exception) {
            null
        }
    }

    private fun currentMode(): Int = runCatching {
        context.getSystemService(AudioManager::class.java)?.mode
    }.getOrNull() ?: AudioManager.MODE_NORMAL

    /** True when the device is in a call mode right now. */
    fun isCallActive(): Boolean = AudioSourceSelector.isCallMode(currentMode())
}
