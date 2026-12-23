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
 * Manifest-declared and not exported. A pending user action is forwarded as a
 * system confirmation activity; every other status reaches [UpdateManager].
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
                    val opened = runCatching {
                        if (confirmation == null) error("No confirmation intent")
                        confirmation.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        context.startActivity(confirmation)
                    }
                    if (opened.isFailure) {
                        val failureMessage = "Install confirmation could not be opened"
                        runCatching {
                            SrsApplication.instance.debugLog.logError(
                                "update install confirmation failed",
                                opened.exceptionOrNull(),
                            )
                        }
                        runCatching {
                            SrsApplication.instance.updates.onInstallResult(
                                sessionId,
                                PackageInstaller.STATUS_FAILURE,
                                failureMessage,
                            )
                        }
                    }
                }
                else -> {
                    SrsApplication.instance.updates.onInstallResult(sessionId, status, message)
                }
            }
        }
    }
}
