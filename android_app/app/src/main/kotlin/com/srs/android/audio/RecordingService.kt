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
import android.os.IBinder
import com.srs.android.R
import com.srs.android.SrsApplication

/**
 * Foreground service that keeps the in-app recording session alive while the
 * user backgrounded the app. Posts a sticky "Recording" notification.
 *
 * Does NOT do any recording itself; it's a lifecycle anchor so Android
 * doesn't kill AudioRecorder + the upload coroutine when the user switches
 * away mid-session.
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
         * Identifies who is claiming the anchor. Two processes of the same app
         * (MainScreen and the IME) can hold sessions at different times; a
         * caller's stop only releases its own claim, so one teardown never
         * yanks the foreground anchor out from under the other's session.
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

        /** Optional notification title/text so a meeting reads differently. */
        const val EXTRA_TITLE = "com.srs.android.extra.TITLE"
        const val EXTRA_TEXT = "com.srs.android.extra.TEXT"

        fun start(ctx: Context, caller: String = CALLER_APP, title: String? = null, text: String? = null) {
            val i = Intent(ctx, RecordingService::class.java)
                .setAction(ACTION_START)
                .putExtra(EXTRA_CALLER, caller)
            if (!title.isNullOrBlank()) i.putExtra(EXTRA_TITLE, title)
            if (!text.isNullOrBlank()) i.putExtra(EXTRA_TEXT, text)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                ctx.startForegroundService(i)
            } else {
                ctx.startService(i)
            }
        }

        fun stop(ctx: Context, caller: String = CALLER_APP) {
            ctx.startService(
                Intent(ctx, RecordingService::class.java)
                    .setAction(ACTION_STOP)
                    .putExtra(EXTRA_CALLER, caller)
            )
        }

        /** Rebuild the ongoing notification while the meeting/call anchor is active. */
        fun refresh(ctx: Context) {
            runCatching {
                ctx.startService(
                    Intent(ctx, RecordingService::class.java).setAction(ACTION_REFRESH)
                )
            }
        }
    }

    /** Callers currently claiming the anchor; only the main thread touches this. */
    private val activeCallers = linkedSetOf<String>()

    /** Optional notification text set by the caller that claimed the anchor. */
    private var title: String? = null
    private var text: String? = null

    override fun onCreate() {
        super.onCreate()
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

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_START -> {
                activeCallers.add(intent.getStringExtra(EXTRA_CALLER) ?: CALLER_APP)
                title = intent.getStringExtra(EXTRA_TITLE)
                text = intent.getStringExtra(EXTRA_TEXT)
                try {
                    // The manifest declares foregroundServiceType="microphone",
                    // so this two-arg call promotes with the mic type. If the
                    // system refuses promotion (FGS-start restrictions, OEM
                    // quirks), degrade to a no-op service instead of crashing
                    // the host process (an IME crash takes the keyboard down).
                    startForeground(NOTIF_ID, buildNotification())
                } catch (e: Exception) {
                    stopSelf()
                    return START_NOT_STICKY
                }
            }
            ACTION_STOP -> {
                activeCallers.remove(intent.getStringExtra(EXTRA_CALLER) ?: CALLER_APP)
                if (activeCallers.isEmpty()) {
                    stopForeground(STOP_FOREGROUND_REMOVE)
                    stopSelf()
                }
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
                if (activeCallers.isEmpty()) {
                    stopSelf()
                } else {
                    runCatching {
                        getSystemService(NotificationManager::class.java)
                            ?.notify(NOTIF_ID, buildNotification())
                    }
                }
            }
            else -> stopSelf()
        }
        return START_NOT_STICKY
    }

    private fun buildNotification(): Notification {
        val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            Notification.Builder(this, CHANNEL_ID)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this)
        }
        builder
            .setContentTitle(title ?: "VoxNote")
            .setContentText(text ?: "Recording in progress")
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setOngoing(true)
            .setPriority(Notification.PRIORITY_LOW)
        // A running meeting or call gets Stop / Abort (or Cancel for meetings)
        // right in the shade. Calls also get "Ignore this app" once the
        // calling app is known; that discards this call and never records
        // calls from that app again.
        if (activeCallers.contains(CALLER_MEETING)) {
            val meeting = SrsApplication.instance.meeting
            builder.addAction(action(ACTION_STOP_MEETING, 1, R.drawable.ic_stop, R.string.notif_stop))
            if (meeting.isCallRecording) {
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
