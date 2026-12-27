package com.srs.android.data

import kotlinx.serialization.EncodeDefault
import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.Serializable

/**
 * API request/response shapes for the SpeechRecognitionSystem public surface.
 *
 * Only the public surface (LAN-reachable on :9000 by default) is exercised
 * by the Android client. The admin surface (loopback-only) is intentionally
 * out of scope. See docs/api.md in the project root.
 */

// --- /pair/begin -----------------------------------------------------------
@OptIn(ExperimentalSerializationApi::class)
@Serializable
data class PairBeginRequest(
    val device_name: String,
    val platform: String,
    /** Canonical base64url (no padding) of 16 random bytes. */
    val phone_nonce: String,
    /** Canonical base64url (no padding) of the phone's P-256 SPKI DER. */
    val phone_eph_pub: String,
    /** "guest" (default) or "owner"; always sent even with encodeDefaults=false. */
    @EncodeDefault
    val role: String = "guest",
)

@Serializable
data class PairBeginResponse(
    val session_id: String,
    val claim_token: String,
    val role: String,
    val host_id: String,
    val host_nonce: String,
    val host_eph_pub: String,
)

// --- /pair/complete (method 3 poll, mode A) --------------------------------
@Serializable
data class PairCompleteSasRequest(
    val session_id: String,
    val claim_token: String,
)

@Serializable
data class PairCompletePollResponse(
    val status: String,
    val session_id: String? = null,
    val role: String? = null,
    val device_id: String? = null,
    val token: String? = null,
    val name: String? = null,
    val host_id: String? = null,
)

// --- /pair/me --------------------------------------------------------------
@Serializable
data class PairMeResponse(
    val device_id: String,
    val name: String = "",
    val role: String = "guest",
    val scopes: List<String> = emptyList(),
    val host_id: String,
    val spki_sha256: String = "",
    val remote_output_allowed: Boolean = false,
)

// --- /health -------------------------------------------------------------
@Serializable
data class HealthResponse(
    val status: String,
    val model: String,
    val model_loaded: Boolean,
    val available_models: List<String> = emptyList(),
    val host_id: String? = null,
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
