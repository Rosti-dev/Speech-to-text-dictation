package com.srs.android.data

import kotlinx.serialization.json.Json
import kotlinx.serialization.Serializable
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import kotlinx.serialization.encodeToString
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.Headers.Companion.toHeaders
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.contentOrNull
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

/**
 * Single client to the SpeechRecognitionSystem public API surface.
 *
 * Endpoints used (see docs/api.md for the wire format):
 *  - POST /pair/complete  -> long-lived bearer token (this client stores it)
 *  - GET  /health         -> connectivity + model load state, public
 *  - POST /asr            -> multipart transcription with the bearer token
 *
 * The admin surface (loopback-only) is intentionally not used here.
 */
class SrsApi(
    private val clientLazy: Lazy<OkHttpClient>,
    /** Null only in the unpinned unit-test transport; production always pins. */
    private val pinProvider: (() -> HostPin?)?,
) {
    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = false
        prettyPrint = false
    }

    private val pinnedMode: Boolean get() = pinProvider != null

    // Pinned clients are cached by hostId + certPem. The lock is only held
    // while building a client, never across a network call.
    private val pinnedLock = Any()
    private var pinnedKey: String? = null
    private var pinnedCached: OkHttpClient? = null

    private fun pinnedClient(pin: HostPin): OkHttpClient {
        val key = pin.hostId + "\n" + pin.certPem
        synchronized(pinnedLock) {
            val cached = pinnedCached
            if (cached != null && pinnedKey == key) return cached
            val built = HostTls.buildPinnedClient(clientLazy.value, pin)
            pinnedKey = key
            pinnedCached = built
            return built
        }
    }

    /**
     * Base client + pin for the current mode. Pinned mode fails closed when no
     * valid host identity is stored; test mode returns the unpinned client.
     */
    private fun baseClient(): Pair<OkHttpClient, HostPin?> {
        val provider = pinProvider ?: return clientLazy.value to null
        val pin = provider() ?: throw HostIdentityException(
            "Host is not paired. Forget the host and pair again."
        )
        return pinnedClient(pin) to pin
    }

    /** Normalize a user-entered host string to a URL with a scheme (test transport only). */
    private fun normalize(host: String): String =
        host.trim().let { if (it.contains("://")) it else "http://$it" }

    /**
     * Returns the base URL with no trailing slash, e.g. https://192.168.1.5:9000.
     *
     * Paired mode uses [HostUrl.baseUrl] (HTTPS only, no cleartext fallback).
     * The unpinned unit-test transport keeps the old http:// behavior so the
     * loopback MockWebServer suites stay HTTP.
     */
    private fun baseUrl(host: String, port: Int): String {
        if (pinnedMode) return HostUrl.baseUrl(host, port)
        val parsed = normalize(host).toHttpUrlOrNull()
        return if (parsed != null) {
            parsed.newBuilder()
                .port(port)
                .encodedPath("/")
                .build()
                .toString()
                .trimEnd('/')
        } else {
            // Fallback: strip any scheme, existing port, and path, then append.
            val noScheme = host.substringAfter("://").substringBefore("/")
            val bare = noScheme.substringBefore(":")
            "http://$bare:$port".trimEnd('/')
        }
    }

    /**
     * Fail fast with a human-readable error when no host is configured.
     * Without this, an empty host string falls through URL building and
     * surfaces as OkHttp's cryptic `IllegalArgumentException: Invalid
     * URL host: ""`, which looks like a network failure.
     */
    private fun requireHost(host: String) {
        if (host.isBlank()) {
            throw IllegalStateException(
                "Host address is not set - configure it in Settings first."
            )
        }
    }

    // --- pairing v3 (method 3: matching code + host Allow, HTTPS only) -----
    /** Result of the bootstrap /pair/begin call plus the certificate pin. */
    data class PairBeginObserved(
        val response: PairBeginResponse,
        val pin: HostPin,
        val hostSpkiB64: String,
    )

    /**
     * POST /pair/begin on a fresh bootstrap TLS client: the self-signed host
     * certificate is accepted for this no-credential step only, and the pin is
     * derived from the exact leaf certificate observed on the connection.
     */
    suspend fun pairBegin(
        host: String,
        port: Int,
        deviceName: String,
        platform: String,
        phoneNonceB64: String,
        phoneEphPubB64: String,
        role: String = "guest",
    ): PairBeginObserved {
        val url = "${HostUrl.baseUrl(host, port)}/pair/begin"
        val observer = ObservingTrustManager()
        val client = HostTls.buildObservingClient(clientLazy.value, observer)
        val body = json.encodeToString(
            PairBeginRequest(
                device_name = deviceName,
                platform = platform,
                phone_nonce = phoneNonceB64,
                phone_eph_pub = phoneEphPubB64,
                role = role,
            )
        ).toRequestBody(APPLICATION_JSON)
        val request = okhttp3.Request.Builder()
            .url(url)
            .post(body)
            .build()
        val raw = runRaw(client, request, url)
        val resp = json.decodeFromString(PairBeginResponse.serializer(), raw.body)
        // OkHttp's Handshake.peerCertificates runs the chain through its
        // CertificateChainCleaner, which yields an empty list when the trust
        // manager reports no accepted issuers (our SPKI-pinning managers do,
        // by design). Fall back to the leaf recorded by the ObservingTrustManager
        // during this exact TLS handshake.
        val leaf = (raw.handshake?.peerCertificates?.firstOrNull() as? java.security.cert.X509Certificate)
            ?: observer.observed
            ?: throw HostIdentityException("Could not verify the host certificate. Pair again.")
        if (!HostTls.isValidAt(leaf, System.currentTimeMillis())) {
            throw HostIdentityException(
                "Host certificate is expired or not yet valid. Check the phone date and time, or forget the host and pair again.",
                expired = true,
            )
        }
        val pin = HostPin(HostTls.spkiSha256Hex(leaf), HostTls.certToPem(leaf))
        if (resp.host_id != pin.hostId) {
            throw HostIdentityException("Host identity mismatch. Start pairing again.")
        }
        val hostSpkiB64 = PairingCrypto.b64Url(HostTls.spkiDer(leaf))
        return PairBeginObserved(resp, pin, hostSpkiB64)
    }

    /** Mode A /pair/complete poll on the pinned TLS connection. */
    suspend fun pairCompleteSas(
        host: String,
        port: Int,
        pin: HostPin,
        sessionId: String,
        claimToken: String,
    ): PairCompletePollResponse {
        val url = "${HostUrl.baseUrl(host, port)}/pair/complete"
        val client = pinnedClient(pin)
        val body = json.encodeToString(
            PairCompleteSasRequest(session_id = sessionId, claim_token = claimToken)
        ).toRequestBody(APPLICATION_JSON)
        val request = okhttp3.Request.Builder()
            .url(url)
            .post(body)
            .build()
        val resp = run(client, request, url)
        return json.decodeFromString(PairCompletePollResponse.serializer(), resp)
    }

    /** GET /pair/me with the freshly minted device bearer on the pinned TLS connection. */
    suspend fun pairMe(token: String, host: String, port: Int, pin: HostPin): PairMeResponse {
        val url = "${HostUrl.baseUrl(host, port)}/pair/me"
        val client = pinnedClient(pin)
        val request = okhttp3.Request.Builder()
            .url(url)
            .headers(authHeaders(token))
            .get()
            .build()
        val resp = run(client, request, url)
        return json.decodeFromString(PairMeResponse.serializer(), resp)
    }

    // --- /health -----------------------------------------------------------
    /**
     * Poll connectivity. Throws on non-2xx (so [HealthMonitor] can tell a 401
     * apart from a network drop) and uses a short 5s timeout so a hung host
     * doesn't stall the poller. Transport errors and cancellation also propagate.
     * In paired mode the reported host_id must match the pinned identity.
     */
    suspend fun health(host: String, port: Int): HealthResponse = healthOn(null, host, port)

    suspend fun health(token: String, host: String, port: Int): HealthResponse =
        healthOn(token, host, port)

    private suspend fun healthOn(token: String?, host: String, port: Int): HealthResponse {
        val url = "${baseUrl(host, port)}/health"
        val (base, pin) = baseClient()
        val req = okhttp3.Request.Builder()
            .url(url)
            .apply { if (token != null) headers(authHeaders(token)) }
            .get()
            .build()
        val resp = run(quickClient(base), req, url)
        val decoded = json.decodeFromString(HealthResponse.serializer(), resp)
        if (pin != null) {
            if (decoded.host_id == null || decoded.host_id != pin.hostId) {
                throw HostIdentityException("Host identity changed. Forget the host and pair again.")
            }
        }
        return decoded
    }

    /** A one-off client with 5s connect/read/write/call timeouts for /health. */
    private fun quickClient(base: OkHttpClient): OkHttpClient =
        base.newBuilder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(5, TimeUnit.SECONDS)
            .writeTimeout(5, TimeUnit.SECONDS)
            .callTimeout(5, TimeUnit.SECONDS)
            .build()

    /** Longer upload timeouts for user-picked files (not a transcription). */
    private fun longClient(base: OkHttpClient): OkHttpClient =
        base.newBuilder()
            .readTimeout(600, TimeUnit.SECONDS)
            .writeTimeout(600, TimeUnit.SECONDS)
            .callTimeout(3600, TimeUnit.SECONDS)
            .build()

    // --- /asr --------------------------------------------------------------
    /**
     * Submit one audio file for transcription. Returns the parsed response.
     *
     * [outputDestination] defaults to "client" (its usual client value), which
     * sends no destination header so the host keeps the transcript on the API
     * response only. Passing OUTPUT_DESTINATION_HOST ("host") adds the
     * OUTPUT_DESTINATION_HEADER so the host ALSO pastes the transcript into its
     * active desktop window.
     *
     * [textFilters] adds TEXT_FILTERS_HEADER ("on") so the host runs its own
     * German-safe filler filter ("um" and "er" are always protected) over
     * the returned text. The host keeps this opt-in per request.
     *
     * [requestId] adds REQUEST_ID_HEADER: a stable id for ONE logical upload,
     * reused across transport retries of the same audio. The host then returns
     * the first result (and waits for an in-flight original) instead of
     * transcribing/pasting twice; explicit ids get a longer dedupe window than
     * content-hash matching alone.
     */
    suspend fun transcribe(
        token: String,
        host: String,
        port: Int,
        audio: File,
        outputDestination: String = "client",
        textFilters: Boolean = false,
        requestId: String? = null,
    ): AsrResponse {
        val base = baseClient().first
        return transcribeOn(
            client = base,
            media = AUDIO_OGG,
            token = token,
            host = host,
            port = port,
            audio = audio,
            outputDestination = outputDestination,
            textFilters = textFilters,
            requestId = requestId,
        )
    }

    /**
     * Transcribe a user-picked media file (audio or video container: mp4,
     * mkv, ogg, mp3, wav, …). The host decodes by content - libsndfile first,
     * then ffmpeg for video containers and everything else it understands.
     *
     * Same wire semantics as [transcribe], but on a client with much longer
     * timeouts - a long recording legally takes minutes to upload + infer.
     * [mediaType] is the multipart content type of the file part; it defaults
     * to the container's own type (see [AudioFormats.mediaTypeFor]).
     */
    suspend fun transcribeFile(
        token: String,
        host: String,
        port: Int,
        audio: File,
        outputDestination: String = "client",
        textFilters: Boolean = false,
        requestId: String? = null,
        mediaType: String? = null,
    ): AsrResponse {
        val base = baseClient().first
        return transcribeOn(
            client = longClient(base),
            media = (mediaType ?: AudioFormats.mediaTypeFor(audio.extension)).toMediaTypeOrNull(),
            token = token,
            host = host,
            port = port,
            audio = audio,
            outputDestination = outputDestination,
            textFilters = textFilters,
            requestId = requestId,
        )
    }

    /**
     * Shared /asr upload. [media] only affects the multipart content type; the
     * host decodes by content (soundfile, then ffmpeg fallback).
     */
    private suspend fun transcribeOn(
        client: OkHttpClient,
        media: okhttp3.MediaType?,
        token: String,
        host: String,
        port: Int,
        audio: File,
        outputDestination: String,
        textFilters: Boolean,
        requestId: String?,
    ): AsrResponse {
        requireHost(host)
        val url = "${baseUrl(host, port)}/asr"
        val filePart = MultipartBody.Part.createFormData(
            "file",
            audio.name,
            audio.asRequestBody(media)
        )
        val builder = MultipartBody.Builder().setType(MultipartBody.FORM)
            .addPart(filePart)
        // NOTE: the `language` form field is deliberately NOT sent. Most models
        // (parakeet) auto-detect; a fixed code would mislead when the user
        // switches languages mid-session. Only canary requires a language, and
        // this deployment doesn't use it.
        var headers = authHeaders(token)
        if (outputDestination == OUTPUT_DESTINATION_HOST) {
            headers = headers.newBuilder()
                .add(OUTPUT_DESTINATION_HEADER, OUTPUT_DESTINATION_HOST)
                .build()
        }
        if (textFilters) {
            headers = headers.newBuilder()
                .add(TEXT_FILTERS_HEADER, "on")
                .build()
        }
        if (!requestId.isNullOrBlank()) {
            headers = headers.newBuilder()
                .add(REQUEST_ID_HEADER, requestId)
                .build()
        }
        val request = okhttp3.Request.Builder()
            .url(url)
            .headers(headers)
            .post(builder.build())
            .build()
        val resp = run(client, request, url)
        // A successful HTTP status alone is not a transcript. Require a string
        // text field; a confirmed empty string is a valid no-speech result.
        val text = json.parseToJsonElement(resp).jsonObject["text"]
        if (text !is kotlinx.serialization.json.JsonPrimitive || !text.isString) {
            throw InvalidAsrResponse("Host returned no transcript text; audio retained")
        }
        return json.decodeFromString(AsrResponse.serializer(), resp)
    }

    // --- /client/logs ------------------------------------------------------
    /**
     * Ship EXACTLY ONE debug-log line to the host via `POST /client/logs`.
     *
     * The host writes a single JSON line per HTTP call, reading one
     * `level`/`message`/`detail`/`received_at` set. [metrics], when provided,
     * must be ONE valid JSON object string (the host does `json.loads` and
     * requires a `dict`); it is written to the device's `.quality.jsonl`.
     *
     * Callers (see [LogShipper]) must invoke this once per log line - never
     * batch multiple entries into a single call. Throws [HttpException] on a
     * non-2xx response so callers can back off and retry.
     */
    suspend fun sendLogs(
        token: String,
        deviceId: String,
        deviceName: String,
        appVersion: String,
        host: String,
        port: Int,
        entry: ClientLogEntry,
        metrics: String? = null,
    ): ClientLogResponse {
        val url = "${baseUrl(host, port)}/client/logs"
        val builder = MultipartBody.Builder().setType(MultipartBody.FORM)
            .addFormDataPart("device_id", deviceId)
            .addFormDataPart("device_name", deviceName)
            .addFormDataPart("app_version", appVersion)
            .addFormDataPart("level", entry.level)
            .addFormDataPart("message", entry.message)
        entry.detail?.let { builder.addFormDataPart("detail", it) }
        entry.receivedAt?.let {
            builder.addFormDataPart("received_at", it.toString())
        }
        if (!metrics.isNullOrBlank()) {
            builder.addFormDataPart("metrics", metrics)
        }
        val request = okhttp3.Request.Builder()
            .url(url)
            .headers(authHeaders(token))
            .post(builder.build())
            .build()
        val base = baseClient().first
        val resp = run(base, request, url)
        return json.decodeFromString(ClientLogResponse.serializer(), resp)
    }

    /** One debug-log line to ship to the host. */
    data class ClientLogEntry(
        val level: String,
        val message: String,
        val detail: String? = null,
        val receivedAt: Double? = null,
    )

    @Serializable
    data class ClientLogResponse(
        val status: String,
        val lines: Int = 0,
    )

    // --- /client/key (remote-mode virtual keys) ------------------------------
    /**
     * Forward ONE virtual key press ("space" | "backspace" | "enter") to the
     * host's active desktop window. Used by the IME when the dictation target
     * is the PC, so space/backspace/enter behave like remote-control keys.
     *
     * Key presses are user actions, not content: the host deliberately does
     * NOT deduplicate them (unlike /asr), so call this exactly once per actual
     * press. Runs on the quick client (5s) - a stale key press is worthless,
     * hence no retry. Returns true when the host accepted the key.
     */
    suspend fun sendKey(
        token: String,
        host: String,
        port: Int,
        key: String,
    ): Boolean {
        requireHost(host)
        val url = "${baseUrl(host, port)}/client/key"
        val builder = MultipartBody.Builder().setType(MultipartBody.FORM)
            .addFormDataPart("key", key)
        val request = okhttp3.Request.Builder()
            .url(url)
            .headers(authHeaders(token))
            .post(builder.build())
            .build()
        val base = baseClient().first
        val resp = run(quickClient(base), request, url)
        return json.decodeFromString(KeyResponse.serializer(), resp).status == "ok"
    }

    @Serializable
    data class KeyResponse(val status: String, val key: String = "")

    // --- Helpers -----------------------------------------------------------
    private fun authHeaders(token: String) =
        if (token.isBlank()) emptyMap<String, String>().toHeaders()
        else mapOf("Authorization" to "Bearer $token").toHeaders()

    /** Raw HTTP result; [handshake] carries the peer certificate seen on TLS. */
    private data class RawResponse(
        val code: Int,
        val body: String,
        val handshake: okhttp3.Handshake?,
    )

    /**
     * Map only certificate/trust failures to [HostIdentityException]. Walks the
     * cause chain because OkHttp wraps trust failures in SSLHandshakeException:
     * a [HostIdentityCertificateException] keeps its message and expired vs
     * mismatch classification, and SSLPeerUnverifiedException maps to the
     * generic identity message. Other SSL failures (plain HTTP server,
     * protocol/cipher mismatch) stay the original IOException so callers map
     * them to "cannot reach".
     */
    private fun classifyFailure(e: IOException): IOException {
        var c: Throwable? = e
        while (c != null) {
            if (c is HostIdentityCertificateException) {
                return HostIdentityException(
                    c.message ?: "Host identity could not be verified. Forget the host and pair again.",
                    e,
                    expired = !c.mismatch,
                )
            }
            if (c is javax.net.ssl.SSLPeerUnverifiedException) {
                return HostIdentityException(
                    "Host identity could not be verified. Forget the host and pair again.",
                    e,
                )
            }
            c = c.cause
        }
        return e
    }

    /** Cancel only the local HTTP call, never assume accepted host work stopped. */
    private suspend fun run(client: OkHttpClient, req: okhttp3.Request, url: String): String =
        runRaw(client, req, url).body

    private suspend fun runRaw(
        client: OkHttpClient,
        req: okhttp3.Request,
        url: String,
    ): RawResponse = suspendCancellableCoroutine { continuation ->
        val call = client.newCall(req)
        continuation.invokeOnCancellation { call.cancel() }
        call.enqueue(object : okhttp3.Callback {
            override fun onFailure(call: okhttp3.Call, e: IOException) {
                if (continuation.isActive) continuation.resumeWithException(classifyFailure(e))
            }
            override fun onResponse(call: okhttp3.Call, response: okhttp3.Response) {
                try {
                    val raw = response.use { resp ->
                        val rawBody = resp.body?.string().orEmpty()
                        if (!resp.isSuccessful) {
                            throw HttpException(url, resp.code, rawBody, resp.header("Retry-After"))
                        }
                        RawResponse(resp.code, rawBody, resp.handshake)
                    }
                    if (continuation.isActive) continuation.resume(raw)
                } catch (e: IOException) {
                    if (continuation.isActive) continuation.resumeWithException(classifyFailure(e))
                } catch (e: Exception) {
                    if (continuation.isActive) continuation.resumeWithException(e)
                }
            }
        })
    }

    companion object {
        /**
         * Unpinned HTTP transport for loopback MockWebServer unit tests only.
         * Production code must pass a pin provider so TLS identity is enforced.
         */
        fun forTests(clientLazy: Lazy<OkHttpClient>): SrsApi =
            SrsApi(clientLazy, pinProvider = null)

        /** Header the host reads on POST /asr to paste the transcript locally. */
        const val OUTPUT_DESTINATION_HEADER = "X-SpeechRecognitionSystem-Output-Destination"
        /** Value of OUTPUT_DESTINATION_HEADER that makes the host paste. */
        const val OUTPUT_DESTINATION_HOST = "host"
        /**
         * Opt-in header: when set to "on" the host runs its German-aware text
         * filters (filler words) over the returned transcript. Must match
         * src/api_server.py TEXT_FILTERS_HEADER.
         */
        const val TEXT_FILTERS_HEADER = "X-SpeechRecognitionSystem-Text-Filters"
        /**
         * Optional header carrying a stable id for ONE logical upload, reused
         * across transport retries. The host then dedupes exactly (longer TTL
         * than its content-hash fallback). Must match src/api_server.py
         * REQUEST_ID_HEADER.
         */
        const val REQUEST_ID_HEADER = "X-SpeechRecognitionSystem-Request-Id"

        private val APPLICATION_JSON = "application/json; charset=utf-8".toMediaType()
        // App recordings are MediaRecorder OGG/Opus. The host decodes it via
        // libsndfile or its ffmpeg fallback.
        private val AUDIO_OGG = "audio/ogg".toMediaTypeOrNull()
    }

    /** Raised when the server returns a non-2xx status. */
    class InvalidAsrResponse(message: String) : IOException(message)

    class HttpException(
        val url: String,
        val code: Int,
        val body: String,
        val retryAfter: String? = null,
    ) : IOException(
        if (body.isBlank()) "HTTP $code at $url" else "HTTP $code at $url: $body"
    ) {
        val reason: String? = try {
            Json.parseToJsonElement(body).jsonObject["detail"]?.jsonObject
                ?.get("code")?.jsonPrimitive?.contentOrNull
        } catch (_: Exception) { null }

        /**
         * Human-readable server detail: a plain string `detail`, or an object's
         * `message` fallback to its `code`. Null when the body has neither.
         */
        val detailMessage: String? = try {
            val detail = Json.parseToJsonElement(body).jsonObject["detail"]
            when {
                detail == null -> null
                detail is kotlinx.serialization.json.JsonPrimitive -> detail.contentOrNull
                else -> detail.jsonObject["message"]?.jsonPrimitive?.contentOrNull
                    ?: detail.jsonObject["code"]?.jsonPrimitive?.contentOrNull
            }
        } catch (_: Exception) { null }

        val retryable: Boolean get() = code == 429 || code == 503 || code in 500..599

        fun retryAfterMillis(nowMs: Long = System.currentTimeMillis()): Long? {
            val raw = retryAfter?.trim() ?: return null
            raw.toLongOrNull()?.let { return it.coerceIn(0, Long.MAX_VALUE / 1000) * 1000 }
            return try {
                (ZonedDateTime.parse(raw, DateTimeFormatter.RFC_1123_DATE_TIME)
                    .toInstant().toEpochMilli() - nowMs).coerceAtLeast(0)
            } catch (_: Exception) { null }
        }
    }
}

/**
 * A shared OkHttpClient configured with sane timeouts for LAN transcription.
 * Not a singleton on the Application object so callers can override timeouts.
 */
fun defaultHttpClient(): OkHttpClient = OkHttpClient.Builder()
    .connectTimeout(5, TimeUnit.SECONDS)
    .readTimeout(120, TimeUnit.SECONDS)  // uploads + transcribe
    .writeTimeout(60, TimeUnit.SECONDS)
    .callTimeout(150, TimeUnit.SECONDS)  // total cap; aborts hung chunks
    .retryOnConnectionFailure(true)
    .followRedirects(false)
    .followSslRedirects(false)
    .build()
