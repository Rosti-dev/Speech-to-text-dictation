package com.srs.android.audio

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import com.srs.android.MainActivity
import com.srs.android.R

/** Background-recovered transcript notifications ("Dictation ready"). */
object TranscriptNotifier {
    const val CHANNEL_ID = "voxnote_transcripts"
    const val NOTIF_TRANSCRIPT_READY = 0x5A30

    private fun ensureChannel(context: Context) {
        val nm = context.getSystemService(NotificationManager::class.java) ?: return
        if (nm.getNotificationChannel(CHANNEL_ID) != null) return
        runCatching {
            nm.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_ID,
                    context.getString(R.string.transcript_notif_channel),
                    NotificationManager.IMPORTANCE_DEFAULT,
                )
            )
        }
    }

    private fun enabled(context: Context): Boolean =
        runCatching { NotificationManagerCompat.from(context).areNotificationsEnabled() }
            .getOrDefault(false)

    /**
     * Show a completed transcript summary. Tapping opens History where the
     * full text was saved; nothing is auto-typed into an unknown field here.
     */
    fun showTranscriptReady(context: Context, text: String): Boolean {
        val preview = text.trim().replace(Regex("\\s+"), " ").take(120)
        if (preview.isBlank()) return false
        if (!enabled(context)) return false
        return runCatching {
            ensureChannel(context)
            val open = Intent(context, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
                .putExtra(MainActivity.EXTRA_OPEN_SCREEN, MainActivity.SCREEN_HISTORY)
            val contentIntent = PendingIntent.getActivity(
                context,
                NOTIF_TRANSCRIPT_READY,
                open,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val notification = NotificationCompat.Builder(context, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle(context.getString(R.string.transcript_notif_title))
                .setContentText(context.getString(R.string.transcript_notif_text, preview))
                .setContentIntent(contentIntent)
                .setAutoCancel(true)
                .setOnlyAlertOnce(true)
                .setPriority(NotificationCompat.PRIORITY_DEFAULT)
                .build()
            NotificationManagerCompat.from(context).notify(NOTIF_TRANSCRIPT_READY, notification)
            true
        }.getOrDefault(false)
    }

    fun cancel(context: Context) {
        runCatching { NotificationManagerCompat.from(context).cancel(NOTIF_TRANSCRIPT_READY) }
    }
}
