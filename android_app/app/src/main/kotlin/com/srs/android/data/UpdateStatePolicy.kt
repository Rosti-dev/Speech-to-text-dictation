package com.srs.android.data

import com.srs.android.BuildConfig

/**
 * Pure-JVM startup reconciliation for the updater v2 state machine.
 *
 * The app process is killed during a self-update install, so the update flow
 * leaves a small synchronous record behind (pending install, install result
 * notice, baseline version) that is reconciled on the next launch to decide
 * which user-facing effects to show and which stale state to clean up.
 */
object UpdateStatePolicy {

    /**
     * @param pendingState "" | "committed" | "awaiting_user"
     */
    data class UpdateStartupRecord(
        val baselineVersionCode: Long = 0,
        val pendingFromVc: Long = 0,
        val pendingTargetVc: Long = 0,
        val pendingTargetName: String = "",
        val pendingAtMs: Long = 0,
        val pendingState: String = "",
        val blockedVersion: Long = 0,
        val noticeFromVc: Long = 0,
        val noticeToVc: Long = 0,
        val noticeName: String = "",
    )

    sealed interface UpdateStartupEffect {
        data class Updated(val fromVc: Long, val toVc: Long, val name: String) : UpdateStartupEffect
        data class NotInstalled(val targetName: String, val targetVc: Long) : UpdateStartupEffect
    }

    data class UpdateStartupResult(
        val record: UpdateStartupRecord,
        val effects: List<UpdateStartupEffect>,
    )

    /** User-facing version label: "<versionName> (<versionCode>)", e.g. "1.0 (7)". */
    fun versionLabel(versionCode: Long): String =
        "${BuildConfig.VERSION_NAME} ($versionCode)"

    /**
     * Human build label for a ReadyRecord. Old records stored the release tag
     * (or nothing) in targetName; fall back to the version label then.
     */
    fun readyLabel(targetName: String, tag: String, versionCode: Long): String =
        if (targetName.isBlank() || targetName == tag) versionLabel(versionCode) else targetName

    /** A committed install still absent after 2 h is treated as not installed. */
    const val PENDING_STALE_MS = 2L * 60 * 60 * 1000
    /** An awaiting-user confirmation expires after 7 days. */
    const val AWAITING_USER_EXPIRE_MS = 7L * 24 * 60 * 60 * 1000

    fun reconcileStartup(
        state: UpdateStartupRecord,
        currentVc: Long,
        currentName: String,
        nowMs: Long,
    ): UpdateStartupResult {
        var record = state
        val effects = ArrayList<UpdateStartupEffect>(2)

        val pendingUpdated = record.pendingTargetVc in 1..currentVc
        val noticeUpdated = record.noticeToVc in 1..currentVc

        when {
            // 1. Pending install target is now installed (including a manual
            //    install that jumped past it or a receiver-missed broadcast).
            pendingUpdated -> {
                val from = when {
                    record.pendingFromVc > 0L -> record.pendingFromVc
                    noticeUpdated -> record.noticeFromVc
                    else -> record.baselineVersionCode
                }
                effects.add(UpdateStartupEffect.Updated(from, currentVc, currentName))
                record = record.copy(
                    baselineVersionCode = currentVc,
                    pendingFromVc = 0,
                    pendingTargetVc = 0,
                    pendingTargetName = "",
                    pendingAtMs = 0,
                    pendingState = "",
                    blockedVersion = 0,
                    noticeFromVc = 0,
                    noticeToVc = 0,
                    noticeName = "",
                )
            }
            // 2. ACTION_MY_PACKAGE_REPLACED recorded the new version.
            noticeUpdated -> {
                val from = if (record.noticeFromVc > 0L) {
                    record.noticeFromVc
                } else {
                    record.baselineVersionCode
                }
                effects.add(UpdateStartupEffect.Updated(from, currentVc, currentName))
                record = record.copy(
                    baselineVersionCode = currentVc,
                    noticeFromVc = 0,
                    noticeToVc = 0,
                    noticeName = "",
                )
            }
            // 3. Baseline is behind the running version (first run after an
            //    upgrade, or a crash before the baseline was recorded).
            record.baselineVersionCode in 1 until currentVc -> {
                effects.add(
                    UpdateStartupEffect.Updated(record.baselineVersionCode, currentVc, currentName)
                )
                record = record.copy(baselineVersionCode = currentVc)
            }
            // 4. First launch or baseline ahead of the running version.
            else -> {
                record = record.copy(baselineVersionCode = currentVc)
            }
        }

        // 5. Pending install target is still ahead of the running version.
        if (!pendingUpdated && record.pendingTargetVc > currentVc) {
            val age = nowMs - record.pendingAtMs
            val stale = when (record.pendingState) {
                "awaiting_user" -> age > AWAITING_USER_EXPIRE_MS
                else -> age > PENDING_STALE_MS
            }
            if (stale) {
                val targetVc = record.pendingTargetVc
                val targetName = record.pendingTargetName
                effects.add(UpdateStartupEffect.NotInstalled(targetName, targetVc))
                record = record.copy(
                    pendingFromVc = 0,
                    pendingTargetVc = 0,
                    pendingTargetName = "",
                    pendingAtMs = 0,
                    pendingState = "",
                    blockedVersion = targetVc,
                )
            }
        }

        // 6. A block on a version we already passed is stale.
        if (record.blockedVersion in 1..currentVc) {
            record = record.copy(blockedVersion = 0)
        }

        return UpdateStartupResult(record, effects)
    }
}
