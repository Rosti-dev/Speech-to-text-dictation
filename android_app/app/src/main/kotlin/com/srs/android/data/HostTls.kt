package com.srs.android.data

import java.io.ByteArrayInputStream
import java.io.IOException
import java.security.MessageDigest
import java.security.cert.CertificateException
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate
import java.util.Base64
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient

/**
 * Pinned host identity for pairing v3: the host's self-signed ECDSA P-256
 * certificate and its `host_id` (lowercase hex SHA-256 of the certificate's
 * DER SubjectPublicKeyInfo, 64 chars). See docs/api.md.
 */
data class HostPin(val hostId: String, val certPem: String)

/**
 * Raised when the host identity cannot be verified/pinned (fail closed).
 * [expired] distinguishes an expired/not-yet-valid host certificate from a
 * changed or unverifiable host identity.
 */
class HostIdentityException(
    message: String,
    cause: Throwable? = null,
    val expired: Boolean = false,
) : IOException(message, cause)

/**
 * Thrown inside the trust manager so OkHttp wraps it in an SSL handshake
 * failure; [com.srs.android.data.SrsApi] recognizes it and turns it into a
 * [HostIdentityException] with the specific message. [mismatch] tells a
 * changed identity apart from an expired/not-yet-valid certificate.
 */
internal class HostIdentityCertificateException(
    val mismatch: Boolean,
    message: String,
) : CertificateException(message)

/**
 * Certificate/SPKI helpers and OkHttp builders for the pinned host TLS.
 * All client connections pin the host certificate by SPKI hash and ignore
 * SAN/hostname checks (the host certificate only carries 127.0.0.1/voxnote-host).
 */
object HostTls {
    private val HEX = "0123456789abcdef".toCharArray()

    fun sha256Hex(bytes: ByteArray): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(bytes)
        val out = CharArray(digest.size * 2)
        for (i in digest.indices) {
            val v = digest[i].toInt() and 0xFF
            out[i * 2] = HEX[v ushr 4]
            out[i * 2 + 1] = HEX[v and 0x0F]
        }
        return String(out)
    }

    fun spkiDer(cert: X509Certificate): ByteArray = cert.publicKey.encoded

    fun spkiSha256Hex(cert: X509Certificate): String = sha256Hex(spkiDer(cert))

    fun spkiSha256Hex(spkiDer: ByteArray): String = sha256Hex(spkiDer)

    /** 64-column base64 PEM ending with a newline, as stored in the pin. */
    fun certToPem(cert: X509Certificate): String {
        val b64 = Base64.getMimeEncoder(64, "\n".toByteArray(Charsets.US_ASCII))
            .encodeToString(cert.encoded)
        return "-----BEGIN CERTIFICATE-----\n$b64\n-----END CERTIFICATE-----\n"
    }

    fun parseCertPem(pem: String): X509Certificate? = try {
        CertificateFactory.getInstance("X.509")
            .generateCertificate(ByteArrayInputStream(pem.toByteArray(Charsets.UTF_8))) as? X509Certificate
    } catch (_: Exception) {
        null
    }

    fun isValidAt(cert: X509Certificate, nowMs: Long): Boolean = try {
        nowMs >= cert.notBefore.time && nowMs <= cert.notAfter.time
    } catch (_: Exception) {
        false
    }

    private fun sslContext(tm: X509TrustManager): SSLContext =
        SSLContext.getInstance("TLS").apply {
            init(null, arrayOf<TrustManager>(tm), null)
        }

    /**
     * Build a client that trusts ONLY the pinned host certificate. Validates
     * the stored pin first so a corrupt/mismatched pin fails closed before
     * any connection is attempted.
     */
    fun buildPinnedClient(template: OkHttpClient, pin: HostPin): OkHttpClient {
        val cert = parseCertPem(pin.certPem)
        if (cert == null || spkiSha256Hex(cert) != pin.hostId) {
            throw HostIdentityException("Host is not paired. Forget the host and pair again.")
        }
        val tm = PinnedTrustManager(pin.hostId)
        val ctx = sslContext(tm)
        return template.newBuilder()
            .sslSocketFactory(ctx.socketFactory, tm)
            .hostnameVerifier { _, _ -> true }
            .followRedirects(false)
            .followSslRedirects(false)
            .retryOnConnectionFailure(false)
            .build()
    }

    /**
     * Bootstrap client for the first pairing request: accepts the self-signed
     * host certificate (bootstrap only, no credentials sent) while recording
     * the observed leaf certificate for explicit validation after the call.
     */
    fun buildObservingClient(template: OkHttpClient, observer: ObservingTrustManager): OkHttpClient {
        val ctx = sslContext(observer)
        return template.newBuilder()
            .sslSocketFactory(ctx.socketFactory, observer)
            .hostnameVerifier { _, _ -> true }
            .followRedirects(false)
            .followSslRedirects(false)
            .retryOnConnectionFailure(false)
            .build()
    }
}

/**
 * Trust manager for paired traffic: validates certificate validity window and
 * pins the SHA-256 SPKI hash in constant time. Any mismatch fails closed.
 */
class PinnedTrustManager(
    private val pinHex: String,
    private val clock: () -> Long = System::currentTimeMillis,
) : X509TrustManager {
    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
        val leaf = chain?.firstOrNull()
            ?: throw CertificateException("Host presented no certificate. Forget the host and pair again.")
        if (!HostTls.isValidAt(leaf, clock())) {
            throw HostIdentityCertificateException(
                false,
                "Host certificate is expired or not yet valid. Check the phone date and time, or forget the host and pair again.",
            )
        }
        val expected = hexToBytes(pinHex)
        val actual = hexToBytes(HostTls.spkiSha256Hex(leaf))
        if (expected == null || expected.size != 32 || actual == null ||
            !MessageDigest.isEqual(actual, expected)
        ) {
            throw HostIdentityCertificateException(
                true,
                "Host identity changed. Forget the host and pair again.",
            )
        }
    }

    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {
        throw CertificateException("Client certificates are not accepted.")
    }

    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()

    private fun hexToBytes(hex: String): ByteArray? {
        if (hex.length % 2 != 0) return null
        val out = ByteArray(hex.length / 2)
        for (i in out.indices) {
            val hi = hex[i * 2].digitToIntOrNull(16) ?: return null
            val lo = hex[i * 2 + 1].digitToIntOrNull(16) ?: return null
            out[i] = ((hi shl 4) or lo).toByte()
        }
        return out
    }
}

/**
 * Bootstrap trust manager for POST /pair/begin only: enforces the validity
 * window and records the leaf certificate observed on the TLS connection.
 * The caller derives host_id from that exact certificate and rejects any
 * server-supplied identity mismatch. No bearer/token is ever sent on this
 * connection.
 */
class ObservingTrustManager(
    private val clock: () -> Long = System::currentTimeMillis,
) : X509TrustManager {
    @Volatile
    var observed: X509Certificate? = null
        private set

    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
        val leaf = chain?.firstOrNull()
            ?: throw CertificateException("Host presented no certificate. Pair again.")
        if (!HostTls.isValidAt(leaf, clock())) {
            throw HostIdentityCertificateException(
                false,
                "Host certificate is expired or not yet valid. Check the phone date and time, or forget the host and pair again.",
            )
        }
        observed = leaf
    }

    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {
        throw CertificateException("Client certificates are not accepted.")
    }

    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
}

/**
 * Host URL handling for pairing v3: HTTPS only. Persisted legacy values
 * (`http://...`, garbage) fail closed with a re-pair message instead of
 * silently falling back to cleartext HTTP.
 */
object HostUrl {
    private const val ONLY_HTTPS = "Only https:// host URLs are allowed. Forget the host and pair again."

    /** Canonical host plus an explicitly entered inline port (null when absent). */
    data class HostEntry(val host: String, val port: Int?)

    /**
     * Parse a user-entered host address: trims, defaults to https://, rejects
     * any non-https scheme, userinfo, or invalid URL. IPv6 literals are
     * returned bracketed (`[::1]`, including a bare `::1`). The port is only
     * returned when the raw text carries an explicit port (`host:9443`,
     * `https://[::1]:9443/x`), else null.
     */
    fun parseEntry(raw: String): HostEntry? {
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) return null
        val candidate = when {
            trimmed.contains("://") -> trimmed
            // Bare IPv6 literal (more than one colon, unbracketed): wrap it.
            !trimmed.startsWith("[") && trimmed.count { it == ':' } > 1 -> "https://[$trimmed]"
            else -> "https://$trimmed"
        }
        val parsed: HttpUrl = candidate.toHttpUrlOrNull() ?: return null
        if (parsed.scheme != "https") return null
        if (parsed.username.isNotEmpty() || parsed.password.isNotEmpty()) return null
        val h = parsed.host
        if (h.isEmpty()) return null
        val host = if (h.contains(':')) "[$h]" else h
        val port = if (hasExplicitPort(trimmed)) parsed.port else null
        return HostEntry(host, port)
    }

    /** True when the raw authority (before '/') has a ':' outside IPv6 brackets. */
    private fun hasExplicitPort(raw: String): Boolean {
        val withoutScheme = raw.substringAfter("://", raw)
        val authority = withoutScheme.substringBefore('/').substringBefore('?').substringBefore('#')
        if (authority.startsWith("[")) {
            val close = authority.indexOf(']')
            if (close < 0) return false
            val rest = authority.substring(close + 1)
            return rest.startsWith(":") && rest.length > 1
        }
        if (authority.count { it == ':' } != 1) return false
        return authority.substringAfter(':').isNotEmpty()
    }

    /**
     * Canonical host for the configured endpoint (see [parseEntry]). Returns
     * null when unusable.
     */
    fun normalizeHost(raw: String): String? = parseEntry(raw)?.host

    /**
     * Base URL with the configured port and no path/trailing slash, e.g.
     * https://192.168.1.50:9000. Throws [HostIdentityException] for http://,
     * invalid, or legacy persisted host values (never falls back to HTTP).
     */
    fun baseUrl(host: String, port: Int): String {
        val norm = normalizeHost(host) ?: throw HostIdentityException(ONLY_HTTPS)
        val parsed = "https://$norm".toHttpUrlOrNull() ?: throw HostIdentityException(ONLY_HTTPS)
        if (parsed.scheme != "https") throw HostIdentityException(ONLY_HTTPS)
        if (port !in 1..65535) throw HostIdentityException(ONLY_HTTPS)
        val built = try {
            parsed.newBuilder().port(port).encodedPath("/").build()
        } catch (e: IllegalArgumentException) {
            throw HostIdentityException(ONLY_HTTPS, e)
        }
        return built.toString().trimEnd('/')
    }
}
