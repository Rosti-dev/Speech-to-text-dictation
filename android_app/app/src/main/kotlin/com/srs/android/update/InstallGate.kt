package com.srs.android.update

/**
 * Atomic capture-vs-commit gate for self-updates.
 *
 * A recording capture calls [captureStarting] before touching the microphone;
 * the updater calls [tryStartCommit] immediately before handing an install
 * session to PackageInstaller (which kills the process). Both take the same
 * lock, so either the recording starts first (the commit is refused) or the
 * commit wins (the next recording start throws).
 */
object InstallGate {
    private val lock = Any()

    @Volatile
    private var committed = false
    private var captures = 0

    val isCommitted: Boolean get() = committed

    /** AudioRecorder.start calls this first. Throws when an update commit is in progress. */
    fun captureStarting() {
        synchronized(lock) {
            if (committed) throw IllegalStateException("A VoxNote update is being installed")
            captures++
        }
    }

    fun captureStartFailed() {
        synchronized(lock) { captures = (captures - 1).coerceAtLeast(0) }
    }

    fun captureStopped() {
        synchronized(lock) { captures = (captures - 1).coerceAtLeast(0) }
    }

    fun captureActive(): Boolean = synchronized(lock) { captures > 0 }

    /** Atomic: no capture in flight, nothing else busy, no commit pending. */
    fun tryStartCommit(otherBusy: Boolean): Boolean = synchronized(lock) {
        if (committed || captures > 0 || otherBusy) return false
        committed = true
        true
    }

    fun release() {
        synchronized(lock) { committed = false }
    }
}
