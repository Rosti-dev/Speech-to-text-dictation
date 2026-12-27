package com.srs.android.update

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.os.Build
import com.srs.android.SrsApplication

/** Action attached to the PendingIntent passed to PackageInstaller.Session.commit. */
const val ACTION_INSTALL_STATUS = "com.srs.android.action.UPDATE_INSTALL_STATUS"

/**
 * Receives PackageInstaller session status broadcasts for the in-app updater.
 * Manifest-declared and not exported. A pending user action is handed to
 * [UpdateManager.onPendingUserAction], which decides between launching the
 * confirmation directly (app visible) and posting a notification.
 */
class UpdateInstallReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        runCatching {
            val sessionId = intent.getIntExtra(PackageInstaller.EXTRA_SESSION_ID, -1)
            val status = intent.getIntExtra(
                PackageInstaller.EXTRA_STATUS,
                PackageInstaller.STATUS_FAILURE,
            )
            val message = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)
            when (status) {
                PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                    val confirmation: Intent? = if (Build.VERSION.SDK_INT >= 33) {
                        intent.getParcelableExtra(
                            Intent.EXTRA_INTENT,
                            Intent::class.java,
                        )
                    } else {
                        @Suppress("DEPRECATION")
                        intent.getParcelableExtra(Intent.EXTRA_INTENT)
                    }
                    SrsApplication.instance.updates.onPendingUserAction(sessionId, confirmation)
                }
                else -> {
                    SrsApplication.instance.updates.onInstallResult(sessionId, status, message)
                }
            }
        }
    }
}
