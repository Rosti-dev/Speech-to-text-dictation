package com.srs.android.update

import android.content.Context
import android.content.SharedPreferences
import com.srs.android.data.UpdateStatePolicy.UpdateStartupRecord

/**
 * Synchronous SharedPreferences store for the updater v2 crash-safe state.
 *
 * Every write commits synchronously: the process can be killed at any moment
 * during a PackageInstaller self-update, so pending records and ready APK
 * metadata must already be on disk before the installer is committed.
 */
class UpdateStore(context: Context) {

    data class ReadyRecord(
        val targetVersionCode: Long,
        val targetName: String,
        val tag: String,
        val assetName: String,
        val repo: String,
        val apkPath: String,
        val apkSha256: String,
        val expectedSha: String?,
        val size: Long,
        val downloadedAtMs: Long,
        /** "" | "ready" | "cancelled" | "awaiting_user" */
        val state: String,
    )

    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(FILE_NAME, Context.MODE_PRIVATE)

    @Synchronized
    fun readStartupRecord(): UpdateStartupRecord = UpdateStartupRecord(
        baselineVersionCode = prefs.getLong(KEY_BASELINE_VC, 0L),
        pendingFromVc = prefs.getLong(KEY_PENDING_FROM_VC, 0L),
        pendingTargetVc = prefs.getLong(KEY_PENDING_TARGET_VC, 0L),
        pendingTargetName = prefs.getString(KEY_PENDING_TARGET_NAME, "").orEmpty(),
        pendingAtMs = prefs.getLong(KEY_PENDING_AT_MS, 0L),
        pendingState = prefs.getString(KEY_PENDING_STATE, "").orEmpty(),
        blockedVersion = prefs.getLong(KEY_BLOCKED_VC, 0L),
        noticeFromVc = prefs.getLong(KEY_NOTICE_FROM_VC, 0L),
        noticeToVc = prefs.getLong(KEY_NOTICE_TO_VC, 0L),
        noticeName = prefs.getString(KEY_NOTICE_NAME, "").orEmpty(),
    )

    @Synchronized
    fun writeStartupRecord(record: UpdateStartupRecord) {
        prefs.edit()
            .putLong(KEY_BASELINE_VC, record.baselineVersionCode)
            .putLong(KEY_PENDING_FROM_VC, record.pendingFromVc)
            .putLong(KEY_PENDING_TARGET_VC, record.pendingTargetVc)
            .putString(KEY_PENDING_TARGET_NAME, record.pendingTargetName)
            .putLong(KEY_PENDING_AT_MS, record.pendingAtMs)
            .putString(KEY_PENDING_STATE, record.pendingState)
            .putLong(KEY_BLOCKED_VC, record.blockedVersion)
            .putLong(KEY_NOTICE_FROM_VC, record.noticeFromVc)
            .putLong(KEY_NOTICE_TO_VC, record.noticeToVc)
            .putString(KEY_NOTICE_NAME, record.noticeName)
            .commit()
    }

    @Synchronized
    fun readReady(): ReadyRecord? {
        val state = prefs.getString(KEY_READY_STATE, "").orEmpty()
        val targetVc = prefs.getLong(KEY_READY_TARGET_VC, 0L)
        if (state.isBlank() || targetVc <= 0L) return null
        val expectedRaw = prefs.getString(KEY_READY_EXPECTED_SHA, "").orEmpty()
        return ReadyRecord(
            targetVersionCode = targetVc,
            targetName = prefs.getString(KEY_READY_TARGET_NAME, "").orEmpty(),
            tag = prefs.getString(KEY_READY_TAG, "").orEmpty(),
            assetName = prefs.getString(KEY_READY_ASSET_NAME, "").orEmpty(),
            repo = prefs.getString(KEY_READY_REPO, "").orEmpty(),
            apkPath = prefs.getString(KEY_READY_APK_PATH, "").orEmpty(),
            apkSha256 = prefs.getString(KEY_READY_APK_SHA256, "").orEmpty(),
            expectedSha = expectedRaw.takeIf { it.isNotBlank() },
            size = prefs.getLong(KEY_READY_SIZE, 0L),
            downloadedAtMs = prefs.getLong(KEY_READY_DOWNLOADED_AT_MS, 0L),
            state = state,
        )
    }

    @Synchronized
    fun writeReady(ready: ReadyRecord) {
        prefs.edit()
            .putLong(KEY_READY_TARGET_VC, ready.targetVersionCode)
            .putString(KEY_READY_TARGET_NAME, ready.targetName)
            .putString(KEY_READY_TAG, ready.tag)
            .putString(KEY_READY_ASSET_NAME, ready.assetName)
            .putString(KEY_READY_REPO, ready.repo)
            .putString(KEY_READY_APK_PATH, ready.apkPath)
            .putString(KEY_READY_APK_SHA256, ready.apkSha256)
            .putString(KEY_READY_EXPECTED_SHA, ready.expectedSha.orEmpty())
            .putLong(KEY_READY_SIZE, ready.size)
            .putLong(KEY_READY_DOWNLOADED_AT_MS, ready.downloadedAtMs)
            .putString(KEY_READY_STATE, ready.state)
            .commit()
    }

    @Synchronized
    fun clearReady() {
        prefs.edit()
            .remove(KEY_READY_TARGET_VC)
            .remove(KEY_READY_TARGET_NAME)
            .remove(KEY_READY_TAG)
            .remove(KEY_READY_ASSET_NAME)
            .remove(KEY_READY_REPO)
            .remove(KEY_READY_APK_PATH)
            .remove(KEY_READY_APK_SHA256)
            .remove(KEY_READY_EXPECTED_SHA)
            .remove(KEY_READY_SIZE)
            .remove(KEY_READY_DOWNLOADED_AT_MS)
            .putString(KEY_READY_STATE, "")
            .putInt(KEY_WAKE_COUNT, 0)
            .commit()
    }

    @Synchronized
    fun setReadyState(state: String) {
        prefs.edit().putString(KEY_READY_STATE, state).commit()
    }

    @Synchronized
    fun setPendingState(state: String) {
        prefs.edit().putString(KEY_PENDING_STATE, state).commit()
    }

    /** Clear all pending-install fields (including session id) in one commit. */
    @Synchronized
    fun clearPending() {
        prefs.edit()
            .putLong(KEY_PENDING_FROM_VC, 0L)
            .putLong(KEY_PENDING_TARGET_VC, 0L)
            .putString(KEY_PENDING_TARGET_NAME, "")
            .putLong(KEY_PENDING_AT_MS, 0L)
            .putString(KEY_PENDING_STATE, "")
            .putInt(KEY_PENDING_SESSION_ID, 0)
            .commit()
    }

    var pendingSessionId: Int
        get() = synchronized(this) { prefs.getInt(KEY_PENDING_SESSION_ID, 0) }
        set(value) {
            synchronized(this) { prefs.edit().putInt(KEY_PENDING_SESSION_ID, value).commit() }
        }

    var blockedVersion: Long
        get() = synchronized(this) { prefs.getLong(KEY_BLOCKED_VC, 0L) }
        set(value) {
            synchronized(this) { prefs.edit().putLong(KEY_BLOCKED_VC, value).commit() }
        }

    var notifiedVersion: Long
        get() = synchronized(this) { prefs.getLong(KEY_NOTIFIED_VC, 0L) }
        set(value) {
            synchronized(this) { prefs.edit().putLong(KEY_NOTIFIED_VC, value).commit() }
        }

    /** Exponential backoff counter for the auto-install wake job. */
    var wakeCount: Int
        get() = synchronized(this) { prefs.getInt(KEY_WAKE_COUNT, 0) }
        set(value) {
            synchronized(this) { prefs.edit().putInt(KEY_WAKE_COUNT, value).commit() }
        }

    fun resetWakeCount() {
        wakeCount = 0
    }

    var lastInstalled: Pair<Long, Long>
        get() = synchronized(this) {
            prefs.getLong(KEY_LAST_INSTALLED_VC, 0L) to
                prefs.getLong(KEY_LAST_INSTALLED_AT_MS, 0L)
        }
        set(value) {
            synchronized(this) {
                prefs.edit()
                    .putLong(KEY_LAST_INSTALLED_VC, value.first)
                    .putLong(KEY_LAST_INSTALLED_AT_MS, value.second)
                    .commit()
            }
        }

    companion object {
        private const val FILE_NAME = "srs_update_state"

        private const val KEY_BASELINE_VC = "baseline_vc"
        private const val KEY_PENDING_FROM_VC = "pending_from_vc"
        private const val KEY_PENDING_TARGET_VC = "pending_target_vc"
        private const val KEY_PENDING_TARGET_NAME = "pending_target_name"
        private const val KEY_PENDING_AT_MS = "pending_at_ms"
        private const val KEY_PENDING_STATE = "pending_state"
        private const val KEY_PENDING_SESSION_ID = "pending_session_id"
        private const val KEY_BLOCKED_VC = "blocked_vc"
        private const val KEY_NOTICE_FROM_VC = "notice_from_vc"
        private const val KEY_NOTICE_TO_VC = "notice_to_vc"
        private const val KEY_NOTICE_NAME = "notice_name"
        private const val KEY_READY_TARGET_VC = "ready_target_vc"
        private const val KEY_READY_TARGET_NAME = "ready_target_name"
        private const val KEY_READY_TAG = "ready_tag"
        private const val KEY_READY_ASSET_NAME = "ready_asset_name"
        private const val KEY_READY_REPO = "ready_repo"
        private const val KEY_READY_APK_PATH = "ready_apk_path"
        private const val KEY_READY_APK_SHA256 = "ready_apk_sha256"
        private const val KEY_READY_EXPECTED_SHA = "ready_expected_sha"
        private const val KEY_READY_SIZE = "ready_size"
        private const val KEY_READY_DOWNLOADED_AT_MS = "ready_downloaded_at_ms"
        private const val KEY_READY_STATE = "ready_state"
        private const val KEY_NOTIFIED_VC = "notified_vc"
        private const val KEY_LAST_INSTALLED_VC = "last_installed_vc"
        private const val KEY_LAST_INSTALLED_AT_MS = "last_installed_at_ms"
        private const val KEY_WAKE_COUNT = "wake_count"
    }
}
