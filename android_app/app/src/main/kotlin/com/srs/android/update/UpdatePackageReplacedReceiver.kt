package com.srs.android.update

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import com.srs.android.BuildConfig
import com.srs.android.SrsApplication
import com.srs.android.data.UpdateStatePolicy
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch

/**
 * Receives ACTION_MY_PACKAGE_REPLACED after VoxNote updates itself (or is
 * updated manually). Records the update notice for the next launch, clears
 * the pending/ready state and schedules the daily check.
 */
class UpdatePackageReplacedReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_MY_PACKAGE_REPLACED) return
        val pending = goAsync()
        CoroutineScope(Dispatchers.IO).launch {
            try {
                runCatching {
                    val app = SrsApplication.instance
                    val store = UpdateStore(context)
                    val current = store.readStartupRecord()
                    val from = if (current.pendingFromVc > 0L) {
                        current.pendingFromVc
                    } else {
                        current.baselineVersionCode
                    }
                    store.writeStartupRecord(
                        current.copy(
                            baselineVersionCode = BuildConfig.VERSION_CODE.toLong(),
                            pendingFromVc = 0,
                            pendingTargetVc = 0,
                            pendingTargetName = "",
                            pendingAtMs = 0,
                            pendingState = "",
                            blockedVersion = 0,
                            noticeFromVc = from,
                            noticeToVc = BuildConfig.VERSION_CODE.toLong(),
                            noticeName = BuildConfig.VERSION_NAME,
                        )
                    )
                    store.pendingSessionId = 0
                    store.clearReady()
                    store.resetWakeCount()
                    // The update was applied: Settings must show "Up to date"
                    // instead of the stale "Update available" summary.
                    runCatching {
                        app.settings.setUpdateLastCheckOutcome(
                            "uptodate",
                            BuildConfig.VERSION_NAME,
                        )
                        app.settings.clearUpdateAvailableInfo()
                    }
                    app.updates.reschedulePeriodicFromStoredSetting()
                    UpdateNotifier.showUpdated(
                        context,
                        UpdateStatePolicy.versionLabel(BuildConfig.VERSION_CODE.toLong()),
                    )
                    runCatching {
                        app.debugLog.log(
                            com.srs.android.data.DebugLog.Tag.APP,
                            "package replaced",
                            "vc=${BuildConfig.VERSION_CODE} from=$from",
                        )
                    }
                }
            } finally {
                pending.finish()
            }
        }
    }
}
