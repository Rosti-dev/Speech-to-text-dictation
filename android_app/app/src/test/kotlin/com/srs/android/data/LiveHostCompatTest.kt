package com.srs.android.data

import java.security.SecureRandom
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.X509TrustManager
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Assume.assumeTrue
import org.junit.Test

/**
 * Opt-in live compatibility check: drives the real Android pairing v3 client
 * code (SrsApi + HostTls + PairingSas + PairingApproval) against a running
 * host HTTPS server, using the host's admin surface as the operator.
 *
 * Skipped unless VOXNOTE_LIVE_HOST is set to the public HTTPS base URL
 * (for example https://127.0.0.1:19443) and the process can reach the host's
 * loopback-only admin routes on the same origin (standalone `run.py --api`
 * mode) or VOXNOTE_LIVE_ADMIN (defaults to VOXNOTE_LIVE_HOST).
 */
class LiveHostCompatTest {
    private val json = Json { ignoreUnknownKeys = true }

    private fun trustAllClient(): OkHttpClient {
        val tm = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {}
            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {}
            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        }
        val ctx = SSLContext.getInstance("TLS")
        ctx.init(null, arrayOf(tm), SecureRandom())
        return OkHttpClient.Builder()
            .sslSocketFactory(ctx.socketFactory, tm)
            .hostnameVerifier { _, _ -> true }
            .connectTimeout(3, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .callTimeout(30, TimeUnit.SECONDS)
            .build()
    }

    private fun adminCall(
        client: OkHttpClient,
        method: String,
        url: String,
        body: String? = null,
    ): Pair<Int, String> {
        val b = Request.Builder().url(url)
        when (method) {
            "POST" -> b.post((body ?: "{}").toRequestBody("application/json; charset=utf-8".toMediaType()))
            "DELETE" -> b.delete()
            else -> b.get()
        }
        client.newCall(b.build()).execute().use { r ->
            return r.code to (r.body?.string() ?: "")
        }
    }

    private fun hostComponents(base: String): Pair<String, Int> {
        val rest = base.substringAfter("://")
        val authority = rest.substringBefore("/")
        val host = authority.substringBefore(":")
        val port = authority.substringAfter(":", "443").toIntOrNull() ?: 443
        return host to port
    }

    @Test
    fun androidPairingV3WorksAgainstLiveHostServer() = runBlocking {
        val base = System.getenv("VOXNOTE_LIVE_HOST")?.trim()?.trimEnd('/')
        assumeTrue("VOXNOTE_LIVE_HOST not set", !base.isNullOrBlank())
        val adminBase = System.getenv("VOXNOTE_LIVE_ADMIN")?.trim()?.trimEnd('/') ?: base!!
        val (host, port) = hostComponents(base!!)
        val admin = trustAllClient()
        val pinHolder = arrayOfNulls<HostPin>(1)
        val api = SrsApi(
            clientLazy = lazy {
                OkHttpClient.Builder()
                    .retryOnConnectionFailure(false)
                    .connectTimeout(3, TimeUnit.SECONDS)
                    .readTimeout(15, TimeUnit.SECONDS)
                    .build()
            },
            pinProvider = { pinHolder[0] },
        )

        // 1. Host operator starts a session on the admin surface (owner role).
        val (startCode, startBody) = adminCall(admin, "POST", "$adminBase/pair/start", """{"role":"owner"}""")
        assertEquals("pair/start: $startBody", 200, startCode)
        val startObj = json.parseToJsonElement(startBody).jsonObject
        val sessionId = startObj["session_id"]!!.jsonPrimitive.content
        val role = startObj["role"]?.jsonPrimitive?.contentOrNull ?: "owner"

        // 2. Phone: fresh P-256 key + nonce, POST /pair/begin over unpinned bootstrap.
        val nonceB64 = PairingCrypto.b64Url(PairingCrypto.randomNonce16())
        val ephB64 = PairingCrypto.b64Url(PairingCrypto.generateP256SpkiDer())
        val observed = api.pairBegin(host, port, "AndroidCompatTest", "android", nonceB64, ephB64)
        val begin = observed.response
        assertEquals(sessionId, begin.session_id)
        assertEquals(role, begin.role)
        assertEquals(observed.pin.hostId, begin.host_id)
        assertTrue(begin.claim_token.isNotBlank())
        assertNotNull(PairingCrypto.b64UrlDecodeCanonical(begin.host_nonce))
        assertNotNull(PairingCrypto.b64UrlDecodeCanonical(begin.host_eph_pub))

        // 3. Local SAS code must equal the code the host operator sees.
        val localCode = PairingSas.compute(
            sessionId = begin.session_id,
            role = begin.role,
            phoneNonceB64 = nonceB64,
            hostNonceB64 = begin.host_nonce,
            phoneEphPubB64 = ephB64,
            hostEphPubB64 = begin.host_eph_pub,
            hostSpkiB64 = observed.hostSpkiB64,
        )
        val (s1Code, s1Body) = adminCall(admin, "GET", "$adminBase/pair/session/$sessionId")
        assertEquals("session status: $s1Body", 200, s1Code)
        val s1 = json.parseToJsonElement(s1Body).jsonObject
        assertEquals("claimed", s1["state"]?.jsonPrimitive?.contentOrNull)
        assertEquals(localCode, s1["code"]?.jsonPrimitive?.contentOrNull)
        assertEquals(observed.pin.hostId, s1["host_id"]?.jsonPrimitive?.contentOrNull ?: observed.pin.hostId)

        // 4. Codes match -> poll /pair/complete (pending) -> phone_confirmed on host.
        val pending = api.pairCompleteSas(host, port, observed.pin, begin.session_id, begin.claim_token)
        assertEquals("pending", pending.status)
        val (_, s2Body) = adminCall(admin, "GET", "$adminBase/pair/session/$sessionId")
        val s2 = json.parseToJsonElement(s2Body).jsonObject
        assertEquals("phone_confirmed", s2["state"]?.jsonPrimitive?.contentOrNull)

        // 5. Operator clicks Allow, phone poll returns approved.
        val (decCode, decBody) = adminCall(
            admin,
            "POST",
            "$adminBase/pair/session/$sessionId/decision",
            """{"allow":true}""",
        )
        assertEquals("decision: $decBody", 200, decCode)
        val approved = api.pairCompleteSas(host, port, observed.pin, begin.session_id, begin.claim_token)
        assertEquals("approved", approved.status)
        assertEquals(observed.pin.hostId, approved.host_id)
        val token = approved.token
        assertTrue(!token.isNullOrBlank())

        // 6. Mandatory /pair/me over pinned TLS and identity validation.
        val me = api.pairMe(token!!, host, port, observed.pin)
        val validated = PairingApproval.validate(approved, me, observed.pin)
        assertEquals("owner", validated.role)
        assertTrue(validated.scopes.contains("transcribe"))
        assertTrue(validated.scopes.contains("remote_output"))

        // 7. Pinned /health with the new token (host_id matches, 401 for bad token).
        pinHolder[0] = observed.pin
        val health = api.health(token, host, port)
        assertEquals(observed.pin.hostId, health.host_id)
        try {
            api.health("definitely-not-a-valid-token", host, port)
            fail("expected 401 for an invalid bearer")
        } catch (e: SrsApi.HttpException) {
            assertEquals(401, e.code)
        }

        // 8. Wrong claim token is rejected without side effects.
        val (wCode, _) = adminCall(admin, "DELETE", "$adminBase/pair/devices/${validated.device_id}")
        assertTrue(wCode == 200 || wCode == 204 || wCode == 404)
        println("LIVE_COMPAT_OK host_id=${observed.pin.hostId} code=$localCode role=${validated.role} scopes=${validated.scopes}")
    }

    @Test
    fun androidWrongClaimTokenIsRejectedByLiveHost() = runBlocking {
        val base = System.getenv("VOXNOTE_LIVE_HOST")?.trim()?.trimEnd('/')
        assumeTrue("VOXNOTE_LIVE_HOST not set", !base.isNullOrBlank())
        val adminBase = System.getenv("VOXNOTE_LIVE_ADMIN")?.trim()?.trimEnd('/') ?: base!!
        val (host, port) = hostComponents(base!!)
        val admin = trustAllClient()
        val api = SrsApi(
            clientLazy = lazy {
                OkHttpClient.Builder().retryOnConnectionFailure(false)
                    .connectTimeout(3, TimeUnit.SECONDS).readTimeout(10, TimeUnit.SECONDS).build()
            },
            pinProvider = { null },
        )
        val (_, startBody) = adminCall(admin, "POST", "$adminBase/pair/start", """{"role":"guest"}""")
        val sessionId = json.parseToJsonElement(startBody).jsonObject["session_id"]!!.jsonPrimitive.content
        val nonceB64 = PairingCrypto.b64Url(PairingCrypto.randomNonce16())
        val ephB64 = PairingCrypto.b64Url(PairingCrypto.generateP256SpkiDer())
        val observed = api.pairBegin(host, port, "AndroidCompatTest", "android", nonceB64, ephB64)
        try {
            api.pairCompleteSas(host, port, observed.pin, sessionId, "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
            fail("expected pair_invalid_claim")
        } catch (e: SrsApi.HttpException) {
            assertEquals(403, e.code)
            assertEquals("pair_invalid_claim", e.reason)
        }
        // Best-effort cleanup: deny the still-claimed session.
        adminCall(admin, "POST", "$adminBase/pair/session/$sessionId/decision", """{"allow":false}""")
        Unit
    }
}
