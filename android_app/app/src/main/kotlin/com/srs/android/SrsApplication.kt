package com.srs.android

import android.app.Activity
import android.app.Application
import android.content.ComponentName
import android.content.Context
import android.database.ContentObserver
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import com.srs.android.audio.AudioChunker
import com.srs.android.audio.AudioRecorder
import com.srs.android.audio.CallAppTracker
import com.srs.android.audio.CallRecorder
import com.srs.android.audio.CallSessionManager
import com.srs.android.audio.MediaFocusController
import com.srs.android.audio.MeetingRecorder
import com.srs.android.audio.RecordingService
import com.srs.android.data.CallAudioStore
import com.srs.android.data.CallDiagnosticsStore
import com.srs.android.data.CallMetaStore
import com.srs.android.data.DebugLog
import com.srs.android.data.ExternalCopyStore
import com.srs.android.data.ImeMemory
import com.srs.android.data.LocaleHelper
import com.srs.android.data.LogShipper
import com.srs.android.data.NotesStore
import com.srs.android.data.PendingRetryScheduler
import com.srs.android.data.PendingStore
import com.srs.android.data.SrsApi
import com.srs.android.data.SettingsStore
import com.srs.android.data.TranscriptStore
import com.srs.android.data.UpdatePolicy
import com.srs.android.data.defaultHttpClient
import com.srs.android.ime.VoiceInputIMEService
import com.srs.android.overlay.FloatingBubbleService
import com.srs.android.update.InstallGate
import com.srs.android.update.UpdateManager
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import java.io.File

/**
 * Application-wide singletons. We keep one OkHttpClient, one SettingsStore,
 * one TranscriptStore, and one AudioRecorder pair. The IME service reuses
 * these via [instance] so its transcription path matches the in-app path
 * exactly (same audio format, same token, same network stack).
 */
class SrsApplication : Application() {
    lateinit var client: OkHttpClient
        private set
    lateinit var api: SrsApi
        private set
    /** In-app updater backed by GitHub Releases. */
    lateinit var updates: UpdateManager
        private set
    lateinit var settings: SettingsStore
        private set
    lateinit var transcripts: TranscriptStore
        private set

    /** Local plain-text notes. No sync, no background work. */
    lateinit var notes: NotesStore
        private set

    /** Mirrors transcripts/notes/call notes into Documents/VoxNote (opt-in). */
    lateinit var externalCopies: ExternalCopyStore
        private set
    lateinit var recorder: AudioRecorder
        private set

    /** Durable queue of recordings whose upload failed (History retry UI). */
    lateinit var pending: PendingStore
        private set

    /** Wake tick for live recovery workers when a retryable job is parked. */
    val pendingRetryTicks = MutableSharedFlow<Unit>(
        extraBufferCapacity = 1,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )

    /**
     * Long-form meeting recorder. It is owned by the Application, not by a
     * screen, so a meeting keeps recording when the Activity is destroyed
     * (screen off, rotation, the user leaving the app). The foreground
     * service keeps the process alive in that case.
     */
    lateinit var meeting: MeetingRecorder
        private set

    /**
     * Starts a recording automatically around phone and VoIP calls. It is
     * only armed when the user turned "Record calls" on.
     */
    lateinit var callRecorder: CallRecorder
        private set

    /** Remembers the last non-SRS keyboard, synchronously (see [ImeMemory]). */
    lateinit var imeMemory: ImeMemory
        private set

    /** Shared rolling debug log surfaced in the in-app Diagnostics panel. */
    val debugLog: DebugLog = DebugLog()

    /** "Pause media while recording" transient audio focus, shared by all capture paths. */
    lateinit var mediaFocus: MediaFocusController
        private set

    /** Retained (compressed OGG/Opus) call audio, metadata and local diagnostics. */
    lateinit var callAudio: CallAudioStore
        private set
    lateinit var callMeta: CallMetaStore
        private set
    lateinit var callDiagnostics: CallDiagnosticsStore
        private set
    lateinit var callSessions: CallSessionManager
        private set

    /** Holds small chunk files; cleaned between sessions by AudioChunker. */
    lateinit var chunkDir: File
        private set

    /**
     * Process-lifetime log shipper. Lazily created; only started when the user
     * has toggled "send logs to host" on so we don't burn battery/data for
     * users who don't want it. The IME reads its [status] without configuring
     * it - both Activity and IME share the same [debugLog] queue.
     */
    var logShipper: LogShipper? = null
        private set

    private val appScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    /** Number of started (visible or transitioning to visible) Activities. */
    @Volatile private var startedActivities = 0

    /**
     * Whether one of the app's Activities is currently started (visible in
     * the foreground or in a multi-window state). Android 14+ uses this as a
     * while-in-use eligibility signal for starting the microphone FGS.
     */
    val hasVisibleActivity: Boolean get() = startedActivities > 0

    /**
     * Apply the user's app language before any resource is read. On Android
     * 13+ the platform LocaleManager does the work; on older releases this
     * wraps the base context.
     */
    override fun attachBaseContext(base: Context) {
        super.attachBaseContext(LocaleHelper.wrap(base))
        // As early as possible: catches a crash in onCreate or in any screen.
        installCrashLogger()
    }

    override fun onCreate() {
        super.onCreate()
        registerActivityLifecycleCallbacks(object : ActivityLifecycleCallbacks {
            override fun onActivityStarted(activity: Activity) {
                startedActivities++
            }

            override fun onActivityStopped(activity: Activity) {
                startedActivities = (startedActivities - 1).coerceAtLeast(0)
                if (startedActivities == 0) {
                    appScope.launch {
                        runCatching { updates.onAppBackgrounded() }
                    }
                }
            }

            override fun onActivityCreated(activity: Activity, savedInstanceState: Bundle?) = Unit
            override fun onActivityResumed(activity: Activity) {
                appScope.launch {
                    retryMeetingAnchorIfNeeded()
                }
            }
            override fun onActivityPaused(activity: Activity) = Unit
            override fun onActivitySaveInstanceState(activity: Activity, outState: Bundle) = Unit
            override fun onActivityDestroyed(activity: Activity) = Unit
        })
        surfaceLastCrash()
        client = defaultHttpClient()
        settings = SettingsStore(this)
        api = SrsApi(
            clientLazy = lazy { client },
            pinProvider = { settings.loadHostPin() },
        )
        updates = UpdateManager(this, settings, debugLog)
        appScope.launch { runCatching { updates.cleanupCache() } }
        appScope.launch {
            runCatching { settings.loadUpdateAutoCheck() }
                .onSuccess { updates.onAutoCheckChanged(it) }
        }
        // Warm the opt-in Documents/VoxNote copy flag before any transcript or
        // note can be appended, so the copy engine never sees a stale "off".
        appScope.launch { runCatching { settings.loadExternalCopies() } }
        // Fail-closed startup reconciliation for legacy/partial pairing state:
        // unpinned tokens, orphan pins and http:// hosts are cleared/migrated.
        appScope.launch { runCatching { settings.discardLegacyPairing() } }
        imeMemory = ImeMemory(this)
        externalCopies = ExternalCopyStore(this)
        transcripts = TranscriptStore(this, externalCopies)
        notes = NotesStore(this, externalCopies)
        mediaFocus = MediaFocusController(
            context = this,
            enabled = { settings.pauseMediaOnRecord.value },
            debugLog = debugLog,
        )
        callAudio = CallAudioStore(filesDir)
        callMeta = CallMetaStore(filesDir)
        callDiagnostics = CallDiagnosticsStore(filesDir)
        // CallSessionManager is initialized below; the callback only runs when
        // a job is processed after Application.onCreate has finished.
        pending = PendingStore(
            this,
            retainCallAudio = { job, file -> callSessions.onCallSegmentRetained(job, file) },
            onRetryablePending = {
                // Guarded so an early park can never crash the capture path.
                runCatching {
                    pendingRetryTicks.tryEmit(Unit)
                    // Never replace a scheduled or running retry job; its own
                    // reschedule after jobFinished picks up new work.
                    PendingRetryScheduler.scheduleIfIdle(this@SrsApplication)
                }
            },
        )
        chunkDir = File(cacheDir, "audio_chunks").apply { mkdirs() }
        recorder = AudioRecorder(this)
        callSessions = CallSessionManager(
            context = this,
            notes = notes,
            metaStore = callMeta,
            audioStore = callAudio,
            diagnostics = callDiagnostics,
            pendingStore = pending,
            ignoredApps = { settings.ignoredCallApps.value },
            excludedCallers = { settings.excludedCallersNow() },
            callAudioRetentionDays = { settings.callAudioRetentionDays.value },
            callAudioMaxMb = { settings.callAudioMaxMb.value },
            debugLog = debugLog,
        )
        meeting = MeetingRecorder(
            recorder = recorder,
            pendingStore = pending,
            api = api,
            token = { settings.loadToken() },
            jobTarget = { settings.jobTarget() },
            // A background meeting has no health monitor; it uses the last
            // remembered live grant. The server still enforces /asr.
            hostOutputAllowed = { settings.remoteOutputGranted.value },
            // A meeting is never blocked by the host's health: the segments
            // are uploaded when the host answers and parked until then.
            hostReady = { true },
            persistTranscript = { job, text -> persistJobTranscript(job, text) },
            debugLog = debugLog,
            segmentMillis = { settings.meetingSegmentMillis.value.toLong() },
            mediaFocus = mediaFocus,
            onRecordingDiscarded = { id, wasCall ->
                if (wasCall) {
                    // Durable tombstone BEFORE abort returns, so even a crash
                    // before the async cleanup cannot resurrect this call.
                    runCatching { callMeta.markAborted(id) }
                    appScope.launch { runCatching { callSessions.abortCall(id, "discarded") } }
                }
            },
            onRecordingFailed = { id, wasCall ->
                if (wasCall) appScope.launch {
                    runCatching { callSessions.onCallEnded(id, CallAppTracker.foregroundPackage, -1) }
                }
            },
            onRecordingChanged = { active ->
                // The microphone foreground service is what keeps the capture
                // alive when the screen is off or the Activity is gone.
                runCatching {
                    if (active) {
                        val call = meeting.isCallRecording
                        if (RecordingService.canStartMicForegroundNow()) {
                            val ok = RecordingService.start(
                                this,
                                RecordingService.CALLER_MEETING,
                                getString(if (call) R.string.call_notification_title else R.string.meeting_notification_title),
                                getString(if (call) R.string.call_notification_text else R.string.meeting_notification_text),
                            )
                            if (!ok) {
                                debugLog.log(DebugLog.Tag.RECORDER, "recording anchor not started", "call=$call")
                            }
                        } else {
                            debugLog.log(DebugLog.Tag.RECORDER, "recording anchor skipped", "background mic FGS not allowed call=$call")
                        }
                    } else {
                        RecordingService.stop(this, RecordingService.CALLER_MEETING)
                    }
                }.onFailure {
                    debugLog.logError("Recording service anchor failed", it)
                }
            },
        )
        instance = this
        callRecorder = CallRecorder(
            context = this,
            meeting = meeting,
            debugLog = debugLog,
            ignoredApps = { settings.ignoredCallApps.value },
            session = callSessions,
            onActiveCallPackageChanged = { runCatching { RecordingService.refresh(this) } },
        )
        appScope.launch {
            // Warm the exclusion cache before the recorder can arm or adopt a call.
            runCatching { settings.loadExcludedCallers() }
            // Follow the setting for the whole process lifetime. Arming only
            // starts a cheap 1.5 s audio-mode poll; disarming stops it.
            settings.recordCalls.collect { enabled ->
                callRecorder.arm(enabled)
            }
        }
        appScope.launch {
            // Reconcile a call interrupted by process death. If the device is
            // still in a call and call recording is enabled, CallRecorder
            // adopts the same callId; otherwise metadata/note are finalized.
            runCatching { settings.loadExcludedCallers() }
            val enabled = runCatching { settings.loadRecordCalls() }.getOrDefault(false)
            runCatching { callSessions.reconcileStartup(enabled) }
                .onFailure { debugLog.logError("call reconciliation failed", it) }
            val audioDays = runCatching { settings.loadCallAudioRetentionDays() }.getOrDefault(30)
            val audioMaxMb = runCatching { settings.loadCallAudioMaxMb() }.getOrDefault(1024)
            runCatching { callSessions.pruneCallAudio(audioDays, audioMaxMb) }
                .onFailure { debugLog.logError("call audio pruning failed", it) }
        }
        maybeStartLogShipper()
        trackLastInputMethod()
        pruneMetadataOnStartup()
        appScope.launch {
            if (runCatching { pending.hasAnyPendingWork() }.getOrDefault(false)) {
                PendingRetryScheduler.scheduleIfIdle(this@SrsApplication)
            }
        }
    }

    /**
     * Drop finished job metadata and History dedupe receipts older than the
     * configured retention. Pending audio and transcripts are never touched.
     * Runs on IO so startup is not blocked.
     */
    private fun pruneMetadataOnStartup() {
        appScope.launch {
            try {
                val days = settings.loadMetadataRetentionDays()
                if (days > 0) {
                    val cutoff = System.currentTimeMillis() - days * 86_400_000L
                    val removed = pending.pruneCompleted(cutoff)
                    transcripts.pruneReceipts(cutoff)
                    val markers = runCatching { callMeta.pruneAborted(cutoff) }.getOrDefault(0)
                    debugLog.log(DebugLog.Tag.APP, "metadata pruned", "days=$days jobs=$removed callMarkers=$markers")
                }
            } catch (e: kotlinx.coroutines.CancellationException) {
                throw e
            } catch (e: Exception) {
                debugLog.logError("metadata pruning failed", e)
            }
        }
    }

    /**
     * Remember the last non-SRS keyboard. `switchToPreviousInputMethod()` is
     * unreliable on some OEMs (notably Samsung), so the IME's switch button
     * falls back to switching directly to this remembered component.
     */
    private fun trackLastInputMethod() {
        val self = ComponentName(this, com.srs.android.ime.VoiceInputIMEService::class.java)
        val resolver = contentResolver
        fun record() {
            val id = Settings.Secure.getString(
                resolver, Settings.Secure.DEFAULT_INPUT_METHOD
            ) ?: return
            val component = ComponentName.unflattenFromString(id) ?: return
            if (component == self) return
            if (imeMemory.lastOtherIme() == id) return
            // Synchronous write on purpose: the process can be killed the
            // instant the user leaves this IME, and an asynchronous write
            // loses that race (that empty memory is what made the switch key
            // fall back to the system's "previous", which means "next" on
            // several OEMs). The DataStore copy is kept for installs that
            // predate ImeMemory and as a second read source.
            imeMemory.setLastOtherIme(id)
            appScope.launch { settings.setLastOtherIme(id) }
            debugLog.log(DebugLog.Tag.APP, "last keyboard remembered", id)
        }
        val observer = object : ContentObserver(Handler(Looper.getMainLooper())) {
            override fun onChange(selfChange: Boolean) {
                record()
            }
        }
        resolver.registerContentObserver(
            Settings.Secure.getUriFor(Settings.Secure.DEFAULT_INPUT_METHOD),
            false,
            observer,
        )
        record()
    }

    /**
     * Persist the next uncaught exception to a file before the process dies.
     * The in-memory debug log cannot survive a crash, so this is the only way
     * to learn WHY the app went down (user reported Settings crashing/auto-
     * closing). [surfaceLastCrash] surfaces it on the next launch, where the
     * log shipper can forward it to the host.
     */
    private fun installCrashLogger() {
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, throwable ->
            val text = "at=${System.currentTimeMillis()}\n" +
                "version=${BuildConfigWrapper.appVersion} sdk=${android.os.Build.VERSION.SDK_INT}\n" +
                "thread=${thread.name}\n" +
                throwable.stackTraceToString()
            runCatching { File(filesDir, CRASH_FILE).writeText(text) }
            // If the process dies before any UI can show the report, this copy
            // is readable from the phone's file manager without a computer.
            runCatching { writeCrashToDownloads(text) }
            previous?.uncaughtException(thread, throwable)
        }
    }

    /**
     * Best-effort MediaStore copy in Downloads/VoxNote. No storage permission
     * is needed for the app's own downloads on Android 10+.
     */
    private fun writeCrashToDownloads(text: String) {
        val stamp = java.text.SimpleDateFormat("yyyyMMdd-HHmmss", java.util.Locale.US)
            .format(java.util.Date())
        val values = android.content.ContentValues().apply {
            put(
                android.provider.MediaStore.Downloads.DISPLAY_NAME,
                "VoxNote-crash-$stamp.txt",
            )
            put(android.provider.MediaStore.Downloads.MIME_TYPE, "text/plain")
            put(
                android.provider.MediaStore.Downloads.RELATIVE_PATH,
                android.os.Environment.DIRECTORY_DOWNLOADS + "/VoxNote",
            )
        }
        val uri = contentResolver.insert(
            android.provider.MediaStore.Downloads.EXTERNAL_CONTENT_URI,
            values,
        ) ?: return
        contentResolver.openOutputStream(uri)?.use {
            it.write(text.toByteArray(Charsets.UTF_8))
        }
    }

    /**
     * Crash text from the previous run, if any. MainActivity shows it once so
     * the user can copy the stack trace even when no computer is attached.
     */
    var lastCrashText: String? = null
        private set

    fun clearLastCrash() {
        lastCrashText = null
    }

    /** Push a crash recorded by the previous run into the debug log. */
    private fun surfaceLastCrash() {
        val f = File(filesDir, CRASH_FILE)
        if (!f.exists()) return
        val text = runCatching { f.readText() }.getOrNull()
        runCatching { f.delete() }
        if (!text.isNullOrBlank()) {
            lastCrashText = text
            debugLog.log(DebugLog.Tag.ERROR, "previous run crashed", text.take(2000))
        }
    }

    /**
     * Single routing point for finished transcripts.
     *
     * Call recordings become a note titled "Call ..." (one note per call,
     * segments appended) and are never typed into the phone or pasted on the
     * PC. Meetings keep their grouped History card; everything else is a
     * normal History entry.
     */
    suspend fun persistJobTranscript(job: com.srs.android.data.AudioJob, text: String) {
        when {
            job.source == PendingStore.SOURCE_CALL -> {
                // Single serialized path for call notes: honors abort/delete
                // tombstones, dedupes segments by requestId and merges metadata.
                callSessions.persistCallTranscript(job, text)
            }
            job.target.destination == "notes" -> notes.add(text)
            job.source == PendingStore.SOURCE_MEETING -> transcripts.append(
                text,
                settings.language.value,
                settings.deviceName.value,
                job.requestId,
                job.meetingId,
                source = job.source,
            )
            else -> transcripts.append(
                text,
                settings.language.value,
                settings.deviceName.value,
                job.requestId,
                source = job.source,
            )
        }
    }

    /**
     * True when any capture path is active or an install gate capture is in
     * flight. All getters used here are safe to call from any thread (Service
     * anchor claims are synchronized; the rest are volatile/state reads).
     */
    fun isCaptureBusyForUpdate(): Boolean {
        val recording = recorder.isActive() || recorder.isPaused()
        val allowed = UpdatePolicy.canInstallNow(
            recording = recording,
            meetingActive = meeting.isActive,
            meetingFinishing = meeting.status.value is MeetingRecorder.Status.Finishing,
            callActive = callRecorder.isCallActive(),
            imeVisible = VoiceInputIMEService.isKeyboardVisible(),
            bubbleRecording = FloatingBubbleService.isRecording,
            anchorClaimed = RecordingService.hasClaims(),
        )
        return !allowed || InstallGate.captureActive()
    }

    /** Persist an ignored call app (called from the call notification action). */
    fun ignoreCallApp(pkg: String) {
        appScope.launch { runCatching { settings.ignoreCallApp(pkg) } }
    }

    /**
     * Abort the running call recording from its notification. Discards pending
     * segments and (via onRecordingDiscarded -> CallSessionManager.abortCall)
     * deletes retained audio, metadata and the call note, including segments
     * that were already transcribed. Works while recording, paused or finishing.
     */
    fun abortActiveCallRecording(): Boolean {
        val m = meeting
        if (!m.isCallRecording) return false
        if (!m.isActive && m.status.value !is MeetingRecorder.Status.Finishing) return false
        return runCatching { m.abort() }.getOrDefault(false)
    }

    /** "Ignore this app" in the call notification: persist the choice and abort this call. */
    fun ignoreActiveCallApp() {
        CallAppTracker.activeCallPackage?.let { ignoreCallApp(it) }
        abortActiveCallRecording()
    }

    /**
     * Startup-failure cleanup for the floating mic: clear the persistent
     * choice and stop the overlay service. Uses appScope so the preference
     * write finishes even if the service is torn down immediately. Normal
     * turn-off paths in [FloatingBubbleService] persist the preference before
     * stopping themselves.
     */
    fun disableFloatingBubble() {
        appScope.launch { runCatching { settings.setFloatingBubble(false) } }
        com.srs.android.overlay.FloatingBubbleService.stop(this)
    }

    /**
     * The meeting recorder skips its microphone foreground anchor when the app
     * was backgrounded without while-in-use eligibility. Retry once an
     * Activity is visible again so the anchor is restored.
     */
    private fun retryMeetingAnchorIfNeeded() {
        runCatching {
            if (!meeting.isActive || RecordingService.hasClaims() ||
                !RecordingService.canStartMicForegroundNow()
            ) {
                return
            }
            val call = meeting.isCallRecording
            val ok = RecordingService.start(
                this,
                RecordingService.CALLER_MEETING,
                getString(
                    if (call) R.string.call_notification_title
                    else R.string.meeting_notification_title
                ),
                getString(
                    if (call) R.string.call_notification_text
                    else R.string.meeting_notification_text
                ),
            )
            if (!ok) {
                debugLog.log(
                    DebugLog.Tag.RECORDER,
                    "recording anchor not started",
                    "call=$call retry=true",
                )
            }
        }.onFailure {
            debugLog.logError("Recording service anchor retry failed", it)
        }
    }

    /** Start the [LogShipper] if the user opted in; safe to call repeatedly. */
    fun maybeStartLogShipper() {
        if (logShipper != null) return
        val ship = LogShipper(
            api = api,
            settings = settings,
            debugLog = debugLog,
            deviceId = {
                settings.loadPairedDeviceId().takeIf { it.isNotBlank() }
                    ?: settings.loadToken().takeIf { it.isNotBlank() }
                        ?.let { it.hashCode().toString(16) }
                    ?: "unpaired"
            },
            deviceName = { settings.deviceName.value.ifBlank { "android" } },
            appVersion = { BuildConfigWrapper.appVersion },
            token = { settings.loadToken() },
            host = { settings.host.value },
            port = { settings.port.value },
        )
        logShipper = ship
        // Only actually run it if the user has opted in.
        appScope.launch {
            if (settings.sendingLogs.value) ship.start()
        }
    }

    companion object {
        @Volatile lateinit var instance: SrsApplication
            private set

        private const val CRASH_FILE = "crash_last.txt"
    }
}
