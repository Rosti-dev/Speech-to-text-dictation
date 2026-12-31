package com.srs.android.data

import com.srs.android.data.UpdateStatePolicy.UpdateStartupEffect
import com.srs.android.data.UpdateStatePolicy.UpdateStartupRecord
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class UpdateStatePolicyTest {
    private val hour = 60L * 60 * 1000
    private val day = 24L * hour
    private val now = 1_800_000_000_000L

    // --- UpdatePolicy additions -------------------------------------------

    @Test
    fun autoCheckDueRespectsIntervalAndBackoff() {
        val interval = UpdatePolicy.AUTO_CHECK_INTERVAL_MS
        assertEquals(24L * 60 * 60 * 1000, interval)
        // Never checked, no backoff: due.
        assertTrue(UpdatePolicy.autoCheckDue(0L, 0L, 1_000L))
        // Backoff in the future blocks even a never-checked state.
        assertFalse(UpdatePolicy.autoCheckDue(0L, 2_000L, 1_000L))
        assertTrue(UpdatePolicy.autoCheckDue(0L, 1_000L, 1_000L))
        // Checked within the interval: not due.
        assertFalse(UpdatePolicy.autoCheckDue(1_000L, 0L, 1_000L + interval - 1))
        // Exactly one interval: due.
        assertTrue(UpdatePolicy.autoCheckDue(1_000L, 0L, 1_000L + interval))
        // Interval passed but a rate-limit backoff still holds.
        val backoffAt = 1_000L + interval + 1L
        assertFalse(UpdatePolicy.autoCheckDue(1_000L, backoffAt, 1_000L + interval))
        assertTrue(UpdatePolicy.autoCheckDue(1_000L, backoffAt, backoffAt))
        // Negative lastCheckAt behaves like "never checked".
        assertTrue(UpdatePolicy.autoCheckDue(-5L, 0L, 1_000L))
    }

    @Test
    fun autoCheckDueHonorsCustomMinInterval() {
        val interval = UpdatePolicy.AUTO_CHECK_INTERVAL_MS
        val periodic = interval - 60L * 60 * 1000
        // 23h55m since last check: not due with default 24h, due with 23h.
        val almost = 1_000L + interval - 5L * 60 * 1000
        assertFalse(UpdatePolicy.autoCheckDue(1_000L, 0L, almost))
        assertTrue(UpdatePolicy.autoCheckDue(1_000L, 0L, almost, minIntervalMs = periodic))
        // Backoff still applies regardless of the interval.
        val backoffAt = almost + 1L
        assertFalse(
            UpdatePolicy.autoCheckDue(
                1_000L,
                backoffAt,
                almost,
                minIntervalMs = periodic,
            )
        )
        // Never checked is still due.
        assertTrue(UpdatePolicy.autoCheckDue(0L, 0L, 1L, minIntervalMs = periodic))
    }

    @Test
    fun canInstallNowRequiresEverySignalFalse() {
        assertTrue(
            UpdatePolicy.canInstallNow(
                recording = false,
                meetingActive = false,
                meetingFinishing = false,
                callActive = false,
                imeVisible = false,
                bubbleRecording = false,
                anchorClaimed = false,
            )
        )
        assertFalse(UpdatePolicy.canInstallNow(true, false, false, false, false, false, false))
        assertFalse(UpdatePolicy.canInstallNow(false, true, false, false, false, false, false))
        assertFalse(UpdatePolicy.canInstallNow(false, false, true, false, false, false, false))
        assertFalse(UpdatePolicy.canInstallNow(false, false, false, true, false, false, false))
        assertFalse(UpdatePolicy.canInstallNow(false, false, false, false, true, false, false))
        assertFalse(UpdatePolicy.canInstallNow(false, false, false, false, false, true, false))
        assertFalse(UpdatePolicy.canInstallNow(false, false, false, false, false, false, true))
        assertFalse(UpdatePolicy.canInstallNow(true, true, true, true, true, true, true))
    }

    @Test
    fun autoInstallActionCoversAllBranches() {
        // Not ready.
        assertEquals(
            UpdatePolicy.AutoInstallAction.NONE,
            UpdatePolicy.autoInstallAction(
                ready = false, autoInstall = true, blocked = false,
                safeNow = true, appVisible = false,
            )
        )
        // Auto-install off.
        assertEquals(
            UpdatePolicy.AutoInstallAction.NONE,
            UpdatePolicy.autoInstallAction(
                ready = true, autoInstall = false, blocked = false,
                safeNow = true, appVisible = false,
            )
        )
        // Blocked target.
        assertEquals(
            UpdatePolicy.AutoInstallAction.NONE,
            UpdatePolicy.autoInstallAction(
                ready = true, autoInstall = true, blocked = true,
                safeNow = true, appVisible = false,
            )
        )
        // Safe and in background: install.
        assertEquals(
            UpdatePolicy.AutoInstallAction.INSTALL,
            UpdatePolicy.autoInstallAction(
                ready = true, autoInstall = true, blocked = false,
                safeNow = true, appVisible = false,
            )
        )
        // Safe but visible: wait for background.
        assertEquals(
            UpdatePolicy.AutoInstallAction.WAIT,
            UpdatePolicy.autoInstallAction(
                ready = true, autoInstall = true, blocked = false,
                safeNow = true, appVisible = true,
            )
        )
        // Busy while background: wait.
        assertEquals(
            UpdatePolicy.AutoInstallAction.WAIT,
            UpdatePolicy.autoInstallAction(
                ready = true, autoInstall = true, blocked = false,
                safeNow = false, appVisible = false,
            )
        )
        // Busy while visible: wait.
        assertEquals(
            UpdatePolicy.AutoInstallAction.WAIT,
            UpdatePolicy.autoInstallAction(
                ready = true, autoInstall = true, blocked = false,
                safeNow = false, appVisible = true,
            )
        )
    }

    @Test
    fun shouldNotifyReadyOncePerTargetVersion() {
        assertFalse(UpdatePolicy.shouldNotifyReady(0L, 0L))
        assertFalse(UpdatePolicy.shouldNotifyReady(-1L, 0L))
        assertFalse(UpdatePolicy.shouldNotifyReady(0L, 5L))
        assertTrue(UpdatePolicy.shouldNotifyReady(5L, 0L))
        assertTrue(UpdatePolicy.shouldNotifyReady(5L, 4L))
        assertTrue(UpdatePolicy.shouldNotifyReady(5L, 6L))
        assertFalse(UpdatePolicy.shouldNotifyReady(5L, 5L))
    }

    // --- reconcileStartup --------------------------------------------------

    private fun hasUpdated(
        effects: List<UpdateStartupEffect>,
        from: Long,
        to: Long,
        name: String = "1.0",
    ) = effects.any {
        it is UpdateStartupEffect.Updated &&
            it.fromVc == from && it.toVc == to && it.name == name
    }

    private fun notInstalled(
        effects: List<UpdateStartupEffect>,
        name: String,
        vc: Long,
    ) = effects.any {
        it is UpdateStartupEffect.NotInstalled &&
            it.targetName == name && it.targetVc == vc
    }

    @Test
    fun firstLaunchSetsBaselineWithoutEffect() {
        val result = UpdateStatePolicy.reconcileStartup(
            UpdateStartupRecord(),
            currentVc = 6L,
            currentName = "1.0",
            nowMs = now,
        )
        assertTrue(result.effects.isEmpty())
        assertEquals(6L, result.record.baselineVersionCode)
        // Second run with the same version stays silent.
        val second = UpdateStatePolicy.reconcileStartup(
            result.record,
            currentVc = 6L,
            currentName = "1.0",
            nowMs = now,
        )
        assertTrue(second.effects.isEmpty())
        assertEquals(6L, second.record.baselineVersionCode)
    }

    @Test
    fun baselineJumpEmitsOneUpdatedThenSilent() {
        val result = UpdateStatePolicy.reconcileStartup(
            UpdateStartupRecord(baselineVersionCode = 5L),
            currentVc = 6L,
            currentName = "1.0",
            nowMs = now,
        )
        assertEquals(1, result.effects.size)
        assertTrue(hasUpdated(result.effects, 5L, 6L))
        assertEquals(6L, result.record.baselineVersionCode)

        val second = UpdateStatePolicy.reconcileStartup(
            result.record,
            currentVc = 6L,
            currentName = "1.0",
            nowMs = now,
        )
        assertTrue(second.effects.isEmpty())
        assertEquals(6L, second.record.baselineVersionCode)
    }

    @Test
    fun receiverNoticeIsConsumedOnce() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 5L,
            noticeFromVc = 5L,
            noticeToVc = 6L,
            noticeName = "1.0",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertEquals(1, result.effects.size)
        assertTrue(hasUpdated(result.effects, 5L, 6L))
        assertEquals(6L, result.record.baselineVersionCode)
        assertEquals(0L, result.record.noticeFromVc)
        assertEquals(0L, result.record.noticeToVc)
        assertEquals("", result.record.noticeName)

        val second = UpdateStatePolicy.reconcileStartup(result.record, 6L, "1.0", now)
        assertTrue(second.effects.isEmpty())
    }

    @Test
    fun receiverNoticeWithoutFromUsesBaseline() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 4L,
            noticeToVc = 5L,
            noticeName = "1.0",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 5L, "1.0", now)
        assertTrue(hasUpdated(result.effects, 4L, 5L))
    }

    @Test
    fun pendingTargetEqualToCurrentEmitsUpdatedAndClears() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 5L,
            pendingFromVc = 5L,
            pendingTargetVc = 6L,
            pendingTargetName = "v1.0.1",
            pendingAtMs = now - 60_000L,
            pendingState = "committed",
            blockedVersion = 6L,
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertEquals(1, result.effects.size)
        assertTrue(hasUpdated(result.effects, 5L, 6L))
        val rec = result.record
        assertEquals(6L, rec.baselineVersionCode)
        assertEquals(0L, rec.pendingFromVc)
        assertEquals(0L, rec.pendingTargetVc)
        assertEquals("", rec.pendingTargetName)
        assertEquals(0L, rec.pendingAtMs)
        assertEquals("", rec.pendingState)
        assertEquals(0L, rec.blockedVersion)
    }

    @Test
    fun pendingTargetBelowCurrentManualJumpEmitsUpdated() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 5L,
            pendingFromVc = 5L,
            pendingTargetVc = 6L,
            pendingTargetName = "v1.0.1",
            pendingAtMs = now - 60_000L,
            pendingState = "committed",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 8L, "1.0", now)
        assertEquals(1, result.effects.size)
        assertTrue(hasUpdated(result.effects, 5L, 8L))
        assertEquals(8L, result.record.baselineVersionCode)
        assertEquals(0L, result.record.pendingTargetVc)
    }

    @Test
    fun pendingFromZeroWithoutNoticeFallsBackToBaseline() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 5L,
            pendingTargetVc = 6L,
            pendingTargetName = "v1.0.1",
            pendingState = "committed",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertTrue(hasUpdated(result.effects, 5L, 6L))
    }

    @Test
    fun pendingFromZeroWithReceiverNoticeUsesNoticeFrom() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 4L,
            pendingTargetVc = 6L,
            pendingTargetName = "v1.0.1",
            pendingState = "committed",
            noticeFromVc = 4L,
            noticeToVc = 5L,
            noticeName = "1.0",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertEquals(1, result.effects.size)
        assertTrue(hasUpdated(result.effects, 4L, 6L))
        // Both pending and notice fields are cleared.
        assertEquals(0L, result.record.noticeToVc)
        assertEquals(0L, result.record.pendingTargetVc)
    }

    @Test
    fun freshCommittedPendingAboveCurrentIsKept() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 6L,
            pendingFromVc = 6L,
            pendingTargetVc = 7L,
            pendingTargetName = "v1.0.2",
            pendingAtMs = now - 60_000L,
            pendingState = "committed",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertTrue(result.effects.isEmpty())
        assertEquals(7L, result.record.pendingTargetVc)
        assertEquals("committed", result.record.pendingState)
        assertEquals(6L, result.record.pendingFromVc)
        assertEquals(0L, result.record.blockedVersion)
    }

    @Test
    fun staleCommittedPendingEmitsNotInstalledAndBlocks() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 6L,
            pendingFromVc = 6L,
            pendingTargetVc = 7L,
            pendingTargetName = "v1.0.2",
            pendingAtMs = now - UpdateStatePolicy.PENDING_STALE_MS - 1L,
            pendingState = "committed",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertEquals(1, result.effects.size)
        assertTrue(notInstalled(result.effects, "v1.0.2", 7L))
        assertEquals(0L, result.record.pendingTargetVc)
        assertEquals("", result.record.pendingState)
        assertEquals(7L, result.record.blockedVersion)
    }

    @Test
    fun committedPendingAtExactStaleBoundaryIsKept() {
        val state = UpdateStartupRecord(
            pendingTargetVc = 7L,
            pendingTargetName = "v1.0.2",
            pendingAtMs = now - UpdateStatePolicy.PENDING_STALE_MS,
            pendingState = "committed",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertTrue(result.effects.isEmpty())
        assertEquals(7L, result.record.pendingTargetVc)
    }

    @Test
    fun freshAwaitingUserIsKept() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 6L,
            pendingFromVc = 6L,
            pendingTargetVc = 7L,
            pendingTargetName = "v1.0.2",
            pendingAtMs = now - UpdateStatePolicy.AWAITING_USER_EXPIRE_MS + 1L,
            pendingState = "awaiting_user",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertTrue(result.effects.isEmpty())
        assertEquals("awaiting_user", result.record.pendingState)
        assertEquals(7L, result.record.pendingTargetVc)
    }

    @Test
    fun expiredAwaitingUserEmitsNotInstalledAndClears() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 6L,
            pendingFromVc = 6L,
            pendingTargetVc = 7L,
            pendingTargetName = "v1.0.2",
            pendingAtMs = now - UpdateStatePolicy.AWAITING_USER_EXPIRE_MS - 1L,
            pendingState = "awaiting_user",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertEquals(1, result.effects.size)
        assertTrue(notInstalled(result.effects, "v1.0.2", 7L))
        assertEquals(0L, result.record.pendingTargetVc)
        assertEquals("", result.record.pendingState)
        assertEquals(0L, result.record.pendingFromVc)
        assertEquals(7L, result.record.blockedVersion)
    }

    @Test
    fun awaitingUserNotExpiredByTwoHourPendingLimit() {
        val state = UpdateStartupRecord(
            pendingTargetVc = 7L,
            pendingTargetName = "v1.0.2",
            pendingAtMs = now - UpdateStatePolicy.PENDING_STALE_MS - 1L,
            pendingState = "awaiting_user",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertTrue(result.effects.isEmpty())
        assertEquals(7L, result.record.pendingTargetVc)
    }

    @Test
    fun freshCancelledPendingIsLeftAlone() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 6L,
            pendingFromVc = 6L,
            pendingTargetVc = 7L,
            pendingTargetName = "v1.0.2",
            pendingAtMs = now - 60_000L,
            pendingState = "cancelled",
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertTrue(result.effects.isEmpty())
        assertEquals(7L, result.record.pendingTargetVc)
        assertEquals("cancelled", result.record.pendingState)
        assertEquals(0L, result.record.blockedVersion)
    }

    @Test
    fun staleNonStandardPendingStatesExpireAfterPendingStaleMs() {
        // Empty state (e.g. interrupted before commit state was recorded).
        val emptyState = UpdateStartupRecord(
            baselineVersionCode = 6L,
            pendingFromVc = 6L,
            pendingTargetVc = 7L,
            pendingTargetName = "v1.0.2",
            pendingAtMs = now - UpdateStatePolicy.PENDING_STALE_MS - 1L,
            pendingState = "",
        )
        val emptyResult = UpdateStatePolicy.reconcileStartup(emptyState, 6L, "1.0", now)
        assertEquals(1, emptyResult.effects.size)
        assertTrue(notInstalled(emptyResult.effects, "v1.0.2", 7L))
        assertEquals(0L, emptyResult.record.pendingTargetVc)
        assertEquals("", emptyResult.record.pendingState)
        assertEquals(0L, emptyResult.record.pendingFromVc)
        assertEquals(7L, emptyResult.record.blockedVersion)

        // Cancelled pending still ahead of the running app is stale too.
        val cancelled = UpdateStartupRecord(
            baselineVersionCode = 6L,
            pendingFromVc = 6L,
            pendingTargetVc = 7L,
            pendingTargetName = "v1.0.2",
            pendingAtMs = now - day * 30,
            pendingState = "cancelled",
        )
        val cancelledResult = UpdateStatePolicy.reconcileStartup(cancelled, 6L, "1.0", now)
        assertEquals(1, cancelledResult.effects.size)
        assertTrue(notInstalled(cancelledResult.effects, "v1.0.2", 7L))
        assertEquals(0L, cancelledResult.record.pendingTargetVc)
        assertEquals("", cancelledResult.record.pendingState)
        assertEquals(7L, cancelledResult.record.blockedVersion)

        // Fresh empty state is kept before the stale window elapses.
        val freshEmpty = emptyState.copy(pendingAtMs = now - 60_000L)
        val freshResult = UpdateStatePolicy.reconcileStartup(freshEmpty, 6L, "1.0", now)
        assertTrue(freshResult.effects.isEmpty())
        assertEquals(7L, freshResult.record.pendingTargetVc)
    }

    @Test
    fun blockedVersionClearedOncePassed() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 6L,
            blockedVersion = 6L,
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertTrue(result.effects.isEmpty())
        assertEquals(0L, result.record.blockedVersion)

        val lower = UpdateStartupRecord(baselineVersionCode = 6L, blockedVersion = 5L)
        assertEquals(
            0L,
            UpdateStatePolicy.reconcileStartup(lower, 6L, "1.0", now).record.blockedVersion,
        )
    }

    @Test
    fun blockedVersionAheadOfCurrentIsKept() {
        val state = UpdateStartupRecord(
            baselineVersionCode = 6L,
            blockedVersion = 7L,
        )
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertTrue(result.effects.isEmpty())
        assertEquals(7L, result.record.blockedVersion)
    }

    @Test
    fun baselineAheadOfCurrentIsClamped() {
        val state = UpdateStartupRecord(baselineVersionCode = 9L)
        val result = UpdateStatePolicy.reconcileStartup(state, 6L, "1.0", now)
        assertTrue(result.effects.isEmpty())
        assertEquals(6L, result.record.baselineVersionCode)
    }

    @Test
    fun readyLabelFallsBackForBlankOrTagNames() {
        assertEquals(UpdateStatePolicy.versionLabel(12L), UpdateStatePolicy.readyLabel("", "v1.3", 12L))
        assertEquals(UpdateStatePolicy.versionLabel(12L), UpdateStatePolicy.readyLabel("v1.3", "v1.3", 12L))
        assertEquals("1.3 (12)", UpdateStatePolicy.readyLabel("1.3 (12)", "v1.3", 12L))
    }
}
