package com.srs.android.data

import kotlinx.serialization.Serializable

/**
 * API request/response shapes for the SpeechRecognitionSystem public surface.
 *
 * Only the public surface (LAN-reachable on :9000 by default) is exercised
 * by the Android client. The admin surface (loopback-only) is intentionally
 * out of scope. See docs/api.md in the project root.
 */

// --- /pair/complete ------------------------------------------------------
@Serializable
data class PairCompleteRequest(
    /** 12-hex PIN shown by the host tray. Caps sent uppercase. */
    val pin: String,
    /** Cosmetic label; the host tray uses this in the device list. */
    val device_name: String,
    /** Optional back-compat field; tray pairing uses the PIN-only payload. */
    val session_id: String? = null,
)

@Serializable
data class PairCompleteResponse(
    val device_id: String,
    val token: String,
    val name: String,
)

// --- /health -------------------------------------------------------------
@Serializable
data class HealthResponse(
    val status: String,
    val model: String,
    val model_loaded: Boolean,
    val available_models: List<String> = emptyList(),
    // Non-loopback IPv4 address hints for multi-route host failover.
    // Empty when the host's lookup fails; treat as a hint, not truth.
    val addresses: List<String> = emptyList(),
    val model_ready: Boolean? = null,
    val inference: InferenceHealth? = null,
    val queue: QueueHealth? = null,
    /**
     * Whether this caller may have the host paste on the PC. Per-device on
     * newer hosts; older hosts omit it or send null, which fails CLOSED:
     * only an explicit `true` allows PC output.
     */
    val remote_output_allowed: Boolean? = null,
) {
    val ready: Boolean get() = model_loaded && (model_ready ?: true)
}

@Serializable
data class InferenceHealth(
    val ready: Boolean? = null,
    val phase: String? = null,
    val activity: String? = null,
    val degraded: Boolean = false,
)

@Serializable
data class QueueHealth(
    val accepting: Boolean = true,
    val active: Int = 0,
    val running: Int = 0,
    val queued: Int = 0,
)

// --- /asr ----------------------------------------------------------------
@Serializable
data class AsrResponse(
    val text: String,
    val language: String? = null,
    val model: String? = null,
    val duration: Double? = null,
    val processing_time: Double? = null,
    val duplicate: Boolean = false,
)
