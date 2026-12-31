package com.srs.android.data

import java.util.UUID
import org.junit.Assert.*
import org.junit.Test

/** Pure JVM: no microphone, server, Android Context or GPU involved. */
class PendingSweepPolicyTest {
    private val route = JobTarget(
        hostIdentity = "paired-host",
        host = "127.0.0.1",
        port = 9000,
        destination = "phone",
        textFilters = false,
        routeAliases = listOf("localhost"),
    )

    private fun job(
        target: JobTarget = route.copy(destination = "phone"),
        state: String = "pending",
        response: AsrResponse? = null,
        automaticRetry: Boolean = true,
        nextAttemptAtMs: Long = 0,
        source: String? = PendingStore.SOURCE_RECORDING,
        format: String = "ogg",
    ): AudioJob {
        val id = UUID.randomUUID().toString()
        return AudioJob(
            requestId = id,
            createdAtMs = 0,
            audioName = "job_$id.$format",
            displayName = "fixture",
            format = format,
            target = target,
            state = state,
            response = response,
            automaticRetry = automaticRetry,
            nextAttemptAtMs = nextAttemptAtMs,
            source = source,
        )
    }

    @Test fun storedResponseIsAlwaysEligibleAndDue() {
        val stored = job(
            target = route.copy(hostIdentity = "different", destination = "host"),
            state = "succeeded",
            response = AsrResponse("saved"),
            automaticRetry = false,
            nextAttemptAtMs = Long.MAX_VALUE,
        )
        assertTrue(PendingSweepPolicy.isEligible(stored, route, hostOutputAllowed = false, includeLong = false))
        assertTrue(PendingSweepPolicy.isDue(stored, now = 0L))
        assertTrue(PendingSweepPolicy.isDue(stored, now = 1_000L))
        assertTrue(PendingSweepPolicy.shouldAttempt(stored, route, hostOutputAllowed = false,
            paired = true, includeLong = false, now = 0L))
        // A stored response only needs local persistence: pairing is irrelevant.
        assertTrue(PendingSweepPolicy.shouldAttempt(stored, route, hostOutputAllowed = false,
            paired = false, includeLong = false, now = 0L))
    }

    @Test fun automaticRetryFalseIsNeverEligible() {
        val manual = job(automaticRetry = false)
        assertFalse(PendingSweepPolicy.isEligible(manual, route, hostOutputAllowed = true, includeLong = true))
        assertFalse(PendingSweepPolicy.shouldAttempt(manual, route, hostOutputAllowed = true,
            paired = true, includeLong = true, now = 100_000L))
    }

    @Test fun notYetDueRespectsNextAttemptAt() {
        val waiting = job(nextAttemptAtMs = 5_000L)
        assertFalse(PendingSweepPolicy.isDue(waiting, now = 4_999L))
        assertFalse(PendingSweepPolicy.shouldAttempt(waiting, route, hostOutputAllowed = true,
            paired = true, includeLong = true, now = 4_999L))
        assertTrue(PendingSweepPolicy.isDue(waiting, now = 5_000L))
        assertTrue(PendingSweepPolicy.shouldAttempt(waiting, route, hostOutputAllowed = true,
            paired = true, includeLong = true, now = 5_000L))
    }

    @Test fun completeAndDiscardedStatesAreExcluded() {
        assertFalse(PendingSweepPolicy.isEligible(job(state = "complete"), route, true, true))
        assertFalse(PendingSweepPolicy.isEligible(job(state = "discarded"), route, true, true))
        assertTrue(PendingSweepPolicy.isEligible(job(state = "pending"), route, true, true))
    }

    @Test fun wrongHostIdentityIsExcluded() {
        val foreign = job(target = route.copy(hostIdentity = "other-host"))
        assertFalse(PendingSweepPolicy.isEligible(foreign, route, hostOutputAllowed = true, includeLong = true))
        assertFalse(PendingSweepPolicy.shouldAttempt(foreign, route, true, paired = true,
            includeLong = true, now = 1_000L))
    }

    @Test fun unpairedTargetOrRouteIsExcluded() {
        val unpairedTarget = job(target = route.copy(hostIdentity = "unpaired"))
        assertFalse(PendingSweepPolicy.isEligible(unpairedTarget, route, true, true))
        assertFalse(PendingSweepPolicy.isEligible(job(), route.copy(hostIdentity = "unpaired"), true, true))
        assertFalse(PendingSweepPolicy.isEligible(job(), route.copy(hostIdentity = ""), true, true))
        assertFalse(PendingSweepPolicy.isPaired("", route))
        assertFalse(PendingSweepPolicy.isPaired("   ", route))
        assertFalse(PendingSweepPolicy.isPaired("tok", route.copy(hostIdentity = "unpaired")))
        assertFalse(PendingSweepPolicy.isPaired("tok", route.copy(hostIdentity = "")))
        assertTrue(PendingSweepPolicy.isPaired("tok", route))
        // paired=false gates shouldAttempt even for an otherwise eligible job.
        assertFalse(PendingSweepPolicy.shouldAttempt(job(), route, true, paired = false,
            includeLong = true, now = 1_000L))
    }

    @Test fun hostDestinationNeedsHostOutputGrantButPhoneAndNotesDoNot() {
        val hostJob = job(target = route.copy(destination = "host"))
        assertFalse(PendingSweepPolicy.isEligible(hostJob, route, hostOutputAllowed = false, includeLong = true))
        assertTrue(PendingSweepPolicy.isEligible(hostJob, route, hostOutputAllowed = true, includeLong = true))
        val phoneJob = job(target = route.copy(destination = "phone"))
        assertTrue(PendingSweepPolicy.isEligible(phoneJob, route, hostOutputAllowed = false, includeLong = true))
        val notesJob = job(target = route.copy(destination = "notes"))
        assertTrue(PendingSweepPolicy.isEligible(notesJob, route, hostOutputAllowed = false, includeLong = true))
    }

    @Test fun blankResolvedHostIsExcludedAndTrustedAliasResolves() {
        val blankBoth = job(target = route.copy(host = "", routeAliases = emptyList()))
        assertFalse(PendingSweepPolicy.isEligible(blankBoth, route.copy(host = ""),
            hostOutputAllowed = true, includeLong = true))
        // Untrusted new Settings host falls back to the saved host, not blank.
        val savedHost = job(target = route.copy(host = "10.0.0.5", routeAliases = emptyList()))
        assertTrue(PendingSweepPolicy.isEligible(savedHost, route.copy(host = "untrusted.invalid"),
            hostOutputAllowed = true, includeLong = true))
        // Trusted alias may replace the saved host.
        val aliasJob = job(target = route.copy(host = "10.0.0.5", routeAliases = listOf("localhost")))
        assertTrue(PendingSweepPolicy.isEligible(aliasJob, route.copy(host = "localhost"),
            hostOutputAllowed = true, includeLong = true))
        // Saved host itself blank and route host is untrusted: resolved host is blank.
        val blankSaved = job(target = route.copy(host = "", routeAliases = emptyList()))
        assertFalse(PendingSweepPolicy.isEligible(blankSaved, route.copy(host = "untrusted.invalid"),
            hostOutputAllowed = true, includeLong = true))
    }

    @Test fun longTimeoutSourcesAreExcludedUnlessIncludeLong() {
        val importJob = job(source = PendingStore.SOURCE_IMPORT, format = "mp3")
        val meetingJob = job(source = PendingStore.SOURCE_MEETING, format = "ogg")
        val callJob = job(source = PendingStore.SOURCE_CALL, format = "ogg")
        val recording = job(source = PendingStore.SOURCE_RECORDING, format = "ogg")
        for (long in listOf(importJob, meetingJob, callJob)) {
            assertFalse(PendingSweepPolicy.isEligible(long, route, true, includeLong = false))
            assertTrue(PendingSweepPolicy.isEligible(long, route, true, includeLong = true))
        }
        assertTrue(PendingSweepPolicy.isEligible(recording, route, true, includeLong = false))
        assertTrue(PendingSweepPolicy.isEligible(recording, route, true, includeLong = true))
    }

    @Test fun nextDueAtAndEarliestWaitConsiderOnlyEligibleFutureJobs() {
        val now = 10_000L
        val dueNow = job(nextAttemptAtMs = 9_000L)
        val soon = job(nextAttemptAtMs = 13_000L)
        val later = job(nextAttemptAtMs = 15_000L)
        val wrongHost = job(target = route.copy(hostIdentity = "other"), nextAttemptAtMs = 11_000L)
        val manual = job(automaticRetry = false, nextAttemptAtMs = 11_500L)
        val long = job(source = PendingStore.SOURCE_IMPORT, format = "mp3", nextAttemptAtMs = 12_000L)
        val stored = job(response = AsrResponse("x"), nextAttemptAtMs = 12_500L)
        val jobs = listOf(dueNow, soon, later, wrongHost, manual, long, stored, job(nextAttemptAtMs = 0))
        assertEquals(13_000L, PendingSweepPolicy.nextDueAt(jobs, route, true, includeLong = false, now = now))
        assertEquals(12_000L, PendingSweepPolicy.nextDueAt(jobs, route, true, includeLong = true, now = now))
        assertEquals(3_000L, PendingSweepPolicy.earliestWaitMs(jobs, route, true, includeLong = false, now = now))
        assertEquals(2_000L, PendingSweepPolicy.earliestWaitMs(jobs, route, true, includeLong = true, now = now))
        assertNull(PendingSweepPolicy.nextDueAt(listOf(dueNow, manual), route, true, true, now = now))
        assertNull(PendingSweepPolicy.earliestWaitMs(emptyList(), route, true, true, now = now))
        // Wait clamping: at least 1 s, at most 60 s.
        val immediate = job(nextAttemptAtMs = now + 100L)
        assertEquals(1_000L, PendingSweepPolicy.earliestWaitMs(listOf(immediate), route, true, true, now = now))
        val distant = job(nextAttemptAtMs = now + 120_000L)
        assertEquals(60_000L, PendingSweepPolicy.earliestWaitMs(listOf(distant), route, true, true, now = now))
    }
}
