package com.srs.android.audio

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.graphics.drawable.Icon
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import com.srs.android.R
import com.srs.android.SrsApplication
import com.srs.android.ime.VoiceInputIMEService
import com.srs.android.overlay.FloatingBubbleService
import java.util.Collections

/**
 * Foreground service that keeps the in-app recording session alive while the
 * user backgrounded the app. Posts a sticky "Recording" notification.
 *
 * Does NOT do any recording itself; it's a lifecycle anchor so Android
 * doesn't kill AudioRecorder + the upload coroutine when the user switches
 * away mid-session.
 *
 * ANCHOR / FGS contract (this is why the caller bookkeeping lives in the
 * companion):
 *  - The app is single-process (no android:process anywhere in the manifest):
 *    the Activity, IME, floating bubble, accessibility service and this
 *    service share one process and one SrsApplication. The companion
 *    [claims] map is therefore the single source of truth for which callers
 *    want the anchor, and it is updated synchronously when a caller asks for
 *    a start or stop.
 *  - Android delivers a crash (ForegroundServiceDidNotStartInTimeException)
 *    to the process whenever a service started via startForegroundService()
 *    is torn down (stopSelf / stopService / unbind) while it has not yet
 *    called startForeground() for that request. Therefore EVERY
 *    startForegroundService() request must be answered by startForeground()
 *    before any stopSelf(); ACTION_START promotes first and only then
 *    reconciles the claims. A SecurityException thrown from startForeground()
 *    itself is safe to catch because the platform clears the pending
 *    foreground requirement before enforcing the FGS type/while-in-use policy.
 *  - Clients must NEVER call ctx.stopService() while a promotion may still be
 *    pending. A stop is a claim release plus (best-effort) an ACTION_STOP
 *    intent; when that intent cannot be queued, the in-process companion
 *    state is reconciled directly on the main thread and the pending
 *    ACTION_START will see the released claim after promoting and stop.
 *  - Android 14+: a microphone FGS cannot be started from the background
 *    unless the app is while-in-use eligible (visible activity, visible
 *    overlay window such as the bubble, the app's own IME window). Check
 *    [canStartMicForegroundNow] before requesting the anchor from the meeting
 *    recorder. startForegroundService() itself throws synchronously when
 *    refused; [start] catches that and returns false.
 */
class RecordingService : Service() {
    companion object {
        private const val CHANNEL_ID = "srs_recording"
        const val NOTIF_ID = 0xC0DE
        const val ACTION_START = "com.srs.android.START_RECORDING"
        const val ACTION_STOP = "com.srs.android.STOP_RECORDING"
        /** Notification actions for a running meeting or call recording. */
        const val ACTION_STOP_MEETING = "com.srs.android.STOP_MEETING"
        const val ACTION_DISCARD_MEETING = "com.srs.android.DISCARD_MEETING"
        const val ACTION_ABORT_CALL = "com.srs.android.ABORT_CALL"
        const val ACTION_IGNORE_CALL_APP = "com.srs.android.IGNORE_CALL_APP"
        /** Rebuild the notification (for example when Ignore this app becomes available). */
        const val ACTION_REFRESH = "com.srs.android.REFRESH_RECORDING"

        /**
         * Identifies who is claiming the anchor. The app is single-process, so
         * all callers (Activity, IME, meeting recorder) share the companion
         * [claims] map; a caller's stop only releases its own claim, so one
         * teardown never yanks the foreground anchor out from under another's
         * session.
         */
        const val EXTRA_CALLER = "com.srs.android.extra.CALLER"
        const val CALLER_APP = "app"
        const val CALLER_IME = "ime"
        /**
         * The meeting recorder. It is a separate claim so that the app screen
         * tearing down its own claim (for example when the Activity is
         * destroyed with the screen off) never pulls the foreground anchor
         * out from under a running meeting.
         */
        const val CALLER_MEETING = "meeting"
        /** Hands-free drive dictation started from the Android Auto media surface. */
        const val CALLER_DRIVE = "drive"

        /** Optional notification title/text so a meeting reads differently. */
        const val EXTRA_TITLE = "com.srs.android.extra.TITLE"
        const val EXTRA_TEXT = "com.srs.android.extra.TEXT"

        private data class Claim(val title: String?, val text: String?)

        /**
         * The source of truth for which callers want the anchor. Synchronized
         * because [stop] may be called from any thread while the service's
         * main-thread handlers read it.
         */
        private val claims = Collections.synchronizedMap(LinkedHashMap<String, Claim>())

        /** True while any caller (app, IME, meeting, call) holds the anchor. */
        fun hasClaims(): Boolean = claims.isNotEmpty()

        @Volatile private var instance: RecordingService? = null

        private val mainHandler = Handler(Looper.getMainLooper())

        /**
         * Claim the anchor for [caller] and ask the platform to start the
         * service in the foreground. Never throws: if the FGS start is refused
         * synchronously (for example Android 14+ background mic-FGS
         * restriction) the claim is rolled back and false is returned.
         */
        fun start(ctx: Context, caller: String = CALLER_APP, title: String? = null, text: String? = null): Boolean {
            val previous = claims[caller]
            claims[caller] = Claim(title, text)
            return try {
                val i = Intent(ctx, RecordingService::class.java)
                    .setAction(ACTION_START)
                    .putExtra(EXTRA_CALLER, caller)
                if (!title.isNullOrBlank()) i.putExtra(EXTRA_TITLE, title)
                if (!text.isNullOrBlank()) i.putExtra(EXTRA_TEXT, text)
                // minSdk 29: startForegroundService is always available.
                ctx.startForegroundService(i)
                true
            } catch (e: Exception) {
                if (previous != null) claims[caller] = previous else claims.remove(caller)
                runCatching { SrsApplication.instance.debugLog.logError("recording anchor start refused", e) }
                false
            }
        }

        /**
         * Release [caller]'s claim. Never throws and never calls stopService:
         * if the stop intent cannot be queued (background start restricted),
         * the service is reconciled in-process on the main thread. If the
         * service has not been created yet, the pending ACTION_START handler
         * will see the released claim after promoting and stop itself.
         */
        fun stop(ctx: Context, caller: String = CALLER_APP) {
            claims.remove(caller)
            try {
                ctx.startService(
                    Intent(ctx, RecordingService::class.java)
                        .setAction(ACTION_STOP)
                        .putExtra(EXTRA_CALLER, caller)
                )
            } catch (e: Exception) {
                runCatching { SrsApplication.instance.debugLog.logError("recording anchor stop refused", e) }
                mainHandler.post { instance?.onClaimsChanged() }
            }
        }

        /** Rebuild the ongoing notification while the meeting/call anchor is active. */
        fun refresh(ctx: Context) {
            try {
                ctx.startService(
                    Intent(ctx, RecordingService::class.java).setAction(ACTION_REFRESH)
                )
            } catch (e: Exception) {
                runCatching { SrsApplication.instance.debugLog.logError("recording anchor refresh refused", e) }
                mainHandler.post { instance?.onClaimsChanged() }
            }
        }

        /**
         * Whether a microphone FGS may be started right now. Before Android 14
         * always true. From Android 14 the app must be while-in-use eligible:
         * a visible Activity, the floating bubble's visible overlay window, or
         * the app's own visible IME window (an enabled AccessibilityService
         * does not count).
         */
        fun canStartMicForegroundNow(): Boolean {
            if (Build.VERSION.SDK_INT < 34) return true
            return runCatching {
                SrsApplication.instance.hasVisibleActivity ||
                    FloatingBubbleService.isShowing ||
                    VoiceInputIMEService.isKeyboardVisible()
            }.getOrDefault(false)
        }
    }

    @Volatile private var foregroundPromoted = false

    override fun onCreate() {
        super.onCreate()
        instance = this
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java)
            if (nm.getNotificationChannel(CHANNEL_ID) == null) {
                nm.createNotificationChannel(
                    NotificationChannel(
                        CHANNEL_ID,
                        "Recording",
                        NotificationManager.IMPORTANCE_LOW,
                    ).apply { setShowBadge(false) }
                )
            }
        }
    }

    override fun onDestroy() {
        if (foregroundPromoted) {
            runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
        }
        foregroundPromoted = false
        if (instance === this) instance = null
        super.onDestroy()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_START -> {
                val caller = intent.getStringExtra(EXTRA_CALLER) ?: CALLER_APP
                // Answer the startForegroundService() request FIRST, before
                // anything that could throw. If promotion fails, promote()
                // stops the service only when no other caller holds a claim
                // (the platform clears fgRequired before the policy exception).
                val promoted = promote(caller)
                runCatching {
                    SrsApplication.instance.debugLog.log(
                        com.srs.android.data.DebugLog.Tag.RECORDER,
                        "recording anchor start",
                        "caller=$caller promoted=$promoted",
                    )
                }
                if (!promoted) return START_NOT_STICKY
                // The claim may have been released while this start was
                // queued; reconcile with the companion claims now.
                onClaimsChanged()
            }
            ACTION_STOP -> {
                onClaimsChanged()
            }
            ACTION_STOP_MEETING -> {
                runCatching { SrsApplication.instance.meeting.stop() }
            }
            ACTION_DISCARD_MEETING -> {
                runCatching { SrsApplication.instance.meeting.discard() }
            }
            ACTION_ABORT_CALL -> {
                // Discard the whole call: pending segments, retained audio,
                // metadata and any call note already created for this call.
                runCatching { SrsApplication.instance.abortActiveCallRecording() }
            }
            ACTION_IGNORE_CALL_APP -> {
                // Never record calls from this app again, and throw this call away.
                runCatching { SrsApplication.instance.ignoreActiveCallApp() }
            }
            ACTION_REFRESH -> {
                onClaimsChanged()
            }
            else -> onClaimsChanged()
        }
        return START_NOT_STICKY
    }

    /**
     * Promote to foreground with a minimal, allocation-light notification that
     * cannot fail on resource lookups. On success the detailed notification
     * replaces it via [updateNotification]. On failure the triggering
     * [caller]'s claim is dropped (so it cannot leak and block future anchor
     * retries); other callers' claims are preserved and the service stops
     * itself only when no claim remains. This is safe because the platform
     * clears the pending foreground requirement before throwing the FGS policy
     * exception.
     */
    private fun promote(caller: String): Boolean {
        return try {
            startForeground(NOTIF_ID, minimalNotification())
            foregroundPromoted = true
            true
        } catch (e: Exception) {
            runCatching { SrsApplication.instance.debugLog.logError("recording foreground start failed", e) }
            foregroundPromoted = false
            val removed = claims.remove(caller)
            if (claims.isEmpty()) {
                stopSelf()
            } else {
                runCatching {
                    SrsApplication.instance.debugLog.log(
                        com.srs.android.data.DebugLog.Tag.RECORDER,
                        "recording anchor promote failed with other claims",
                        "caller=$caller removed=${removed != null} remaining=${claims.size}",
                    )
                }
            }
            false
        }
    }

    private fun minimalNotification(): Notification =
        Notification.Builder(this, CHANNEL_ID)
            .setContentTitle("VoxNote")
            .setContentText("Recording in progress")
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setOngoing(true)
            .setPriority(Notification.PRIORITY_LOW)
            .build()

    private fun onClaimsChanged() {
        if (Looper.myLooper() != Looper.getMainLooper()) {
            mainHandler.post { onClaimsChanged() }
            return
        }
        if (claims.isEmpty()) {
            stopIfNoCallers()
        } else {
            updateNotification()
        }
    }

    private fun stopIfNoCallers() {
        if (foregroundPromoted) {
            runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
        }
        foregroundPromoted = false
        stopSelf()
    }

    private fun updateNotification() {
        if (!foregroundPromoted) return
        runCatching {
            getSystemService(NotificationManager::class.java)?.notify(NOTIF_ID, buildNotification())
        }
    }

    private fun buildNotification(): Notification {
        val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            Notification.Builder(this, CHANNEL_ID)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this)
        }
        val meeting = claims.containsKey(CALLER_MEETING)
        val claim = synchronized(claims) { claims[CALLER_MEETING] ?: claims.values.firstOrNull() }
        val title = claim?.title?.takeIf { it.isNotBlank() } ?: "VoxNote"
        val text = claim?.text?.takeIf { it.isNotBlank() } ?: "Recording in progress"
        builder
            .setContentTitle(title)
            .setContentText(text)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setOngoing(true)
            .setPriority(Notification.PRIORITY_LOW)
        // A running meeting or call gets Stop / Abort (or Cancel for meetings)
        // right in the shade. Calls also get "Ignore this app" once the
        // calling app is known; that discards this call and never records
        // calls from that app again.
        if (meeting) {
            val rec = runCatching { SrsApplication.instance.meeting }.getOrNull()
            val call = runCatching { rec?.isCallRecording == true }.getOrDefault(false)
            builder.addAction(action(ACTION_STOP_MEETING, 1, R.drawable.ic_stop, R.string.notif_stop))
            if (call) {
                builder.addAction(action(ACTION_ABORT_CALL, 2, R.drawable.ic_cancel, R.string.notif_abort_call))
                if (CallAppTracker.activeCallPackage != null) {
                    builder.addAction(action(ACTION_IGNORE_CALL_APP, 3, R.drawable.ic_block, R.string.notif_ignore_app))
                }
            } else {
                builder.addAction(action(ACTION_DISCARD_MEETING, 2, R.drawable.ic_cancel, R.string.notif_cancel))
            }
        }
        return builder.build()
    }

    private fun action(action: String, requestCode: Int, iconRes: Int, labelRes: Int): Notification.Action =
        Notification.Action.Builder(
            Icon.createWithResource(this, iconRes),
            getString(labelRes),
            PendingIntent.getService(
                this,
                requestCode,
                Intent(this, RecordingService::class.java).setAction(action),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
            ),
        ).build()

    override fun onBind(intent: Intent?): IBinder? = null
}
