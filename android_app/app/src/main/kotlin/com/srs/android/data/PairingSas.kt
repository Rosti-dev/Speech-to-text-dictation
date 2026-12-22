package com.srs.android.data

import java.security.AlgorithmParameters
import java.security.KeyFactory
import java.security.KeyPairGenerator
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.interfaces.ECPublicKey
import java.security.spec.ECGenParameterSpec
import java.security.spec.ECParameterSpec
import java.security.spec.ECFieldFp
import java.security.spec.X509EncodedKeySpec
import java.util.Base64

/**
 * Pairing v3 short authentication string (matching code), language-neutral.
 * See docs/api.md "SAS code formula".
 */
object PairingSas {
    private const val ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"

    /**
     * SAS matching code from the exact wire strings: session id, role, nonces,
     * ephemeral P-256 SPKI keys (base64url without padding) and host SPKI.
     */
    fun compute(
        sessionId: String,
        role: String,
        phoneNonceB64: String,
        hostNonceB64: String,
        phoneEphPubB64: String,
        hostEphPubB64: String,
        hostSpkiB64: String,
    ): String {
        val material = buildString {
            append("voxnote-pair-v1\n")
            append(sessionId).append('\n')
            append(role).append('\n')
            append(phoneNonceB64).append('\n')
            append(hostNonceB64).append('\n')
            append(phoneEphPubB64).append('\n')
            append(hostEphPubB64).append('\n')
            append(hostSpkiB64)
        }
        val digest = MessageDigest.getInstance("SHA-256")
            .digest(material.toByteArray(Charsets.UTF_8))
        val chars = base32Upper(digest.copyOfRange(0, 8)).take(12)
        return chars.substring(0, 4) + "-" + chars.substring(4, 8) + "-" + chars.substring(8, 12)
    }

    /** RFC 4648 base32 uppercase (A-Z, 2-7), no padding. */
    fun base32Upper(bytes: ByteArray): String {
        if (bytes.isEmpty()) return ""
        val out = StringBuilder((bytes.size * 8 + 4) / 5)
        var buffer = 0
        var bits = 0
        for (b in bytes) {
            buffer = (buffer shl 8) or (b.toInt() and 0xFF)
            bits += 8
            while (bits >= 5) {
                bits -= 5
                out.append(ALPHABET[(buffer shr bits) and 0x1F])
            }
            buffer = buffer and ((1 shl bits) - 1)
        }
        if (bits > 0) {
            out.append(ALPHABET[(buffer shl (5 - bits)) and 0x1F])
        }
        return out.toString()
    }
}

/** Cryptographic helpers for pairing v3 (base64url canonical, P-256 SPKI). */
object PairingCrypto {
    private val secureRandom = SecureRandom()
    private val b64UrlEncoder = Base64.getUrlEncoder().withoutPadding()
    private val b64UrlDecoder = Base64.getUrlDecoder()

    fun randomNonce16(): ByteArray = ByteArray(16).also { secureRandom.nextBytes(it) }

    /** Canonical base64url without padding, minSdk 29 (java.util.Base64). */
    fun b64Url(bytes: ByteArray): String = b64UrlEncoder.encodeToString(bytes)

    /**
     * Decode canonical base64url without padding. Rejects '=', invalid
     * characters, and non-canonical trailing bits (re-encode must equal input).
     */
    fun b64UrlDecodeCanonical(s: String): ByteArray? {
        if (s.any { c ->
                !(c in 'A'..'Z' || c in 'a'..'z' || c in '0'..'9' || c == '-' || c == '_')
            }
        ) {
            return null
        }
        val decoded = try {
            b64UrlDecoder.decode(s)
        } catch (_: IllegalArgumentException) {
            return null
        }
        if (b64UrlEncoder.encodeToString(decoded) != s) return null
        return decoded
    }

    /** Lowercase hex of exactly 64 chars. */
    fun isHex64(s: String): Boolean =
        s.length == 64 && s.all { it in '0'..'9' || it in 'a'..'f' }

    /** 32 lowercase hex chars (pairing session id). */
    fun isSessionId(s: String): Boolean =
        s.length == 32 && s.all { it in '0'..'9' || it in 'a'..'f' }

    /** Fresh ephemeral P-256 public key as DER SubjectPublicKeyInfo. */
    fun generateP256SpkiDer(): ByteArray {
        val kpg = KeyPairGenerator.getInstance("EC")
        kpg.initialize(ECGenParameterSpec("secp256r1"))
        return kpg.generateKeyPair().public.encoded
    }

    /**
     * True only for a DER SubjectPublicKeyInfo carrying an EC public key whose
     * parameters match fresh secp256r1 (P-256) parameters: order, cofactor,
     * generator, field size and prime.
     */
    fun isP256SpkiDer(der: ByteArray): Boolean {
        return try {
            val key = KeyFactory.getInstance("EC")
                .generatePublic(X509EncodedKeySpec(der)) as? ECPublicKey ?: return false
            val actual = key.params
            val expected = AlgorithmParameters.getInstance("EC").apply {
                init(ECGenParameterSpec("secp256r1"))
            }.getParameterSpec(ECParameterSpec::class.java)
            val actualField = actual.curve.field as? ECFieldFp ?: return false
            val expectedField = expected.curve.field as? ECFieldFp ?: return false
            actual.order == expected.order &&
                actual.cofactor == expected.cofactor &&
                actualField.fieldSize == expectedField.fieldSize &&
                actualField.p == expectedField.p &&
                actual.generator.affineX == expected.generator.affineX &&
                actual.generator.affineY == expected.generator.affineY
        } catch (_: Exception) {
            false
        }
    }
}

/**
 * Pure legacy-state reconciliation used by SettingsStore at startup and
 * unit-tested: old installs stored only a token/host, new pairing v3 requires
 * a validated pinned certificate (host_id + cert PEM) and https host.
 */
object PairingPolicy {
    fun isPairedValue(host: String?, port: Int, hasToken: Boolean, hasValidPin: Boolean): Boolean =
        host != null && HostUrl.normalizeHost(host) != null &&
            port in 1..65535 && hasToken && hasValidPin

    data class LegacyPlan(
        val clearCredentials: Boolean,
        val clearPin: Boolean,
        val newHost: String?,
        val clearHost: Boolean,
    )

    fun planLegacy(hasToken: Boolean, hasValidPin: Boolean, hostRaw: String): LegacyPlan {
        val rawNonblank = hostRaw.isNotBlank()
        val normalized = if (rawNonblank) HostUrl.normalizeHost(hostRaw) else null
        val invalidHost = rawNonblank && normalized == null
        val newHost = if (normalized != null && normalized != hostRaw) normalized else null
        return when {
            hasToken && hasValidPin -> if (invalidHost) {
                LegacyPlan(clearCredentials = true, clearPin = true, newHost = null, clearHost = true)
            } else {
                LegacyPlan(clearCredentials = false, clearPin = false, newHost = newHost, clearHost = false)
            }
            hasToken && !hasValidPin -> LegacyPlan(
                clearCredentials = true,
                clearPin = true,
                newHost = newHost,
                clearHost = invalidHost,
            )
            !hasToken && hasValidPin -> LegacyPlan(
                clearCredentials = false,
                clearPin = true,
                newHost = newHost,
                clearHost = invalidHost,
            )
            else -> LegacyPlan(
                clearCredentials = false,
                clearPin = false,
                newHost = newHost,
                clearHost = invalidHost,
            )
        }
    }
}

/**
 * Validates the pairing results before ANYTHING is persisted: the approved
 * token response and `/pair/me` must agree on the device and on the pinned
 * host_id / spki_sha256.
 */
object PairingApproval {
    private const val IDENTITY_MISMATCH = "Host identity did not match. Forget the host and pair again."
    private const val INVALID_RESPONSE = "Invalid pairing response"

    fun validate(
        approved: PairCompletePollResponse,
        me: PairMeResponse,
        pin: HostPin,
    ): PairMeResponse {
        if (approved.status != "approved") throw IllegalStateException(INVALID_RESPONSE)
        if (approved.token.isNullOrBlank() || approved.device_id.isNullOrBlank()) {
            throw IllegalStateException(INVALID_RESPONSE)
        }
        if (approved.role != null && approved.role != me.role) {
            throw IllegalStateException(INVALID_RESPONSE)
        }
        if (approved.host_id != pin.hostId) throw HostIdentityException(IDENTITY_MISMATCH)
        if (me.device_id != approved.device_id) throw HostIdentityException(IDENTITY_MISMATCH)
        if (me.host_id != pin.hostId) throw HostIdentityException(IDENTITY_MISMATCH)
        if (me.spki_sha256 != pin.hostId) throw HostIdentityException(IDENTITY_MISMATCH)
        return me
    }
}
