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
) {
    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = false
        prettyPrint = false
    }

    /**
     * Longer upload timeouts for user-picked files. The host may return
     * asr_pending before inference finishes; this is not a transcription.
     */
    private val longClientLazy: Lazy<OkHttpClient> = lazy {
        clientLazy.value.newBuilder()
            .readTimeout(600, java.util.concurrent.TimeUnit.SECONDS)
            .writeTimeout(600, java.util.concurrent.TimeUnit.SECONDS)
            .callTimeout(3600, java.util.concurrent.TimeUnit.SECONDS)
            .build()
    }

    /** Normalize a user-entered host string to a URL with a scheme. */
    private fun normalize(host: String): String =
        host.trim().let { if (it.contains("://")) it else "http://$it" }

    /**
     * Returns the base URL with no trailing slash, e.g. http://192.168.1.5:9000.
     *
     * The user may enter a bare host ("192.168.1.5"), a host with a port
     * ("192.168.1.5:9000"), or a full URL ("http://192.168.1.5:9000/path").
     * We never blindly append ":port" (that would produce a double port when
     * the user already typed one); instead we parse any URL shape, then
     * rebuild it with the configured [port] and no path/trailing slash.
     */
    private fun baseUrl(host: String, port: Int): String {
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

    // --- /pair/complete ----------------------------------------------------
    /** Submit the PIN and persist the returned bearer token. */
    suspend fun pair(host: String, port: Int, pin: String, deviceName: String): PairCompleteResponse {
        val url = "${baseUrl(host, port)}/pair/complete"
        val body = json.encodeToString(
            PairCompleteRequest(pin = pin.uppercase().trim(), device_name = deviceName)
        ).toRequestBody(APPLICATION_JSON)
        val request = okhttp3.Request.Builder()
            .url(url)
            .post(body)
            .build()
        val resp = run(clientLazy.value, request, url)
        return json.decodeFromString(PairCompleteResponse.serializer(), resp)
    }

    // --- /health -----------------------------------------------------------
    /**
     * Poll connectivity. Throws on non-2xx (so [HealthMonitor] can tell a 401
     * apart from a network drop) and uses a short 5s timeout so a hung host
     * doesn't stall the poller. Transport errors and cancellation also propagate.
     */
    suspend fun health(host: String, port: Int): HealthResponse {
        val url = "${baseUrl(host, port)}/health"
        val req = okhttp3.Request.Builder().url(url).get().build()
        val resp = run(quickClient(), req, url)
        return json.decodeFromString(HealthResponse.serializer(), resp)
    }

    suspend fun health(token: String, host: String, port: Int): HealthResponse {
        val url = "${baseUrl(host, port)}/health"
        val req = okhttp3.Request.Builder()
            .url(url)
            .headers(authHeaders(token))
            .get()
            .build()
        val resp = run(quickClient(), req, url)
        return json.decodeFromString(HealthResponse.serializer(), resp)
    }

    /** A one-off client with 5s connect/read/write/call timeouts for /health. */
    private fun quickClient(): OkHttpClient =
        clientLazy.value.newBuilder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(5, TimeUnit.SECONDS)
            .writeTimeout(5, TimeUnit.SECONDS)
            .callTimeout(5, TimeUnit.SECONDS)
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
    ): AsrResponse = transcribeOn(
        client = clientLazy.value,
        media = AUDIO_OGG,
        token = token,
        host = host,
        port = port,
        audio = audio,
        outputDestination = outputDestination,
        textFilters = textFilters,
        requestId = requestId,
    )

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
    ): AsrResponse = transcribeOn(
        client = longClientLazy.value,
        media = (mediaType ?: AudioFormats.mediaTypeFor(audio.extension)).toMediaTypeOrNull(),
        token = token,
        host = host,
        port = port,
        audio = audio,
        outputDestination = outputDestination,
        textFilters = textFilters,
        requestId = requestId,
    )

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
        val resp = run(clientLazy.value, request, url)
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
        val resp = run(quickClient(), request, url)
        return json.decodeFromString(KeyResponse.serializer(), resp).status == "ok"
    }

    @Serializable
    data class KeyResponse(val status: String, val key: String = "")

    // --- Helpers -----------------------------------------------------------
    private fun authHeaders(token: String) =
        if (token.isBlank()) emptyMap<String, String>().toHeaders()
        else mapOf("Authorization" to "Bearer $token").toHeaders()

    /** Cancel only the local HTTP call, never assume accepted host work stopped. */
    private suspend fun run(client: OkHttpClient, req: okhttp3.Request, url: String): String =
        suspendCancellableCoroutine { continuation ->
            val call = client.newCall(req)
            continuation.invokeOnCancellation { call.cancel() }
            call.enqueue(object : okhttp3.Callback {
                override fun onFailure(call: okhttp3.Call, e: IOException) {
                    if (continuation.isActive) continuation.resumeWithException(e)
                }
                override fun onResponse(call: okhttp3.Call, response: okhttp3.Response) {
                    try {
                        val body = response.use { resp ->
                            val raw = resp.body?.string().orEmpty()
                            if (!resp.isSuccessful) {
                                throw HttpException(url, resp.code, raw, resp.header("Retry-After"))
                            }
                            raw
                        }
                        if (continuation.isActive) continuation.resume(body)
                    } catch (e: Exception) {
                        if (continuation.isActive) continuation.resumeWithException(e)
                    }
                }
            })
        }

    companion object {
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
    .build()
