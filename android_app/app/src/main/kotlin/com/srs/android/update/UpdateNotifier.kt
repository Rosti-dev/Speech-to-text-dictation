package com.srs.android.update

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import com.srs.android.MainActivity
import com.srs.android.R

/** Update notifications: install confirmation fallback, ready, updated. */
object UpdateNotifier {
    const val CHANNEL_ID = "voxnote_updates"
    const val NOTIF_INSTALL_CONFIRM = 0x5A20
    const val NOTIF_UPDATE_READY = 0x5A21
    const val NOTIF_UPDATED = 0x5A22
    /** Dedicated request code: must not collide with any notification id. */
    private const val REQ_INSTALL_ACTION = 0x5A31

    private fun ensureChannel(context: Context) {
        val nm = context.getSystemService(NotificationManager::class.java) ?: return
        if (nm.getNotificationChannel(CHANNEL_ID) != null) return
        runCatching {
            nm.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_ID,
                    context.getString(R.string.update_notif_channel),
                    NotificationManager.IMPORTANCE_DEFAULT,
                )
            )
        }
    }

    private fun enabled(context: Context): Boolean =
        runCatching { NotificationManagerCompat.from(context).areNotificationsEnabled() }
            .getOrDefault(false)

    /**
     * The system installer needs user confirmation while VoxNote is in the
     * background. Tapping opens MainActivity, which re-checks the safety gate
     * and re-commits while visible; the raw installer intent is never exposed.
     */
    fun showInstallConfirm(context: Context, targetName: String): Boolean {
        if (!enabled(context)) return false
        return runCatching {
            ensureChannel(context)
            val open = Intent(context, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
            val contentIntent = PendingIntent.getActivity(
                context,
                NOTIF_INSTALL_CONFIRM,
                open,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val notification = NotificationCompat.Builder(context, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle(context.getString(R.string.update_notif_confirm_title, targetName))
                .setContentText(context.getString(R.string.update_notif_confirm_open_text))
                .setContentIntent(contentIntent)
                .setAutoCancel(true)
                .setPriority(NotificationCompat.PRIORITY_DEFAULT)
                .build()
            NotificationManagerCompat.from(context).notify(NOTIF_INSTALL_CONFIRM, notification)
            true
        }.getOrDefault(false)
    }

    /** A downloaded, verified update is waiting (auto-install off or not safe yet). */
    fun showUpdateReady(context: Context, targetName: String): Boolean {
        if (!enabled(context)) return false
        return runCatching {
            ensureChannel(context)
            val open = Intent(context, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
                .putExtra(MainActivity.EXTRA_INSTALL_UPDATE, true)
            val contentIntent = PendingIntent.getActivity(
                context,
                NOTIF_UPDATE_READY,
                open,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val install = Intent(context, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
                .putExtra(MainActivity.EXTRA_INSTALL_UPDATE, true)
            val installPendingIntent = PendingIntent.getActivity(
                context,
                REQ_INSTALL_ACTION,
                install,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val notification = NotificationCompat.Builder(context, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle(context.getString(R.string.update_notif_ready_title, targetName))
                .setContentText(context.getString(R.string.update_notif_ready_text))
                .setContentIntent(contentIntent)
                .addAction(
                    0,
                    context.getString(R.string.update_notif_action_install),
                    installPendingIntent,
                )
                .setAutoCancel(true)
                .setPriority(NotificationCompat.PRIORITY_DEFAULT)
                .build()
            NotificationManagerCompat.from(context).notify(NOTIF_UPDATE_READY, notification)
            true
        }.getOrDefault(false)
    }

    /** Shown by the MY_PACKAGE_REPLACED receiver after a successful update. */
    fun showUpdated(context: Context, versionName: String): Boolean {
        if (!enabled(context)) return false
        return runCatching {
            ensureChannel(context)
            val open = Intent(context, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
            val contentIntent = PendingIntent.getActivity(
                context,
                NOTIF_UPDATED,
                open,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val notification = NotificationCompat.Builder(context, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle(context.getString(R.string.update_notif_updated_title))
                .setContentText(context.getString(R.string.update_notif_updated_text, versionName))
                .setContentIntent(contentIntent)
                .setAutoCancel(true)
                .setPriority(NotificationCompat.PRIORITY_DEFAULT)
                .build()
            NotificationManagerCompat.from(context).notify(NOTIF_UPDATED, notification)
            true
        }.getOrDefault(false)
    }

    fun cancel(context: Context, id: Int) {
        runCatching { NotificationManagerCompat.from(context).cancel(id) }
    }
}
