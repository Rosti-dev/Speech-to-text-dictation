package com.srs.android.data

/**
 * Pure fail-closed decisions for the Host PC ("host") output destination.
 *
 * PC output is only usable when the host has explicitly whitelisted this
 * device. A missing or null live answer never grants it; the last remembered
 * grant is used only while there is no live Ok answer. Android-free so every
 * caller shares one implementation and it can be unit tested on the JVM.
 */
object DestinationGate {
    /**
     * Whether PC output is allowed right now. [liveAllowed] is the host's
     * answer from a live /health Ok response (`null` when there is no live
     * answer) and always wins over the [rememberedGrant].
     */
    fun hostAllowed(liveAllowed: Boolean?, rememberedGrant: Boolean): Boolean =
        liveAllowed ?: rememberedGrant

    /**
     * Resolve a saved destination to the one that may actually be used.
     * "host" falls back to "phone" while PC output is not allowed; "notes"
     * and "phone" are unchanged.
     */
    fun effectiveDestination(saved: String, hostAllowed: Boolean): String =
        if (saved == "host" && !hostAllowed) "phone" else saved

    /**
     * True when the IME's remote-control keys (space/backspace/enter) may be
     * sent to the PC: only when the effective destination is actually "host".
     */
    fun remoteKeysAllowed(saved: String, hostAllowed: Boolean): Boolean =
        effectiveDestination(saved, hostAllowed) == "host"

    /**
     * Whether a job for [destination] may be uploaded with [allowHost]. Jobs
     * for PC output are blocked unless explicitly allowed; phone and notes
     * jobs are never gated by the PC permission.
     */
    fun hostUploadAllowed(destination: String, allowHost: Boolean): Boolean =
        destination != "host" || allowHost
}
