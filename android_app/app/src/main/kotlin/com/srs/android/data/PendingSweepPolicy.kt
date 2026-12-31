package com.srs.android.data

/**
 * Pure JVM decisions for automatic abandoned-dictation recovery. Shared by
 * the live pipeline worker and the background JobService so both agree on
 * which saved jobs are eligible and when the next one is due.
 */
object PendingSweepPolicy {
    /** Token present and a real pairing identity (not blank/"unpaired"). */
    fun isPaired(token: String, route: JobTarget): Boolean =
        token.isNotBlank() &&
            route.hostIdentity.isNotBlank() &&
            route.hostIdentity != "unpaired"

    /**
     * Whether [job] may be handled (or, with a stored response, finalized
     * locally) under [route]. Mirrors the guards in PendingStore.process.
     */
    fun isEligible(
        job: AudioJob,
        route: JobTarget,
        hostOutputAllowed: Boolean,
        includeLong: Boolean,
    ): Boolean {
        // A stored response only needs local persistence; always eligible.
        if (job.response != null) return true
        if (job.state == "complete" || job.state == "discarded") return false
        if (!job.automaticRetry) return false
        if (job.target.hostIdentity.isBlank() || job.target.hostIdentity == "unpaired") return false
        if (route.hostIdentity != job.target.hostIdentity) return false
        if (!DestinationGate.hostUploadAllowed(job.target.destination, hostOutputAllowed)) return false
        if (!includeLong && PendingStore.uploadPlan(job).longTimeout) return false
        // Same trusted-address resolution as PendingStore.process: only the
        // saved host or one of its trusted route aliases may replace it.
        val host = if (route.host == job.target.host || route.host in job.target.routeAliases)
            route.host else job.target.host
        return host.isNotBlank()
    }

    /** A stored response is always due; everything else respects Retry-After. */
    fun isDue(job: AudioJob, now: Long): Boolean =
        job.response != null || job.nextAttemptAtMs <= now

    fun shouldAttempt(
        job: AudioJob,
        route: JobTarget,
        hostOutputAllowed: Boolean,
        paired: Boolean,
        includeLong: Boolean,
        now: Long,
    ): Boolean = (job.response != null || paired) &&
        isEligible(job, route, hostOutputAllowed, includeLong) &&
        isDue(job, now)

    /**
     * Earliest future `nextAttemptAtMs` (> [now]) among eligible jobs without
     * a stored response, or null when nothing is waiting for a timer.
     */
    fun nextDueAt(
        jobs: List<AudioJob>,
        route: JobTarget,
        hostOutputAllowed: Boolean,
        includeLong: Boolean,
        now: Long,
    ): Long? = jobs
        .filter { it.response == null && isEligible(it, route, hostOutputAllowed, includeLong) }
        .map { it.nextAttemptAtMs }
        .filter { it > now }
        .minOrNull()

    /** Next timer wait clamped to 1..60 s, or null when nothing is scheduled. */
    fun earliestWaitMs(
        jobs: List<AudioJob>,
        route: JobTarget,
        hostOutputAllowed: Boolean,
        includeLong: Boolean,
        now: Long,
    ): Long? = nextDueAt(jobs, route, hostOutputAllowed, includeLong, now)
        ?.let { (it - now).coerceIn(1_000L, 60_000L) }
}
