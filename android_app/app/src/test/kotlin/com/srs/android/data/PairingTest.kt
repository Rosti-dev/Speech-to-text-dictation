package com.srs.android.data

import java.io.IOException
import java.security.KeyFactory
import java.security.KeyStore
import java.security.PrivateKey
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.security.spec.PKCS8EncodedKeySpec
import java.time.Instant
import java.util.Base64
import java.util.concurrent.TimeUnit
import javax.net.ssl.KeyManagerFactory
import javax.net.ssl.SSLContext
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

/**
 * Pairing v3 (method 3) contract tests: frozen SAS vector, canonical base64url,
 * P-256 SPKI validation, pinned/observing trust managers, HTTPS-only host URL
 * handling, legacy reconciliation policy, approval validation and pinned HTTPS
 * transport against a loopback MockWebServer with the fixture host certs.
 *
 * Fixture certs A/B are self-signed P-256 (valid 2020-01-01..2036-01-01, one
 * year either side of 2026); C expired 2020-01-01. Keys/certs are embedded
 * only for tests, never shipped.
 */
class PairingTest {
    // --- Frozen SAS vector (tests/test_pairing.py SAS_TEST_VECTOR) ---------
    private val sessionId = "0123456789abcdef0123456789abcdef"
    private val roleGuest = "guest"
    private val phoneNonce = "AAECAwQFBgcICQoLDA0ODw"
    private val hostNonce = "EBESExQVFhcYGRobHB0eHw"
    private val phoneEphPub =
        "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEAhfmF_C2RDkoJ4-WmZ5pojpPLBUr321s32bluAKC1O0ZSn3ry5dxLS3aPKhaqHZaVvRfx1hZllLyiXxlMG5XlA"
    private val hostEphPub =
        "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE1lqTl3yqPRsIGFL_V6eeRl8WYFdzBLrq1QXdOkhYnPNQGF6JU3LfYiHqOhN1V-Rz_dtnVfBb1QfDxTP86ckShQ"
    private val hostSpkiB64 =
        "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEUadYCDOJjqGxg8vXNQpAmQeMbvHB4Y6XDNdoMDXyXn0BEFInErC1p8_wgWhUhphKlOaDHtrEbnNg-p2DSnqBoQ"
    private val hostSpkiHex =
        "3059301306072a8648ce3d020106082a8648ce3d0301070342000451a7580833898ea1b183cbd7350a4099078c6ef1c1e18e970cd7683035f25e7d0110522712b0b5a7cff081685486984a94e6831edac46e7360fa9d834a7a81a1"
    private val expectedCode = "XCRT-JV53-K3PK"

    // --- Test-only host identity fixtures (self-signed P-256) ---------------
    private val hostIdA = "c0a80f031e668632603228a52285cceb450a65a453eb7684b0c2d99f3127be21"
    private val hostIdB = "38743adce93c65796060afa170f7b629f3d52bce98aab520f6e573cf08cf58ab"
    private val hostIdC = "840a480a8465d1068e93dd33a130b6dce8106712660d5ab2f03c1917e2a6cfa8"

    private val certAPem =
        """
        -----BEGIN CERTIFICATE-----
        MIIBUzCB+6ADAgECAhQbpFmSuScgQXbp24e53BPMoMq6sjAKBggqhkjOPQQDAjAZ
        MRcwFQYDVQQDDA5Wb3hOb3RlIEhvc3QgQTAeFw0yMDAxMDEwMDAwMDBaFw0zNjAx
        MDEwMDAwMDBaMBkxFzAVBgNVBAMMDlZveE5vdGUgSG9zdCBBMFkwEwYHKoZIzj0C
        AQYIKoZIzj0DAQcDQgAEVEOiHJanWXaeDGhRNJlueTXdEC/Z/O23p/SWz9nANrwL
        w2iE8A76eTI1ySlVSKOrPAfeKpjLWWCE2KO5Ht0JHKMhMB8wHQYDVR0RBBYwFIIM
        dm94bm90ZS1ob3N0hwR/AAABMAoGCCqGSM49BAMCA0cAMEQCIFCwuwDs/0ynqhsG
        aZdBkR8Uo4y23b3tlYIrZtvObygtAiA1UCUkgQEAUxlw3D3d+tMiJ83qlRWCCdJA
        rSCXjfGgig==
        -----END CERTIFICATE-----
        """.trimIndent() + "\n"

    private val certBPem =
        """
        -----BEGIN CERTIFICATE-----
        MIIBVDCB+6ADAgECAhQch2tRT0W2V/JK1p4P9cm97/WRkzAKBggqhkjOPQQDAjAZ
        MRcwFQYDVQQDDA5Wb3hOb3RlIEhvc3QgQjAeFw0yMDAxMDEwMDAwMDBaFw0zNjAx
        MDEwMDAwMDBaMBkxFzAVBgNVBAMMDlZveE5vdGUgSG9zdCBCMFkwEwYHKoZIzj0C
        AQYIKoZIzj0DAQcDQgAEETswh4a9vDHDgDG3UyUGoot+g0J8ZiEejYBvQHpUX8m1
        QdvvuBHzve/SOf4LxhRSVBR+pll6MzSsLR/vI8f1DqMhMB8wHQYDVR0RBBYwFIIM
        dm94bm90ZS1ob3N0hwR/AAABMAoGCCqGSM49BAMCA0gAMEUCIGSuGyeerY/SjyDv
        hGx+wjxBbIkYim/90i6yvJvtOeCcAiEAtw/LnT2AgzJ55kxtPgHY6Lh9GfwedIXq
        /4KJ7xSH0+o=
        -----END CERTIFICATE-----
        """.trimIndent() + "\n"

    private val certCPem =
        """
        -----BEGIN CERTIFICATE-----
        MIIBVDCB+6ADAgECAhRIUR38TAI9CtCgaTXLoEaq1cjD3TAKBggqhkjOPQQDAjAZ
        MRcwFQYDVQQDDA5Wb3hOb3RlIEhvc3QgQzAeFw0xOTAxMDEwMDAwMDBaFw0yMDAx
        MDEwMDAwMDBaMBkxFzAVBgNVBAMMDlZveE5vdGUgSG9zdCBDMFkwEwYHKoZIzj0C
        AQYIKoZIzj0DAQcDQgAEwI3I3rJ3mEeydWAPyFPMG+yf7nJFvAwoP3PUEuHfS6jE
        AeQHy3RnsMsRmITjnWg/EOCP0KwuvQ/qgU2aVz2oeaMhMB8wHQYDVR0RBBYwFIIM
        dm94bm90ZS1ob3N0hwR/AAABMAoGCCqGSM49BAMCA0gAMEUCIQDIY8DXNQotaHX4
        wItGPb+D1hSFkKYhHpXNUgP1w/l3LgIgD0NqhUydaO7fc58idvlGx6lpECKDe21Y
        80hZPRpIuH8=
        -----END CERTIFICATE-----
        """.trimIndent() + "\n"

    private val keyAPem =
        """
        -----BEGIN PRIVATE KEY-----
        MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgP3wGC+3XwrV72ryk
        +2L/9aqJQ4fEa1hlRtl+AuYZVEGhRANCAARUQ6IclqdZdp4MaFE0mW55Nd0QL9n8
        7ben9JbP2cA2vAvDaITwDvp5MjXJKVVIo6s8B94qmMtZYITYo7ke3Qkc
        -----END PRIVATE KEY-----
        """.trimIndent() + "\n"

    private val keyBPem =
        """
        -----BEGIN PRIVATE KEY-----
        MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgZ3vxDLRT+T9L1VW4
        udAbpbKj3f4aTOggx32cyNmPMlKhRANCAAQROzCHhr28McOAMbdTJQaii36DQnxm
        IR6NgG9AelRfybVB2++4EfO979I5/gvGFFJUFH6mWXozNKwtH+8jx/UO
        -----END PRIVATE KEY-----
        """.trimIndent() + "\n"

    private val keyCPem =
        """
        -----BEGIN PRIVATE KEY-----
        MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgcoI637/Q/AD8/ME1
        MktInEPhRShAf8fZTC0Z1I/cp1GhRANCAATAjcjesneYR7J1YA/IU8wb7J/uckW8
        DCg/c9QS4d9LqMQB5AfLdGewyxGYhOOdaD8Q4I/QrC69D+qBTZpXPah5
        -----END PRIVATE KEY-----
        """.trimIndent() + "\n"

    private val fixed2026 = Instant.parse("2026-06-01T00:00:00Z").toEpochMilli()
    private val fixed2037 = Instant.parse("2037-01-01T00:00:00Z").toEpochMilli()

    private val certA: X509Certificate by lazy { HostTls.parseCertPem(certAPem)!! }
    private val certB: X509Certificate by lazy { HostTls.parseCertPem(certBPem)!! }
    private val certC: X509Certificate by lazy { HostTls.parseCertPem(certCPem)!! }
    private val pinA: HostPin get() = HostPin(hostIdA, certAPem)
    private val pinB: HostPin get() = HostPin(hostIdB, certBPem)
    private val pinC: HostPin get() = HostPin(hostIdC, certCPem)

    private val json = Json { ignoreUnknownKeys = true }

    // --- SAS + crypto ------------------------------------------------------

    @Test
    fun sasFrozenVectorMatches() {
        assertEquals("XCRT-JV53-K3PK", expectedCode)
        assertEquals(
            expectedCode,
            PairingSas.compute(
                sessionId = sessionId,
                role = roleGuest,
                phoneNonceB64 = phoneNonce,
                hostNonceB64 = hostNonce,
                phoneEphPubB64 = phoneEphPub,
                hostEphPubB64 = hostEphPub,
                hostSpkiB64 = hostSpkiB64,
            ),
        )
        val spki = Base64.getUrlDecoder().decode(hostSpkiB64)
        assertEquals(hostSpkiHex, hex(spki))
        assertEquals(
            "93ee3e6de5002858588900a83873c44e293e61a5aab0f14c9363a03311963c49",
            HostTls.sha256Hex(spki),
        )
        assertEquals(
            "93ee3e6de5002858588900a83873c44e293e61a5aab0f14c9363a03311963c49",
            HostTls.spkiSha256Hex(spki),
        )
    }

    @Test
    fun base32Rfc4648Uppercase() {
        assertEquals("", PairingSas.base32Upper(ByteArray(0)))
        assertEquals("MY", PairingSas.base32Upper("f".toByteArray()))
        assertEquals("MZXW6YTBOI", PairingSas.base32Upper("foobar".toByteArray()))
        // 8 bytes = 13 base32 chars (60 bits shown plus 4 trailing bits).
        assertEquals("A".repeat(13), PairingSas.base32Upper(ByteArray(8)))
    }

    @Test
    fun canonicalBase64UrlHelpers() {
        assertEquals("AA", PairingCrypto.b64Url(byteArrayOf(0)))
        assertArrayEquals(byteArrayOf(0), PairingCrypto.b64UrlDecodeCanonical("AA"))
        assertNull(PairingCrypto.b64UrlDecodeCanonical("AA=="))
        assertNull(PairingCrypto.b64UrlDecodeCanonical("AB"))
        assertNull(PairingCrypto.b64UrlDecodeCanonical("A"))
        assertNull(PairingCrypto.b64UrlDecodeCanonical("A+"))
        assertNull(PairingCrypto.b64UrlDecodeCanonical("A/"))
        assertNull(PairingCrypto.b64UrlDecodeCanonical("A A"))
        val decoded = PairingCrypto.b64UrlDecodeCanonical(phoneNonce)!!
        assertEquals(16, decoded.size)
        assertEquals(phoneNonce, PairingCrypto.b64Url(decoded))
    }

    @Test
    fun nonceAndP256SpkiValidation() {
        val a = PairingCrypto.randomNonce16()
        val b = PairingCrypto.randomNonce16()
        assertEquals(16, a.size)
        assertEquals(16, b.size)
        assertFalse(a.contentEquals(b))
        assertTrue(PairingCrypto.isP256SpkiDer(Base64.getUrlDecoder().decode(phoneEphPub)))
        assertTrue(PairingCrypto.isP256SpkiDer(Base64.getUrlDecoder().decode(hostEphPub)))
        assertTrue(PairingCrypto.isP256SpkiDer(PairingCrypto.generateP256SpkiDer()))
        assertFalse(PairingCrypto.isP256SpkiDer(ByteArray(0)))
        assertFalse(PairingCrypto.isP256SpkiDer("not a key".toByteArray()))
        assertTrue(PairingCrypto.isHex64(hostIdA))
        assertFalse(PairingCrypto.isHex64(hostIdA.uppercase()))
        assertFalse(PairingCrypto.isHex64(hostIdA.dropLast(1)))
        assertTrue(PairingCrypto.isSessionId(sessionId))
        assertFalse(PairingCrypto.isSessionId("zzzz"))
    }

    // --- Certificates + trust managers -------------------------------------

    @Test
    fun certificatePemRoundTripAndHashes() {
        val parsed = HostTls.parseCertPem(certAPem)
        assertNotNull(parsed)
        assertEquals(hostIdA, HostTls.spkiSha256Hex(parsed!!))
        assertEquals(hostIdA, HostTls.sha256Hex(HostTls.spkiDer(parsed)))
        assertEquals(certAPem, HostTls.certToPem(parsed))
        assertEquals(hostIdB, HostTls.spkiSha256Hex(certB))
        assertEquals(hostIdC, HostTls.spkiSha256Hex(certC))
        assertNull(HostTls.parseCertPem("not a cert"))
        assertNull(HostTls.parseCertPem(""))
        assertTrue(HostTls.isValidAt(parsed, fixed2026))
        assertTrue(HostTls.isValidAt(certB, fixed2026))
        assertFalse(HostTls.isValidAt(parsed, fixed2037))
        assertFalse(HostTls.isValidAt(certC, fixed2026))
    }

    @Test
    fun pinnedTrustManagerAcceptsOnlyPinnedValidCertificate() {
        val tm = PinnedTrustManager(hostIdA, clock = { fixed2026 })
        tm.checkServerTrusted(arrayOf(certA), "ECDHE_ECDSA")

        val mismatch = assertThrows(HostIdentityCertificateException::class.java) {
            tm.checkServerTrusted(arrayOf(certB), "ECDHE_ECDSA")
        }
        assertTrue(mismatch.mismatch)
        assertTrue(mismatch.message!!.contains("Host identity changed"))

        val expired = assertThrows(HostIdentityCertificateException::class.java) {
            PinnedTrustManager(hostIdA, clock = { fixed2037 })
                .checkServerTrusted(arrayOf(certA), "ECDHE_ECDSA")
        }
        assertFalse(expired.mismatch)
        assertTrue(expired.message!!.contains("Host certificate is expired or not yet valid"))

        assertThrows(CertificateException::class.java) {
            tm.checkServerTrusted(emptyArray<X509Certificate>(), "ECDHE_ECDSA")
        }
        assertThrows(CertificateException::class.java) {
            tm.checkClientTrusted(arrayOf(certA), "ECDHE_ECDSA")
        }
        assertEquals(0, tm.acceptedIssuers.size)
    }

    @Test
    fun observingTrustManagerRecordsValidCertAndRejectsExpired() {
        val observer = ObservingTrustManager(clock = { fixed2026 })
        assertNull(observer.observed)
        observer.checkServerTrusted(arrayOf(certA), "ECDHE_ECDSA")
        assertSame(certA, observer.observed)

        val expiredObserver = ObservingTrustManager(clock = { fixed2026 })
        val expired = assertThrows(CertificateException::class.java) {
            expiredObserver.checkServerTrusted(arrayOf(certC), "ECDHE_ECDSA")
        }
        assertTrue(expired is HostIdentityCertificateException)
        assertTrue(expired.message!!.contains("Host certificate is expired or not yet valid"))
        assertNull(expiredObserver.observed)
    }

    // --- Host URL rules ----------------------------------------------------

    @Test
    fun hostUrlNormalizationAndBaseUrl() {
        assertEquals("192.168.1.50", HostUrl.normalizeHost(" 192.168.1.50 "))
        assertEquals("192.168.1.50", HostUrl.normalizeHost("192.168.1.50:9000"))
        assertEquals("192.168.1.50", HostUrl.normalizeHost("https://192.168.1.50:9000/path?q=1"))
        assertEquals("example.com", HostUrl.normalizeHost("HTTPS://Example.COM/foo"))
        assertNull(HostUrl.normalizeHost("http://192.168.1.50"))
        assertNull(HostUrl.normalizeHost("https://user:pass@192.168.1.50"))
        assertNull(HostUrl.normalizeHost("https://user@192.168.1.50"))
        assertEquals("[::1]", HostUrl.normalizeHost("[::1]"))
        assertEquals("[::1]", HostUrl.normalizeHost("https://[::1]:9000/x"))
        assertEquals("[::1]", HostUrl.normalizeHost("[::1]:9000"))
        // Bare IPv6 literals are bracketed by parseEntry.
        assertEquals("[::1]", HostUrl.normalizeHost("::1"))
        assertNull(HostUrl.normalizeHost(""))
        assertNull(HostUrl.normalizeHost("   "))
        assertNull(HostUrl.normalizeHost("not a host"))
        assertNull(HostUrl.normalizeHost("https://"))

        assertEquals("https://192.168.1.50:9000", HostUrl.baseUrl("192.168.1.50", 9000))
        assertEquals("https://192.168.1.50:9000", HostUrl.baseUrl("192.168.1.50:1234", 9000))
        assertEquals(
            "https://192.168.1.50:9000",
            HostUrl.baseUrl("https://192.168.1.50:1234/x?y=1", 9000),
        )
        assertEquals("https://[::1]:9000", HostUrl.baseUrl("[::1]", 9000))
        assertEquals("https://[::1]:9000", HostUrl.baseUrl("https://[::1]:1234/x", 9000))

        for (bad in listOf("http://192.168.1.50", "", "not a host", "https://user@h")) {
            val e = assertThrows(HostIdentityException::class.java) {
                HostUrl.baseUrl(bad, 9000)
            }
            assertEquals(
                "Only https:// host URLs are allowed. Forget the host and pair again.",
                e.message,
            )
        }
    }

    @Test
    fun parseEntryExtractsInlineHostAndPort() {
        assertEquals(HostUrl.HostEntry("192.168.1.50", null), HostUrl.parseEntry("192.168.1.50"))
        assertEquals(HostUrl.HostEntry("192.168.1.50", 9443), HostUrl.parseEntry(" 192.168.1.50:9443 "))
        assertEquals(
            HostUrl.HostEntry("192.168.1.50", 9443),
            HostUrl.parseEntry("https://192.168.1.50:9443/path"),
        )
        assertEquals(HostUrl.HostEntry("192.168.1.50", null), HostUrl.parseEntry("https://192.168.1.50"))
        assertEquals(HostUrl.HostEntry("[::1]", 9443), HostUrl.parseEntry("[::1]:9443"))
        assertEquals(HostUrl.HostEntry("[::1]", null), HostUrl.parseEntry("::1"))
        assertEquals(HostUrl.HostEntry("[::1]", 9443), HostUrl.parseEntry("https://[::1]:9443/x"))
        assertEquals(HostUrl.HostEntry("[::1]", null), HostUrl.parseEntry("https://[::1]"))
        assertNull(HostUrl.parseEntry("http://192.168.1.50"))
        assertNull(HostUrl.parseEntry("http://192.168.1.50:9443"))
        assertNull(HostUrl.parseEntry("https://user:pass@192.168.1.50"))
        assertNull(HostUrl.parseEntry("https://user@192.168.1.50"))
        assertNull(HostUrl.parseEntry(""))
        assertNull(HostUrl.parseEntry("https://"))
        // normalizeHost drops the inline port and keeps the canonical host.
        assertEquals("192.168.1.50", HostUrl.normalizeHost("192.168.1.50:9443"))
        assertEquals("192.168.1.50", HostUrl.normalizeHost("https://192.168.1.50:9443/path"))
        assertEquals("[::1]", HostUrl.normalizeHost("[::1]:9443"))
        assertEquals("[::1]", HostUrl.normalizeHost("https://[::1]:9443/path"))
    }

    // --- Legacy reconciliation policy + approval validation ----------------

    @Test
    fun pairedPolicyValues() {
        assertTrue(PairingPolicy.isPairedValue("192.168.1.50", 9000, hasToken = true, hasValidPin = true))
        assertTrue(PairingPolicy.isPairedValue("https://x", 9000, hasToken = true, hasValidPin = true))
        assertTrue(PairingPolicy.isPairedValue("192.168.1.50:9000", 9000, hasToken = true, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue("", 9000, hasToken = true, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue("   ", 9000, hasToken = true, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue(null, 9000, hasToken = true, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue("http://192.168.1.50", 9000, hasToken = true, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue("not a host", 9000, hasToken = true, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue("https://user@x", 9000, hasToken = true, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue("h", 0, hasToken = true, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue("h", 65536, hasToken = true, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue("h", 9000, hasToken = false, hasValidPin = true))
        assertFalse(PairingPolicy.isPairedValue("h", 9000, hasToken = true, hasValidPin = false))
    }

    @Test
    fun legacyPlanCases() {
        // Token + valid pin + legacy host with port: migrate to canonical host.
        assertEquals(
            PairingPolicy.LegacyPlan(false, false, "192.168.1.50", false),
            PairingPolicy.planLegacy(true, true, "192.168.1.50:9000"),
        )
        assertEquals(
            PairingPolicy.LegacyPlan(false, false, "192.168.1.50", false),
            PairingPolicy.planLegacy(true, true, "https://192.168.1.50"),
        )
        // Token + valid pin + http:// host: clear everything, fail closed.
        assertEquals(
            PairingPolicy.LegacyPlan(true, true, null, true),
            PairingPolicy.planLegacy(true, true, "http://192.168.1.50"),
        )
        // Token + valid pin + blank host: keep credentials, no clear.
        assertEquals(
            PairingPolicy.LegacyPlan(false, false, null, false),
            PairingPolicy.planLegacy(true, true, ""),
        )
        // Legacy token without pin: clear credentials + pin, migrate/clear host.
        assertEquals(
            PairingPolicy.LegacyPlan(true, true, "192.168.1.50", false),
            PairingPolicy.planLegacy(true, false, "192.168.1.50:9000"),
        )
        assertEquals(
            PairingPolicy.LegacyPlan(true, true, null, true),
            PairingPolicy.planLegacy(true, false, "http://x"),
        )
        // Orphan pin without token: clear pin, keep/migrate host.
        assertEquals(
            PairingPolicy.LegacyPlan(false, true, "h", false),
            PairingPolicy.planLegacy(false, true, "https://h"),
        )
        assertEquals(
            PairingPolicy.LegacyPlan(false, true, null, true),
            PairingPolicy.planLegacy(false, true, "http://h"),
        )
        // Neither stored: just migrate/clear host.
        assertEquals(
            PairingPolicy.LegacyPlan(false, false, "h", false),
            PairingPolicy.planLegacy(false, false, "https://h"),
        )
        assertEquals(
            PairingPolicy.LegacyPlan(false, false, null, false),
            PairingPolicy.planLegacy(false, false, "h"),
        )
        assertEquals(
            PairingPolicy.LegacyPlan(false, false, null, true),
            PairingPolicy.planLegacy(false, false, "http://h"),
        )
        assertEquals(
            PairingPolicy.LegacyPlan(false, false, null, false),
            PairingPolicy.planLegacy(false, false, "   "),
        )
    }

    @Test
    fun pairingApprovalValidation() {
        val pin = pinA
        fun approved(
            status: String = "approved",
            deviceId: String? = "dev1",
            token: String? = "tok1",
            hostId: String? = hostIdA,
            role: String? = "guest",
        ) = PairCompletePollResponse(
            status = status,
            session_id = sessionId,
            role = role,
            device_id = deviceId,
            token = token,
            name = "Pixel",
            host_id = hostId,
        )

        fun me(
            deviceId: String = "dev1",
            hostId: String = hostIdA,
            spki: String = hostIdA,
            role: String = "guest",
        ) = PairMeResponse(
            device_id = deviceId,
            name = "Pixel",
            role = role,
            scopes = listOf("transcribe"),
            host_id = hostId,
            spki_sha256 = spki,
            remote_output_allowed = false,
        )

        val ok = me()
        assertSame(ok, PairingApproval.validate(approved(), ok, pin))
        // A poll response without a role is accepted; a mismatched one is not.
        assertSame(ok, PairingApproval.validate(approved(role = null), ok, pin))
        for (mismatch in listOf(
            approved(role = "owner") to ok,
            approved() to me(role = "owner"),
        )) {
            val e = assertThrows(IllegalStateException::class.java) {
                PairingApproval.validate(mismatch.first, mismatch.second, pin)
            }
            assertEquals("Invalid pairing response", e.message)
        }

        for (bad in listOf(
            approved(hostId = hostIdB),
            approved(hostId = null),
        )) {
            val e = assertThrows(HostIdentityException::class.java) {
                PairingApproval.validate(bad, ok, pin)
            }
            assertEquals("Host identity did not match. Forget the host and pair again.", e.message)
        }
        for (badMe in listOf(
            me(deviceId = "other"),
            me(hostId = hostIdB),
            me(spki = hostIdB),
        )) {
            val e = assertThrows(HostIdentityException::class.java) {
                PairingApproval.validate(approved(), badMe, pin)
            }
            assertEquals("Host identity did not match. Forget the host and pair again.", e.message)
        }
        for (bad in listOf(
            approved(status = "pending"),
            approved(token = null),
            approved(token = "  "),
            approved(deviceId = null),
            approved(deviceId = " "),
        )) {
            val e = assertThrows(IllegalStateException::class.java) {
                PairingApproval.validate(bad, ok, pin)
            }
            assertEquals("Invalid pairing response", e.message)
        }
    }

    // --- Model decoding ----------------------------------------------------

    @Test
    fun pairingModelsDecode() {
        val begin = json.decodeFromString(
            PairBeginResponse.serializer(),
            """{"session_id":"$sessionId","claim_token":"claim123","role":"guest","host_id":"$hostIdA","host_nonce":"$hostNonce","host_eph_pub":"$hostEphPub"}""",
        )
        assertEquals(sessionId, begin.session_id)
        assertEquals("claim123", begin.claim_token)
        assertEquals("guest", begin.role)
        assertEquals(hostIdA, begin.host_id)
        assertEquals(hostNonce, begin.host_nonce)
        assertEquals(hostEphPub, begin.host_eph_pub)

        val pending = json.decodeFromString(
            PairCompletePollResponse.serializer(),
            """{"status":"pending","session_id":"$sessionId","role":"guest"}""",
        )
        assertEquals("pending", pending.status)
        assertEquals(sessionId, pending.session_id)
        assertEquals("guest", pending.role)
        assertNull(pending.device_id)
        assertNull(pending.token)
        assertNull(pending.name)
        assertNull(pending.host_id)

        val approved = json.decodeFromString(
            PairCompletePollResponse.serializer(),
            """{"status":"approved","device_id":"dev1","token":"tok1","name":"Pixel","role":"owner","host_id":"$hostIdA"}""",
        )
        assertEquals("approved", approved.status)
        assertEquals("dev1", approved.device_id)
        assertEquals("tok1", approved.token)
        assertEquals("Pixel", approved.name)
        assertEquals("owner", approved.role)
        assertEquals(hostIdA, approved.host_id)

        val me = json.decodeFromString(
            PairMeResponse.serializer(),
            """{"device_id":"dev1","name":"Pixel","role":"owner","scopes":["transcribe","remote_output"],"host_id":"$hostIdA","spki_sha256":"$hostIdA","remote_output_allowed":true}""",
        )
        assertEquals("dev1", me.device_id)
        assertEquals("Pixel", me.name)
        assertEquals("owner", me.role)
        assertEquals(listOf("transcribe", "remote_output"), me.scopes)
        assertEquals(hostIdA, me.host_id)
        assertEquals(hostIdA, me.spki_sha256)
        assertTrue(me.remote_output_allowed)

        val minimalMe = json.decodeFromString(
            PairMeResponse.serializer(),
            """{"device_id":"dev2","host_id":"$hostIdA"}""",
        )
        assertEquals("", minimalMe.name)
        assertEquals("guest", minimalMe.role)
        assertTrue(minimalMe.scopes.isEmpty())
        assertEquals("", minimalMe.spki_sha256)
        assertFalse(minimalMe.remote_output_allowed)

        val health = json.decodeFromString(
            HealthResponse.serializer(),
            """{"status":"ok","model":"parakeet","model_loaded":true,"host_id":"$hostIdA"}""",
        )
        assertEquals(hostIdA, health.host_id)
        val legacyHealth = json.decodeFromString(
            HealthResponse.serializer(),
            """{"status":"ok","model":"parakeet","model_loaded":true}""",
        )
        assertNull(legacyHealth.host_id)
    }

    @Test
    fun pairBeginRequestSerializesRoleEvenWithEncodeDefaultsOff() {
        // Matches SrsApi's Json configuration (encodeDefaults = false).
        val wire = Json {
            ignoreUnknownKeys = true
            encodeDefaults = false
        }
        val guestDefault = PairBeginRequest(
            device_name = "Pixel",
            platform = "android",
            phone_nonce = phoneNonce,
            phone_eph_pub = phoneEphPub,
        )
        assertEquals("guest", guestDefault.role)
        val guestJson = wire.encodeToString(PairBeginRequest.serializer(), guestDefault)
        assertTrue(guestJson.contains("\"role\":\"guest\""))

        val ownerJson = wire.encodeToString(
            PairBeginRequest.serializer(),
            guestDefault.copy(role = "owner"),
        )
        assertTrue(ownerJson.contains("\"role\":\"owner\""))
    }

    @Test
    fun httpExceptionReasonAndDetailMessage() {
        val structured = SrsApi.HttpException(
            "https://h/pair/complete",
            403,
            """{"detail":{"code":"pair_denied","message":"Host operator denied pairing"}}""",
        )
        assertEquals("pair_denied", structured.reason)
        assertEquals("Host operator denied pairing", structured.detailMessage)

        val codeOnly = SrsApi.HttpException("u", 409, """{"detail":{"code":"pair_not_claimed"}}""")
        assertEquals("pair_not_claimed", codeOnly.reason)
        assertEquals("pair_not_claimed", codeOnly.detailMessage)

        val messageOnly = SrsApi.HttpException("u", 403, """{"detail":{"message":"denied"}}""")
        assertNull(messageOnly.reason)
        assertEquals("denied", messageOnly.detailMessage)

        val legacyString = SrsApi.HttpException("u", 401, """{"detail":"Wrong PIN"}""")
        assertNull(legacyString.reason)
        assertEquals("Wrong PIN", legacyString.detailMessage)

        val plain = SrsApi.HttpException("u", 500, "Server busy")
        assertNull(plain.reason)
        assertNull(plain.detailMessage)
    }

    // --- Pinned HTTPS transport (loopback MockWebServer) -------------------

    @Test
    fun pinnedHealthChecksHostId() = runBlocking {
        val api = pinnedApi { pinA }
        withHttps(certAPem, keyAPem, { req ->
            if (req.path == "/health") {
                jsonResponse(200, healthBody(hostIdA))
            } else {
                jsonResponse(404, "{}")
            }
        }) { server ->
            val r = api.health("127.0.0.1", server.port)
            assertEquals(hostIdA, r.host_id)
            val req = server.takeRequest(2, TimeUnit.SECONDS)!!
            assertEquals("/health", req.path)
            assertEquals("GET", req.method)
            assertEquals(1, server.requestCount)
        }
        withHttps(certAPem, keyAPem, { _ -> jsonResponse(200, healthBody(hostIdB)) }) { server ->
            val e = expectThrow<HostIdentityException> { api.health("127.0.0.1", server.port) }
            assertEquals("Host identity changed. Forget the host and pair again.", e.message)
        }
        withHttps(certAPem, keyAPem, { _ ->
            jsonResponse(200, """{"status":"ok","model":"parakeet","model_loaded":true}""")
        }) { server ->
            val e = expectThrow<HostIdentityException> { api.health("127.0.0.1", server.port) }
            assertEquals("Host identity changed. Forget the host and pair again.", e.message)
        }
    }

    @Test
    fun pinnedTrustRejectsWrongPinAndExpiredCert() = runBlocking {
        val wrongPinApi = pinnedApi { pinB }
        withHttps(certAPem, keyAPem, { _ -> jsonResponse(200, healthBody(hostIdA)) }) { server ->
            val e = expectThrow<HostIdentityException> { wrongPinApi.health("127.0.0.1", server.port) }
            assertEquals("Host identity changed. Forget the host and pair again.", e.message)
            assertFalse(e.expired)
        }
        val expiredApi = pinnedApi { pinC }
        withHttps(certCPem, keyCPem, { _ -> jsonResponse(200, healthBody(hostIdC)) }) { server ->
            val e = expectThrow<HostIdentityException> { expiredApi.health("127.0.0.1", server.port) }
            assertTrue(e.message!!.contains("Host certificate is expired or not yet valid"))
            assertTrue(e.expired)
        }
    }

    @Test
    fun plainHttpServerIsNotAnIdentityFailure() = runBlocking {
        val api = pinnedApi { pinA }
        val server = MockWebServer()
        server.enqueue(
            MockResponse()
                .setResponseCode(200)
                .setHeader("Content-Type", "text/plain")
                .setBody("plain http")
        )
        server.start()
        try {
            // The API builds an https:// URL for the pinned client; the server
            // speaks plain HTTP, so the TLS handshake fails with an SSL error
            // that is NOT a certificate/trust identity failure.
            var thrown: Throwable? = null
            try {
                api.health("127.0.0.1", server.port)
            } catch (t: Throwable) {
                thrown = t
            }
            assertNotNull("Expected an IOException", thrown)
            assertTrue("Expected IOException, got $thrown", thrown is IOException)
            assertFalse("Unexpected HostIdentityException: $thrown", thrown is HostIdentityException)
        } finally {
            server.shutdown()
        }
    }

    @Test
    fun missingPinFailsClosedWithoutHttpRequest() = runBlocking {
        val api = pinnedApi { null }
        withHttps(certAPem, keyAPem, { _ -> jsonResponse(200, healthBody(hostIdA)) }) { server ->
            val e = expectThrow<HostIdentityException> { api.health("127.0.0.1", server.port) }
            assertEquals("Host is not paired. Forget the host and pair again.", e.message)
            assertEquals(0, server.requestCount)
        }
    }

    @Test
    fun pinnedClientDoesNotFollowRedirects() = runBlocking {
        val api = pinnedApi { pinA }
        withHttps(certAPem, keyAPem, { req ->
            if (req.path == "/health") {
                MockResponse().setResponseCode(302).setHeader("Location", "/other")
            } else {
                jsonResponse(200, healthBody(hostIdA))
            }
        }) { server ->
            val e = expectThrow<SrsApi.HttpException> { api.health("127.0.0.1", server.port) }
            assertEquals(302, e.code)
            assertEquals(1, server.requestCount)
            assertEquals("/health", server.takeRequest(2, TimeUnit.SECONDS)!!.path)
        }
    }

    @Test
    fun pinnedModeRejectsCleartextAndInvalidHosts() = runBlocking {
        val api = pinnedApi { pinA }
        withHttps(certAPem, keyAPem, { _ -> jsonResponse(200, healthBody(hostIdA)) }) { server ->
            for (bad in listOf("http://127.0.0.1", "127.0.0.1".let { "http://$it/path" }, "not a host")) {
                val e = expectThrow<HostIdentityException> { api.health(bad, server.port) }
                assertEquals(
                    "Only https:// host URLs are allowed. Forget the host and pair again.",
                    e.message,
                )
            }
            assertEquals(0, server.requestCount)
        }
    }

    @Test
    fun pairBeginPinsObservedCertificateAndDerivesSpki() = runBlocking {
        val api = pinnedApi { pinA }
        val claim = PairingCrypto.b64Url(ByteArray(32) { (it + 1).toByte() })
        val body =
            """{"session_id":"$sessionId","claim_token":"$claim","role":"guest","host_id":"$hostIdA","host_nonce":"$hostNonce","host_eph_pub":"$hostEphPub"}"""
        withHttps(certAPem, keyAPem, { req ->
            if (req.path == "/pair/begin") jsonResponse(200, body) else jsonResponse(404, "{}")
        }) { server ->
            val observed = api.pairBegin(
                host = "127.0.0.1",
                port = server.port,
                deviceName = "Pixel",
                platform = "android",
                phoneNonceB64 = phoneNonce,
                phoneEphPubB64 = phoneEphPub,
            )
            assertEquals(hostIdA, observed.pin.hostId)
            assertEquals(certAPem, observed.pin.certPem)
            assertEquals(
                PairingCrypto.b64Url(HostTls.spkiDer(certA)),
                observed.hostSpkiB64,
            )
            assertEquals(hostIdA, observed.response.host_id)
            val req = server.takeRequest(2, TimeUnit.SECONDS)!!
            assertEquals("/pair/begin", req.path)
            assertEquals("POST", req.method)
            val sent = req.body.readUtf8()
            assertTrue(sent.contains("\"device_name\":\"Pixel\""))
            assertTrue(sent.contains("\"platform\":\"android\""))
            assertTrue(sent.contains("\"phone_nonce\":\"$phoneNonce\""))
            assertTrue(sent.contains("\"phone_eph_pub\":\"$phoneEphPub\""))
            assertTrue(sent.contains("\"role\":\"guest\""))
            assertNull(req.getHeader("Authorization"))
        }
    }

    @Test
    fun pairBeginRejectsHostIdMismatch() = runBlocking {
        val api = pinnedApi { pinA }
        val claim = PairingCrypto.b64Url(ByteArray(32) { 3 })
        val body =
            """{"session_id":"$sessionId","claim_token":"$claim","role":"guest","host_id":"$hostIdB","host_nonce":"$hostNonce","host_eph_pub":"$hostEphPub"}"""
        withHttps(certAPem, keyAPem, { _ -> jsonResponse(200, body) }) { server ->
            val e = expectThrow<HostIdentityException> {
                api.pairBegin("127.0.0.1", server.port, "Pixel", "android", phoneNonce, phoneEphPub)
            }
            assertEquals("Host identity mismatch. Start pairing again.", e.message)
        }
    }

    @Test
    fun pairCompleteSasSendsClaimOnPinnedTls() = runBlocking {
        val api = pinnedApi { pinA }
        val claim = PairingCrypto.b64Url(ByteArray(32) { 7 })
        withHttps(certAPem, keyAPem, { req ->
            if (req.path == "/pair/complete") {
                jsonResponse(
                    200,
                    """{"status":"pending","session_id":"$sessionId","role":"guest"}""",
                )
            } else {
                jsonResponse(404, "{}")
            }
        }) { server ->
            val resp = api.pairCompleteSas("127.0.0.1", server.port, pinA, sessionId, claim)
            assertEquals("pending", resp.status)
            assertEquals(sessionId, resp.session_id)
            assertEquals("guest", resp.role)
            val req = server.takeRequest(2, TimeUnit.SECONDS)!!
            assertEquals("/pair/complete", req.path)
            assertEquals("POST", req.method)
            val sent = req.body.readUtf8()
            assertTrue(sent.contains("\"session_id\":\"$sessionId\""))
            assertTrue(sent.contains("\"claim_token\":\"$claim\""))
            assertNull(req.getHeader("Authorization"))
        }
    }

    @Test
    fun pairCompleteDeniedSurfacesStructuredDetail() = runBlocking {
        val api = pinnedApi { pinA }
        withHttps(certAPem, keyAPem, { _ ->
            jsonResponse(403, """{"detail":{"code":"pair_denied","message":"Host operator denied pairing"}}""")
        }) { server ->
            val e = expectThrow<SrsApi.HttpException> {
                api.pairCompleteSas("127.0.0.1", server.port, pinA, sessionId, "claim")
            }
            assertEquals(403, e.code)
            assertEquals("pair_denied", e.reason)
            assertEquals("Host operator denied pairing", e.detailMessage)
        }
    }

    @Test
    fun pairMeHappyPathAndUnauthorized() = runBlocking {
        val api = pinnedApi { pinA }
        withHttps(certAPem, keyAPem, { req ->
            if (req.path == "/pair/me") {
                jsonResponse(
                    200,
                    """{"device_id":"dev1","name":"Pixel","role":"guest","scopes":["transcribe"],"host_id":"$hostIdA","spki_sha256":"$hostIdA","remote_output_allowed":false}""",
                )
            } else {
                jsonResponse(404, "{}")
            }
        }) { server ->
            val me = api.pairMe("tok1", "127.0.0.1", server.port, pinA)
            assertEquals("dev1", me.device_id)
            assertEquals("Pixel", me.name)
            assertEquals("guest", me.role)
            assertEquals(listOf("transcribe"), me.scopes)
            assertEquals(hostIdA, me.host_id)
            assertEquals(hostIdA, me.spki_sha256)
            assertFalse(me.remote_output_allowed)
            val req = server.takeRequest(2, TimeUnit.SECONDS)!!
            assertEquals("/pair/me", req.path)
            assertEquals("GET", req.method)
            assertEquals("Bearer tok1", req.getHeader("Authorization"))
        }
        withHttps(certAPem, keyAPem, { _ ->
            jsonResponse(401, """{"detail":{"code":"invalid_token","message":"Bad token"}}""")
        }) { server ->
            val e = expectThrow<SrsApi.HttpException> {
                api.pairMe("tok1", "127.0.0.1", server.port, pinA)
            }
            assertEquals(401, e.code)
            assertEquals("invalid_token", e.reason)
            assertEquals("Bad token", e.detailMessage)
        }
    }

    // --- Helpers -----------------------------------------------------------

    private fun healthBody(hostId: String) =
        """{"status":"ok","model":"parakeet","model_loaded":true,"host_id":"$hostId"}"""

    private fun hex(bytes: ByteArray): String =
        bytes.joinToString("") { "%02x".format(it) }

    private fun pinnedApi(pinProvider: () -> HostPin?): SrsApi =
        SrsApi(lazy { plainClient() }, pinProvider = pinProvider)

    private fun plainClient(): OkHttpClient = OkHttpClient.Builder()
        .retryOnConnectionFailure(false)
        .connectTimeout(2, TimeUnit.SECONDS)
        .readTimeout(2, TimeUnit.SECONDS)
        .callTimeout(5, TimeUnit.SECONDS)
        .build()

    private fun jsonResponse(code: Int, body: String): MockResponse =
        MockResponse()
            .setResponseCode(code)
            .setHeader("Content-Type", "application/json")
            .setBody(body)

    private fun sslContextFor(certPem: String, keyPem: String): SSLContext {
        val cert = HostTls.parseCertPem(certPem)!!
        val key = privateKeyFromPem(keyPem)
        val ks = KeyStore.getInstance(KeyStore.getDefaultType())
        ks.load(null, null)
        val password = "testpass".toCharArray()
        ks.setKeyEntry("host", key, password, arrayOf(cert))
        val kmf = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm())
        kmf.init(ks, password)
        return SSLContext.getInstance("TLS").apply {
            init(kmf.keyManagers, null, null)
        }
    }

    private fun privateKeyFromPem(pem: String): PrivateKey {
        val b64 = pem.lineSequence()
            .map { it.trim() }
            .filter { it.isNotEmpty() && !it.startsWith("-----") }
            .joinToString("")
        val der = Base64.getDecoder().decode(b64)
        return KeyFactory.getInstance("EC").generatePrivate(PKCS8EncodedKeySpec(der))
    }

    private suspend fun <T> withHttps(
        certPem: String,
        keyPem: String,
        responder: (RecordedRequest) -> MockResponse,
        block: suspend (MockWebServer) -> T,
    ): T {
        val server = MockWebServer()
        server.useHttps(sslContextFor(certPem, keyPem).socketFactory, false)
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = responder(request)
        }
        server.start()
        try {
            return block(server)
        } finally {
            server.shutdown()
        }
    }

    private suspend inline fun <reified T : Throwable> expectThrow(
        block: suspend () -> Unit,
    ): T {
        try {
            block()
        } catch (e: Throwable) {
            if (e is T) return e
            throw e
        }
        fail("Expected ${T::class.java.simpleName}")
        throw AssertionError("unreachable")
    }
}
