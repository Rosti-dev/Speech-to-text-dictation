package com.srs.android.data

import com.srs.android.audio.AudioChunker
import com.srs.android.audio.AudioSourceSelector
import com.srs.android.audio.CallAudioRoute
import com.srs.android.audio.RecordingPipeline
import com.srs.android.audio.RecordingSource
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.media.MediaRecorder
import java.io.File
import java.util.UUID
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.flow.first
import kotlinx.serialization.json.Json
import okhttp3.OkHttpClient
import okhttp3.Headers
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okhttp3.mockwebserver.SocketPolicy
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** Loopback mocks only: no microphone, PC key injection, GPU or real host. */
class AsrReliabilityTest {
    @get:Rule val temp = TemporaryFolder()

    private class Exchange(headers: Headers) {
        class RequestHeaders(private val headers: Headers) {
            fun getFirst(name: String): String? = headers[name]
        }
        val requestHeaders = RequestHeaders(headers)
        var response = MockResponse()
        fun close() { response = MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
    }

    private class Host(private val responder: (Exchange, Int) -> Unit) : AutoCloseable {
        val requests = CopyOnWriteArrayList<Map<String, String>>()
        val bodies = CopyOnWriteArrayList<String>()
        private val server = MockWebServer().apply {
            dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    bodies.add(request.body.readUtf8())
                    requests.add(request.headers.toMultimap().mapKeys { it.key.lowercase() }.mapValues { it.value.first() })
                    val exchange = Exchange(request.headers)
                    responder(exchange, requests.size)
                    return exchange.response
                }
            }
            start()
        }
        val port: Int get() = server.port
        val target: JobTarget get() = JobTarget("paired-host", "127.0.0.1", port, "host", true, listOf("localhost"))
        override fun close() { server.shutdown() }
    }

    private fun reply(exchange: Exchange, code: Int, body: String, retryAfter: String? = null) {
        exchange.response = MockResponse().setResponseCode(code).setHeader("Content-Type", "application/json").setBody(body)
        retryAfter?.let { exchange.response.setHeader("Retry-After", it) }
    }

    private fun api(): SrsApi = SrsApi.forTests(lazy {
        OkHttpClient.Builder().retryOnConnectionFailure(false)
            .connectTimeout(1, TimeUnit.SECONDS).readTimeout(3, TimeUnit.SECONDS).build()
    })
    private fun imported(store: PendingStore, target: JobTarget, name: String = "meeting.mp3") =
        "mock audio bytes".byteInputStream().use { store.importAudio(it, name, target) }

    /**
     * Existing tests exercise the pre-gate happy paths (many with host
     * targets), so they explicitly opt in here. Gate tests call the real
     * member function with `allowHostOutput = false`.
     */
    @Suppress("EXTENSION_SHADOWED_BY_MEMBER")
    private suspend fun PendingStore.process(
        item: PendingStore.PendingItem,
        api: SrsApi,
        token: String,
        route: JobTarget,
        allowHostOutput: Boolean = true,
        manual: Boolean = false,
        persist: suspend (AudioJob, String) -> Unit,
        onRetry: (Int, String) -> Unit = { _, _ -> },
        now: () -> Long = System::currentTimeMillis,
        wait: suspend (Long) -> Unit = { delay(it) },
    ): PendingStore.Outcome = process(
        item, api, token, route, allowHostOutput, manual, persist, onRetry, now, wait,
    )

    @Test fun pendingThenSuccessKeepsScopeAndProcessesLocallyOnce() = runBlocking {
        Host { exchange, n ->
            if (n <= 2) reply(exchange, 503, """{"detail":{"code":"asr_pending","message":"still processing"}}""", "2")
            else reply(exchange, 200, """{"text":"äh er um acht Uhr","duplicate":true}""")
        }.use { host ->
            val store = PendingStore(temp.newFolder())
            val item = imported(store, host.target)
            var clock = 1_000L
            val waits = mutableListOf<Long>()
            val texts = mutableListOf<String>()
            val result = store.process(item, api(), "secret-token", host.target.copy(destination = "phone", textFilters = false),
                persist = { _, text -> texts.add(text) }, now = { clock }, wait = { waits.add(it); clock += it })
            assertTrue(result is PendingStore.Outcome.Completed)
            assertEquals(listOf("er um acht Uhr"), texts)
            assertEquals(3, host.requests.size)
            host.requests.forEach { headers ->
                assertEquals(item.requestId, headers[SrsApi.REQUEST_ID_HEADER.lowercase()])
                assertEquals("host", headers[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()])
                assertEquals("on", headers[SrsApi.TEXT_FILTERS_HEADER.lowercase()])
            }
            assertTrue(waits.all { it >= 2_000L })
            assertFalse(host.bodies.any { it.contains("name=\"language\"") })
            assertFalse(item.file.exists())
            assertTrue(store.list().isEmpty())
            assertTrue(store.process(item, api(), "secret-token", host.target,
                persist = { _, text -> texts.add(text) }) is PendingStore.Outcome.AlreadyCompleted)
            assertEquals(1, texts.size)
            assertFalse(File(store.dir, "job_${item.requestId}.json").readText().contains("secret-token"))
        }
    }

    @Test fun lostResponseRestartAndManualAutomaticRetryKeepOriginalId() = runBlocking {
        Host { exchange, n ->
            when {
                n == 1 -> exchange.close() // Accepted work, response lost.
                n <= 3 -> reply(exchange, 503, """{"detail":{"code":"asr_pending"}}""", "1")
                else -> reply(exchange, 200, """{"text":"Recovered","duplicate":true}""")
            }
        }.use { host ->
            val dir = temp.newFolder()
            val firstStore = PendingStore(dir)
            val item = imported(firstStore, host.target)
            val first = firstStore.process(item, api(), "token", host.target,
                persist = { _, _ -> fail("No transcript before a successful response") }, now = { 1_000L }, wait = {})
            assertTrue(first is PendingStore.Outcome.Retained)
            assertTrue(item.file.exists())
            val restarted = PendingStore(dir)
            val recovered = restarted.list().single()
            assertEquals(item.requestId, recovered.requestId)
            var commits = 0
            assertTrue(restarted.process(recovered, api(), "token", host.target, manual = true,
                persist = { _, _ -> commits++ }, now = { Long.MAX_VALUE / 2 }) is PendingStore.Outcome.Completed)
            assertTrue(restarted.process(recovered, api(), "token", host.target,
                persist = { _, _ -> commits++ }) is PendingStore.Outcome.AlreadyCompleted)
            assertEquals(1, commits)
            assertTrue(host.requests.all { it[SrsApi.REQUEST_ID_HEADER.lowercase()] == item.requestId })
        }
    }

    @Test fun cancellationPropagatesAndReleasesOwnerWithoutDeletingAudio() = runBlocking {
        val accepted = CountDownLatch(1)
        val release = CountDownLatch(1)
        Host { exchange, n ->
            if (n == 1) { accepted.countDown(); release.await(30, TimeUnit.SECONDS) }
            runCatching { reply(exchange, 200, """{"text":"done"}""") }
        }.use { host ->
            val store = PendingStore(temp.newFolder())
            val item = imported(store, host.target)
            val work = async(Dispatchers.IO) { store.process(item, api(), "token", host.target, persist = { _, _ -> }) }
            assertTrue(withContext(Dispatchers.IO) { accepted.await(15, TimeUnit.SECONDS) })
            assertTrue(store.process(item, api(), "token", host.target, persist = { _, _ -> }) is PendingStore.Outcome.Busy)
            assertFalse(store.delete(item))
            work.cancelAndJoin()
            assertTrue(work.isCancelled)
            assertFalse(PendingStore.sweepLock.get())
            assertTrue(item.file.exists())
            assertEquals(item.requestId, PendingStore(store.dir).list().single().requestId)
            release.countDown()
        }
    }

    @Test fun retryAfterBeyondForegroundBudgetIsPersistedAndManualCannotBypassIt() = runBlocking {
        Host { exchange, _ -> reply(exchange, 503, """{"detail":{"code":"host_stopping"}}""", "120") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val item = imported(store, host.target)
            assertTrue(store.process(item, api(), "token", host.target, persist = { _, _ -> fail() },
                now = { 1_000L }, wait = { fail("Long server delay should park the job") }) is PendingStore.Outcome.Retained)
            assertTrue(store.get(item.requestId)!!.job.nextAttemptAtMs >= 121_000L)
            store.process(item, api(), "token", host.target, manual = true, persist = { _, _ -> fail() }, now = { 2_000L })
            assertEquals(1, host.requests.size)
        }
    }

    @Test fun busy503And429BackOffButPermanentAndAuthErrorsDoNotLoop() = runBlocking {
        for (code in listOf(503, 429, 400, 401, 403, 409, 413, 415, 422)) {
            Host { exchange, _ -> reply(exchange, code, """{"detail":{"code":"queue_full"}}""", "3") }.use { host ->
                val store = PendingStore(temp.newFolder())
                val item = imported(store, host.target)
                val waits = mutableListOf<Long>()
                val result = store.process(item, api(), "token", host.target, persist = { _, _ -> fail() },
                    now = { 1_000L }, wait = { waits.add(it) })
                assertTrue(result is PendingStore.Outcome.Retained)
                assertTrue(item.file.exists())
                val transient = code == 503 || code == 429
                assertEquals(if (transient) 3 else 1, host.requests.size)
                assertEquals(transient, store.get(item.requestId)!!.job.automaticRetry)
                assertTrue(waits.all { it >= 3_000L })
                if (code == 401 || code == 403) assertTrue((result as PendingStore.Outcome.Retained).message.contains("Authentication"))
            }
        }
    }

    @Test fun structuredHostReasonsAndGeneric503AreNeverTranscriptText() = runBlocking {
        for (reason in listOf("asr_pending", "queue_full", "model_not_ready", "host_stopping", "job_invalidated", "generic")) {
            Host { exchange, _ -> reply(exchange, 503, if (reason == "generic") "Server busy"
                else """{"detail":{"code":"$reason"}}""") }.use { host ->
                val store = PendingStore(temp.newFolder())
                val item = imported(store, host.target)
                assertTrue(store.process(item, api(), "token", host.target, persist = { _, _ -> fail() },
                    wait = {}) is PendingStore.Outcome.Retained)
                assertTrue(item.file.exists())
            }
        }
    }

    @Test fun successfulStatusObjectIsRejectedButEmptyTextIsConfirmedSuccess() = runBlocking {
        for (body in listOf("""{"status":"asr_pending"}""", """{"text":false}""", """{"text":null}""", """{"text":""}""")) {
            Host { exchange, _ -> reply(exchange, 200, body) }.use { host ->
                val store = PendingStore(temp.newFolder())
                val item = imported(store, host.target)
                var commits = 0
                val result = store.process(item, api(), "token", host.target, persist = { _, _ -> commits++ })
                val emptySuccess = body == """{"text":""}"""
                assertEquals(emptySuccess, result is PendingStore.Outcome.Completed)
                // A confirmed no-speech result has nothing to write to History;
                // the job is still completed and the audio released.
                assertEquals(0, commits)
                assertEquals(!emptySuccess, item.file.exists())
            }
        }
    }

    @Test fun localHistoryFailureRetainsSuccessAndDoesNotRepostToHost() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"speech"}""") }.use { host ->
            val dir = temp.newFolder()
            val store = PendingStore(dir)
            val item = imported(store, host.target)
            assertTrue(store.process(item, api(), "token", host.target,
                persist = { _, _ -> throw java.io.IOException("disk full") }) is PendingStore.Outcome.Retained)
            assertTrue(item.file.exists())
            assertNotNull(store.get(item.requestId)!!.job.response)
            val restarted = PendingStore(dir)
            assertTrue(restarted.process(item, api(), "token", host.target,
                persist = { _, _ -> }) is PendingStore.Outcome.Completed)
            assertEquals(1, host.requests.size)
        }
    }

    @Test fun rePairingBlocksUploadAndUntrustedAddressDoesNotReceiveCredentials() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"safe"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val item = imported(store, host.target)
            assertTrue(store.process(item, api(), "token", host.target.copy(hostIdentity = "different-host"),
                persist = { _, _ -> fail() }) is PendingStore.Outcome.Retained)
            assertEquals(0, host.requests.size)
            assertTrue(store.process(item, api(), "token", host.target.copy(host = "untrusted.invalid"),
                persist = { _, _ -> }) is PendingStore.Outcome.Completed)
            assertEquals(1, host.requests.size) // Saved original route, not arbitrary Settings host.
        }
    }

    @Test fun trustedLanVpnAliasPreservesScope() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"same host"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val item = imported(store, host.target)
            assertTrue(store.process(item, api(), "token", host.target.copy(host = "localhost", port = 1),
                persist = { _, _ -> }) is PendingStore.Outcome.Completed)
            assertEquals(item.requestId, host.requests.single()[SrsApi.REQUEST_ID_HEADER.lowercase()])
        }
    }

    @Test fun moreThanFiftyRecordingsAreRetainedWithUniqueIds() {
        val store = PendingStore(temp.newFolder())
        val target = JobTarget("paired-host", "127.0.0.1", 9000, "phone", false)
        val items = (1..60).map { imported(store, target) }
        assertEquals(60, store.list().size)
        assertEquals(60, items.map { it.requestId }.distinct().size)
        assertTrue(items.all { it.file.exists() })
    }

    @Test fun migrationCollisionPreservesBothDifferentFilesAndStableIds() {
        val dir = temp.newFolder()
        val legacy = temp.newFolder()
        val name = "pending_1000_host.ogg"
        File(dir, name).writeText("newer different audio")
        File(legacy, name).writeText("older audio")
        val target = JobTarget("paired-host", "127.0.0.1", 9000, "phone", true)
        val store = PendingStore(dir, legacy)
        store.migrateIfNeeded(target)
        val first = store.list()
        assertEquals(2, first.size)
        assertEquals(setOf("newer different audio", "older audio"), first.map { it.file.readText() }.toSet())
        assertTrue(first.all { it.destination == "host" && !it.job.target.textFilters })
        val restarted = PendingStore(dir, legacy)
        restarted.migrateIfNeeded(target)
        assertEquals(first.map { it.requestId }.toSet(), restarted.list().map { it.requestId }.toSet())
    }

    @Test fun storageAndMetadataFailuresNeverDeleteSourceOrExistingJobs() {
        val target = JobTarget("host", "127.0.0.1", 9000, "phone", false)
        val store = PendingStore(temp.newFolder(), maxStoredBytes = 2_048)
        val item = imported(store, target)
        val source = temp.newFile().apply { writeBytes(ByteArray(4_096)) }
        try {
            source.inputStream().use { store.importAudio(it, "large.wav", target) }
            fail("Storage admission should reject this import")
        } catch (_: java.io.IOException) { }
        assertEquals(4_096, source.length().toInt())
        assertTrue(item.file.exists())
        assertTrue(store.problems.value.isNotEmpty())
        val blocked = temp.newFile()
        try { PendingStore(blocked).beginRecording(target); fail() } catch (_: java.io.IOException) { }
        File(store.dir, "job_${item.requestId}.json").writeText("corrupt metadata")
        store.list()
        assertTrue(item.file.exists())
        assertTrue(store.problems.value.any { it.contains("unreadable") })
    }

    @Test fun recordingIdentityAndClaimedStreamPrefixSurviveRestart() {
        val dir = temp.newFolder()
        val store = PendingStore(dir)
        val item = store.beginRecording(JobTarget("host", "127.0.0.1", 9000, "phone", true))
        item.file.writeText("audio")
        store.rememberPrefix(item.requestId, "already typed ")
        assertTrue(store.list().isEmpty()) // Live recording is not swept.
        val recovered = PendingStore(dir).list().single()
        assertEquals(item.requestId, recovered.requestId)
        assertEquals("already typed ", recovered.job.emittedPrefix)
        assertEquals("suffix", TranscriptText.remainder("already typed suffix", recovered.job.emittedPrefix))
        assertNull(TranscriptText.remainder("a revised final", recovered.job.emittedPrefix))
        assertEquals("er um acht Uhr", TranscriptText.clean("äh er um acht Uhr", true))
    }

    @Test fun incompleteImportAndMissingSidecarNeverUploadOrDeleteAudio() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"unexpected"}""") }.use { host ->
            val dir = temp.newFolder()
            val limited = PendingStore(dir, maxStoredBytes = 2_048)
            try {
                ByteArray(4_096).inputStream().use { limited.importAudio(it, "large.wav", host.target) }
                fail()
            } catch (_: java.io.IOException) { }
            val restarted = PendingStore(dir)
            val partial = restarted.list().single()
            assertFalse(partial.job.audioComplete)
            assertTrue(restarted.process(partial, api(), "token", host.target, manual = true,
                persist = { _, _ -> fail() }) is PendingStore.Outcome.Retained)
            assertEquals(0, host.requests.size)
            val complete = imported(restarted, host.target)
            File(dir, "job_${complete.requestId}.json").delete()
            assertTrue(restarted.process(complete, api(), "token", host.target,
                persist = { _, _ -> fail() }) is PendingStore.Outcome.Retained)
            assertTrue(complete.file.exists())
            assertEquals(0, host.requests.size)
        }
    }

    @Test fun readinessSupportsNewAndLegacyHostsAndRetryAfterHttpDates() {
        val json = Json { ignoreUnknownKeys = true }
        val notReady = json.decodeFromString(HealthResponse.serializer(),
            """{"status":"ok","model":"parakeet","model_loaded":true,"model_ready":false,"inference":{"phase":"stopping"},"queue":{"accepting":false}}""")
        assertTrue(notReady.model_loaded)
        assertFalse(notReady.ready)
        val legacy = json.decodeFromString(HealthResponse.serializer(), """{"status":"ok","model":"parakeet","model_loaded":true}""")
        assertTrue(legacy.ready)
        val date = SrsApi.HttpException("mock", 503, "", "Wed, 21 Oct 2015 07:28:00 GMT")
        assertEquals(60_000L, date.retryAfterMillis(1445412420000L))
        assertNull(SrsApi.HttpException("mock", 503, "", "invalid").retryAfterMillis())
    }

    @Test fun healthHttpErrorsPropagateRatherThanLookingLikeWifiFailure() = runBlocking {
        Host { exchange, _ -> reply(exchange, 403, "Forbidden") }.use { host ->
            try { api().health("token", "127.0.0.1", host.port); fail() }
            catch (e: SrsApi.HttpException) { assertEquals(403, e.code) }
        }
    }

    @Test fun healthRemoteOutputDecodingFailsClosedEndToEnd() = runBlocking {
        val cases = listOf<Triple<String, Boolean?, Boolean>>(
            Triple("""{"status":"ok","model":"parakeet","model_loaded":true}""", null, false),
            Triple("""{"status":"ok","model":"parakeet","model_loaded":true,"remote_output_allowed":null}""", null, false),
            Triple("""{"status":"ok","model":"parakeet","model_loaded":true,"remote_output_allowed":true}""", true, true),
            Triple("""{"status":"ok","model":"parakeet","model_loaded":true,"remote_output_allowed":false}""", false, false),
        )
        for ((body, rawExpected, expected) in cases) {
            Host { exchange, _ -> reply(exchange, 200, body) }.use { host ->
                // Direct SrsApi.health(host, port) decode (no token).
                val raw = api().health("127.0.0.1", host.port)
                assertEquals(rawExpected, raw.remote_output_allowed)
                // HealthMonitor maps only an explicit true to allowed.
                val monitor = HealthMonitor(api(), { "" }, { "127.0.0.1" }, { host.port })
                try {
                    monitor.checkNow()
                    awaitCondition { monitor.status.value is HealthMonitor.Status.Ok }
                    val ok = monitor.status.value as HealthMonitor.Status.Ok
                    assertEquals(expected, ok.remoteOutputAllowed)
                } finally {
                    monitor.shutdown()
                }
            }
        }
    }

    @Test fun hostJobIsDeniedWithoutUploadOrSidecarMutation() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"must not send"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val item = imported(store, host.target, "host.wav")
            val sidecar = File(store.dir, "job_${item.requestId}.json")
            val before = sidecar.readText()
            val outcome = store.process(item, api(), "token", host.target,
                allowHostOutput = false, persist = { _, _ -> fail("Denied host job must not persist") })
            assertTrue(outcome is PendingStore.Outcome.HostNotAllowed)
            assertEquals(0, host.requests.size)
            assertEquals(before, sidecar.readText())
            assertTrue(item.file.exists())
            assertEquals("pending", store.get(item.requestId)!!.job.state)
        }
    }

    @Test fun phoneJobStillUploadsWhenHostOutputIsDisallowed() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"phone words"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val phoneTarget = host.target.copy(destination = "phone")
            val item = imported(store, phoneTarget, "phone.wav")
            val texts = mutableListOf<String>()
            val outcome = store.process(item, api(), "token", phoneTarget,
                allowHostOutput = false, persist = { _, text -> texts.add(text) })
            assertTrue(outcome is PendingStore.Outcome.Completed)
            assertEquals(listOf("phone words"), texts)
            assertEquals(1, host.requests.size)
            assertNull(host.requests.single()[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()])
            assertFalse(item.file.exists())
        }
    }

    @Test fun flushPendingSkipsDeniedHostJobAndStillFlushesPhoneJobBehindIt() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"phone recovered"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val deniedHost = "denied host audio".byteInputStream().use {
                store.importAudio(it, "denied.ogg", host.target.copy(destination = "host"),
                    extension = "ogg", createdAtMs = 1_000L)
            }
            val phone = "phone audio".byteInputStream().use {
                store.importAudio(it, "phone.ogg", host.target.copy(destination = "phone"),
                    extension = "ogg", createdAtMs = 2_000L)
            }
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target }, hostOutputAllowed = { false },
                recoverPending = false, persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.flushPending()
                awaitCondition { events.any { it is RecordingPipeline.Event.Recovered } }
                val recovered = events.filterIsInstance<RecordingPipeline.Event.Recovered>().single()
                assertEquals("phone recovered", recovered.text)
                assertEquals("phone", recovered.destination)
                assertEquals(1, host.requests.size)
                assertNull(host.requests.single()[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()])
                assertTrue(deniedHost.file.exists())
                assertEquals("pending", store.get(deniedHost.requestId)!!.job.state)
                assertFalse(phone.file.exists())
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun deniedParkedHostJobDoesNotStarvePreviewUploads() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"preview words "}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val parked = imported(store, host.target, "parked-host.wav")
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target.copy(destination = "phone") }, hostOutputAllowed = { false },
                chunkSecondsMillis = 100, recoverPending = false, persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.PREVIEW)
                awaitCondition { events.any { it is RecordingPipeline.Event.Preview } }
                assertEquals(1, host.requests.size)
                assertNull(host.requests.single()[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()])
                assertTrue(parked.file.exists())
                assertEquals("pending", store.get(parked.requestId)!!.job.state)
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun allowedParkedHostJobStillBlocksPreviewUploads() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"preview words "}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val parked = imported(store, host.target, "parked-host.wav")
            val recorder = MockRecorder()
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target.copy(destination = "phone") }, hostOutputAllowed = { true },
                chunkSecondsMillis = 100, recoverPending = false, persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.PREVIEW)
                awaitCondition { recorder.isActive() }
                delay(400)
                assertEquals(0, host.requests.size)
                assertTrue(events.none { it is RecordingPipeline.Event.Preview })
                assertTrue(parked.file.exists())
                assertEquals("pending", store.get(parked.requestId)!!.job.state)
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun updateDestinationToHostIsIgnoredWhileHostOutputIsDisallowed() = runBlocking {
        val store = PendingStore(temp.newFolder())
        val recorder = MockRecorder()
        val target = JobTarget("host", "127.0.0.1", 1, "phone", false)
        val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
            store, { target }, hostOutputAllowed = { false },
            hostReady = { false }, persistTranscript = { _, _ -> fail() })
        try {
            pipeline.start(RecordingPipeline.Mode.BATCH)
            awaitCondition { recorder.isActive() }
            val id = pipeline.sessionId!!
            pipeline.updateDestination("host")
            assertEquals("phone", store.get(id)!!.destination)
            pipeline.stop()
            awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
            assertEquals("phone", store.get(id)!!.destination)
        } finally { pipeline.shutdown() }
    }

    @Test fun storedHostResponseStillCompletesLocallyWhenHostOutputIsDisallowed() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"saved response"}""") }.use { host ->
            val dir = temp.newFolder()
            val store = PendingStore(dir)
            val item = imported(store, host.target, "host.wav")
            assertTrue(store.process(item, api(), "token", host.target, allowHostOutput = true,
                persist = { _, _ -> throw java.io.IOException("disk full") }) is PendingStore.Outcome.Retained)
            assertNotNull(store.get(item.requestId)!!.job.response)
            assertEquals(1, host.requests.size)
            val restarted = PendingStore(dir)
            val texts = mutableListOf<String>()
            val outcome = restarted.process(item, api(), "token", host.target,
                allowHostOutput = false, persist = { _, text -> texts.add(text) })
            assertTrue(outcome is PendingStore.Outcome.Completed)
            assertEquals(listOf("saved response"), texts)
            assertEquals(1, host.requests.size) // No second upload.
            assertFalse(item.file.exists())
        }
    }

    private class MockRecorder : RecordingSource {
        @Volatile private var active = false
        @Volatile private var file: File? = null
        @Volatile var amplitude = 0
        override fun start(outFile: File) { file = outFile; outFile.writeText("mock recording bytes"); active = true }
        override fun stop(): File? { active = false; return file }
        override fun stopQuiet() { stop() }
        override fun snapshotTo(dest: File): Boolean {
            if (!active) return false
            file!!.copyTo(dest)
            return true
        }
        override fun isActive() = active
        override fun maxAmplitude(): Int = if (active) amplitude else 0
    }

    /**
     * Poll until [predicate] holds. 20 s, not 5: this runs on a developer
     * desktop that may be compiling the app at the same time, and a saturated
     * dispatcher (not a broken behaviour) was the reason this used to fail
     * intermittently. The assertions themselves are unchanged.
     */
    private suspend fun awaitCondition(predicate: () -> Boolean) = withTimeout(20_000) {
        while (!predicate()) delay(10)
    }

    @Test fun offlineRecordingIsAllowedAndFinalAudioNeverEntersEvictableCache() = runBlocking {
        val store = PendingStore(temp.newFolder())
        val recorder = MockRecorder()
        val target = JobTarget("host", "127.0.0.1", 1, "phone", false)
        val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
            store, { target }, hostReady = { false }, persistTranscript = { _, _ -> fail() })
        try {
            pipeline.start(RecordingPipeline.Mode.BATCH)
            val id = pipeline.sessionId
            awaitCondition { recorder.isActive() }
            pipeline.stop()
            awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
            val item = store.list().single()
            assertEquals(id, item.requestId)
            assertEquals(store.dir, item.file.parentFile)
            assertTrue(item.file.length() > 0)
        } finally { pipeline.shutdown() }
    }

    @Test fun streamPreviewsAreDisplayOnlyAndFinalIsTheFullBatchTranscript() = runBlocking {
        var finalId: String? = null
        Host { exchange, _ ->
            val final = exchange.requestHeaders.getFirst(SrsApi.REQUEST_ID_HEADER) == finalId
            reply(exchange, 200, if (final) """{"text":"hello world again."}""" else """{"text":"hello world "}""")
        }.use { host ->
            val store = PendingStore(temp.newFolder())
            val recorder = MockRecorder()
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val history = CopyOnWriteArrayList<String>()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target.copy(destination = "phone") }, chunkSecondsMillis = 100,
                persistTranscript = { _, text -> history.add(text) })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.STREAM)
                finalId = pipeline.sessionId
                awaitCondition { events.any { it is RecordingPipeline.Event.Preview } }
                // The streaming option is gone: previews never type deltas into
                // the editor, only the final batch transcript is delivered.
                assertTrue(events.none { it is RecordingPipeline.Event.Transcribed && it.partial })
                pipeline.stop()
                awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
                awaitCondition { events.any { it is RecordingPipeline.Event.Transcribed && !it.partial } }
                val typed = events.filterIsInstance<RecordingPipeline.Event.Transcribed>().single()
                assertFalse(typed.partial)
                assertEquals("hello world again.", typed.text)
                assertEquals(listOf("hello world again."), history.toList())
                assertTrue(host.requests.all { it[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()] == null })
                assertTrue(host.requests.dropLast(1).all { it[SrsApi.REQUEST_ID_HEADER.lowercase()] != finalId })
                assertEquals(finalId, host.requests.last()[SrsApi.REQUEST_ID_HEADER.lowercase()])
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun pcStreamPreviewsAreDisplayOnlyAndFinalUsesFrozenDestination() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"remote words "}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            var target = host.target
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { target }, hostOutputAllowed = { true },
                chunkSecondsMillis = 100, persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.STREAM)
                awaitCondition { events.any { it is RecordingPipeline.Event.Preview } }
                assertTrue(events.none { it is RecordingPipeline.Event.Transcribed })
                target = host.target.copy(destination = "phone", textFilters = false)
                pipeline.stop()
                awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
                awaitCondition { events.any { it is RecordingPipeline.Event.Transcribed } }
                assertEquals("host", events.filterIsInstance<RecordingPipeline.Event.Transcribed>().single().destination)
                assertEquals("host", host.requests.last()[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()])
                assertEquals("on", host.requests.last()[SrsApi.TEXT_FILTERS_HEADER.lowercase()])
                assertTrue(host.requests.dropLast(1).all { it[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()] == null })
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun recordingDestinationCanChangeUntilTheRecordingIsSealed() = runBlocking {
        val store = PendingStore(temp.newFolder())
        val item = store.beginRecording(JobTarget("host", "127.0.0.1", 9000, "host", false))
        assertTrue(store.setRecordingDestination(item.requestId, "phone"))
        assertEquals("phone", store.get(item.requestId)!!.destination)
        // Stop seals the job; after that the destination is frozen.
        store.sealRecording(item.requestId)
        store.park(item.requestId)
        assertFalse(store.setRecordingDestination(item.requestId, "host"))
        assertEquals("phone", store.get(item.requestId)!!.destination)
    }

    @Test fun destinationChangedFromPcToPhoneBeforeStopDeliversToPhone() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"hello phone"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val recorder = MockRecorder()
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target }, hostOutputAllowed = { true },
                persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.BATCH)
                awaitCondition { recorder.isActive() }
                // Reported: start on "To: PC", flip to "To: Phone" mid-recording.
                pipeline.updateDestination("phone")
                pipeline.stop()
                awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
                awaitCondition { events.any { it is RecordingPipeline.Event.Transcribed } }
                val delivered = events.filterIsInstance<RecordingPipeline.Event.Transcribed>().single()
                assertEquals("phone", delivered.destination)
                assertNull(host.requests.single()[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()])
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun destinationChangedFromPhoneToPcBeforeStopPostsToHost() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"hello pc"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val recorder = MockRecorder()
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target.copy(destination = "phone", textFilters = false) },
                hostOutputAllowed = { true },
                persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.BATCH)
                awaitCondition { recorder.isActive() }
                pipeline.updateDestination("host")
                pipeline.stop()
                awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
                awaitCondition { events.any { it is RecordingPipeline.Event.Transcribed } }
                val delivered = events.filterIsInstance<RecordingPipeline.Event.Transcribed>().single()
                assertEquals("host", delivered.destination)
                assertEquals("host", host.requests.single()[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()])
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun destinationChangedAfterStopDoesNotAlterTheJob() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"hello pc"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val recorder = MockRecorder()
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target }, hostOutputAllowed = { true },
                persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.BATCH)
                awaitCondition { recorder.isActive() }
                pipeline.stop()
                // Too late: capture is over, the job keeps the stop-time target.
                pipeline.updateDestination("phone")
                awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
                awaitCondition { events.any { it is RecordingPipeline.Event.Transcribed } }
                val delivered = events.filterIsInstance<RecordingPipeline.Event.Transcribed>().single()
                assertEquals("host", delivered.destination)
                assertEquals("host", host.requests.single()[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()])
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun streamSwitchedFromPcToPhoneBeforeStopDeliversToPhone() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"remote words "}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target }, hostOutputAllowed = { true },
                chunkSecondsMillis = 100, persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.STREAM)
                awaitCondition { events.any { it is RecordingPipeline.Event.Preview } }
                // Previews on "To: PC" are display-only, so nothing has been
                // sent to the PC yet; switching to phone must win at Stop.
                pipeline.updateDestination("phone")
                pipeline.stop()
                awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
                awaitCondition { events.any { it is RecordingPipeline.Event.Transcribed && !it.partial } }
                assertTrue(events.filterIsInstance<RecordingPipeline.Event.Transcribed>()
                    .all { it.destination == "phone" })
                assertTrue(host.requests.all { it[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()] == null })
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun callSegmentsUseTheLongTimeoutClientAndPhoneOutput() {
        val job = AudioJob(
            requestId = "call-job",
            createdAtMs = 0,
            audioName = "job_call-job.ogg",
            displayName = "Call segment 1",
            format = "ogg",
            target = JobTarget("host", "127.0.0.1", 9000, "phone", false),
            source = PendingStore.SOURCE_CALL,
        )
        val plan = PendingStore.uploadPlan(job)
        assertTrue(plan.longTimeout)
        assertEquals("audio/ogg", plan.mediaType)
    }

    @Test fun lateCancelledPreviewCannotFeedNewRecordingGeneration() = runBlocking {
        val accepted = CountDownLatch(1)
        val release = CountDownLatch(1)
        Host { exchange, n ->
            if (n == 1) {
                accepted.countDown()
                release.await(30, TimeUnit.SECONDS)
                runCatching { reply(exchange, 200, """{"text":"old editor words "}""") }
            } else reply(exchange, 200, """{"text":"new editor words "}""")
        }.use { host ->
            val store = PendingStore(temp.newFolder())
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target.copy(destination = "phone") }, chunkSecondsMillis = 100, persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.STREAM)
                val old = pipeline.sessionId
                assertTrue(withContext(Dispatchers.IO) { accepted.await(15, TimeUnit.SECONDS) })
                pipeline.cancel()
                release.countDown()
                // Old full audio is retained, so snapshots intentionally remain
                // gated until oldest pending work is explicitly dealt with.
                awaitCondition { !PendingStore.sweepLock.get() }
                store.delete(store.list().single())
                pipeline.start(RecordingPipeline.Mode.STREAM)
                val fresh = pipeline.sessionId
                assertNotEquals(old, fresh)
                awaitCondition { events.any { it is RecordingPipeline.Event.Preview && it.sessionId == fresh } }
                assertTrue(events.filterIsInstance<RecordingPipeline.Event.Preview>().none { it.sessionId == old })
                assertTrue(events.filterIsInstance<RecordingPipeline.Event.Transcribed>().none { it.sessionId == old })
            } finally { pipeline.shutdown(); collect.cancelAndJoin(); release.countDown() }
        }
    }

    @Test fun historyJobReceiptSurvivesRestartDeletionAndClear() = runBlocking {
        val dir = temp.newFolder()
        val first = TranscriptStore(dir)
        first.append("one transcript", "auto", "phone", "job-identity")
        first.append("one transcript", "auto", "phone", "job-identity")
        assertEquals(1, first.entries.first().size)
        val restarted = TranscriptStore(dir)
        restarted.append("one transcript", "auto", "phone", "job-identity")
        assertEquals(1, restarted.entries.first().size)
        restarted.clearAll()
        restarted.append("one transcript", "auto", "phone", "job-identity")
        assertTrue(restarted.entries.first().isEmpty())
        val afterClear = TranscriptStore(dir)
        afterClear.append("one transcript", "auto", "phone", "job-identity")
        assertTrue(afterClear.entries.first().isEmpty())
        afterClear.append("new transcript", "auto", "phone", "new-identity")
        val entry = afterClear.entries.first().single()
        afterClear.delete(entry.id)
        afterClear.append("new transcript", "auto", "phone", "new-identity")
        assertTrue(afterClear.entries.first().isEmpty())
    }

    @Test fun slowFileImportDoesNotHoldRecordingMetadataLock() = runBlocking {
        val store = PendingStore(temp.newFolder())
        val target = JobTarget("host", "127.0.0.1", 9000, "phone", false)
        val copying = CountDownLatch(1)
        val release = CountDownLatch(1)
        val input = object : java.io.ByteArrayInputStream("file audio".toByteArray()) {
            override fun read(buffer: ByteArray, offset: Int, length: Int): Int {
                copying.countDown()
                release.await(30, TimeUnit.SECONDS)
                return super.read(buffer, offset, length)
            }
        }
        val importing = async(Dispatchers.IO) { input.use { store.importAudio(it, "long.wav", target) } }
        try {
            assertTrue(withContext(Dispatchers.IO) { copying.await(15, TimeUnit.SECONDS) })
            val recording = async(Dispatchers.IO) { store.beginRecording(target) }
            val item = withTimeout(10_000) { recording.await() }
            assertTrue(item.file.exists())
        } finally { release.countDown(); importing.await() }
    }

    @Test fun deliveryChunksPreserveSpacesLongWordsAndUnicode() {
        val text = "  hello  world " + "x".repeat(155) + " 😀🐱 final. "
        for (size in listOf(2, 3, 50)) {
            val parts = TranscriptText.chunks(text, size)
            assertEquals(text, parts.joinToString(""))
            assertTrue(parts.all { it.length <= size })
            assertTrue(parts.none { Character.isHighSurrogate(it.last()) || Character.isLowSurrogate(it.first()) })
        }
    }

    @Test fun userCancelDiscardsOnlyCurrentRecordingAndNeverUploadsOrRetriesIt() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"must not transcribe"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val older = imported(store, host.target)
            val recorder = MockRecorder()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target }, hostOutputAllowed = { true },
                recoverPending = false,
                persistTranscript = { _, _ -> fail("Canceled recording must not reach History") })
            try {
                pipeline.start(RecordingPipeline.Mode.BATCH)
                awaitCondition { recorder.isActive() }
                val item = store.get(pipeline.sessionId!!)!!
                assertTrue(pipeline.discardCurrentRecording())
                assertFalse(recorder.isActive())
                assertNull(pipeline.sessionId)
                assertEquals(RecordingPipeline.State.IDLE, pipeline.state.value)
                assertEquals("", pipeline.liveText.value)
                assertFalse(item.file.exists())
                assertEquals("discarded", store.get(item.requestId)!!.job.state)
                pipeline.stop() // A later stale Stop must not finalize the discarded audio.
                assertFalse(pipeline.discardCurrentRecording()) // Double-tap is a no-op.
                store.park(item.requestId) // Lifecycle preservation cannot revive a discard.
                val restarted = PendingStore(store.dir)
                assertEquals(listOf(older.requestId), restarted.list().map { it.requestId })
                assertTrue(older.file.exists())
                assertTrue(restarted.process(item, api(), "token", host.target, manual = true,
                    persist = { _, _ -> fail() }) is PendingStore.Outcome.AlreadyCompleted)
                assertEquals(0, host.requests.size)
                pipeline.start(RecordingPipeline.Mode.BATCH)
                assertNotEquals(item.requestId, pipeline.sessionId)
                awaitCondition { recorder.isActive() }
                assertTrue(pipeline.discardCurrentRecording())
                assertTrue(older.file.exists())
            } finally { pipeline.shutdown() }
        }
    }

    @Test fun cancelBeforeRecorderStartsAlsoPreventsOfflineRecovery() = runBlocking {
        val store = PendingStore(temp.newFolder())
        val recorder = MockRecorder()
        val target = JobTarget("host", "127.0.0.1", 1, "phone", false)
        val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
            store, { target }, hostReady = { false }, persistTranscript = { _, _ -> fail() })
        try {
            pipeline.start(RecordingPipeline.Mode.BATCH)
            val id = pipeline.sessionId!!
            assertTrue(pipeline.discardCurrentRecording())
            delay(100)
            assertFalse(recorder.isActive())
            assertTrue(PendingStore(store.dir).list().isEmpty())
            assertEquals("discarded", store.get(id)!!.job.state)
            assertFalse(store.get(id)!!.file.exists())
        } finally { pipeline.shutdown() }
    }

    @Test fun canceledPreviewCannotDeliverLateTextOrSubmitFinalAudio() = runBlocking {
        val accepted = CountDownLatch(1)
        val release = CountDownLatch(1)
        Host { exchange, _ ->
            accepted.countDown()
            release.await(30, TimeUnit.SECONDS)
            reply(exchange, 200, """{"text":"late discarded preview "}""")
        }.use { host ->
            val store = PendingStore(temp.newFolder())
            val recorder = MockRecorder()
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target }, hostOutputAllowed = { true },
                chunkSecondsMillis = 100, persistTranscript = { _, _ -> fail() })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.PREVIEW)
                val id = pipeline.sessionId!!
                assertTrue(withContext(Dispatchers.IO) { accepted.await(15, TimeUnit.SECONDS) })
                assertTrue(PendingStore.sweepLock.get())
                assertTrue(pipeline.discardCurrentRecording()) // Works even while a preview owns the guard.
                release.countDown()
                awaitCondition { !PendingStore.sweepLock.get() }
                pipeline.flushPending()
                delay(150)
                assertTrue(events.none { it is RecordingPipeline.Event.Transcribed || it is RecordingPipeline.Event.Preview })
                assertTrue(store.list().isEmpty())
                assertFalse(store.get(id)!!.file.exists())
                assertEquals(1, host.requests.size)
                assertNotEquals(id, host.requests.single()[SrsApi.REQUEST_ID_HEADER.lowercase()])
                assertNull(host.requests.single()[SrsApi.OUTPUT_DESTINATION_HEADER.lowercase()])
            } finally { release.countDown(); pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun cancelDoesNotPretendToStopAnAlreadyStartedFinalUpload() = runBlocking {
        val accepted = CountDownLatch(1)
        val release = CountDownLatch(1)
        Host { exchange, _ ->
            accepted.countDown()
            release.await(30, TimeUnit.SECONDS)
            reply(exchange, 200, """{"text":"normal stopped recording"}""")
        }.use { host ->
            val store = PendingStore(temp.newFolder())
            val recorder = MockRecorder()
            val history = CopyOnWriteArrayList<String>()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target }, hostOutputAllowed = { true },
                persistTranscript = { _, text -> history.add(text) })
            try {
                pipeline.start(RecordingPipeline.Mode.BATCH)
                awaitCondition { recorder.isActive() }
                pipeline.stop()
                assertTrue(withContext(Dispatchers.IO) { accepted.await(15, TimeUnit.SECONDS) })
                assertEquals(RecordingPipeline.State.UPLOADING, pipeline.state.value)
                assertFalse(pipeline.discardCurrentRecording())
                release.countDown()
                awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
                assertEquals(listOf("normal stopped recording"), history.toList())
                assertEquals(1, host.requests.size)
            } finally { release.countDown(); pipeline.shutdown() }
        }
    }

    @Test fun discardTombstoneSurvivesCrashBeforeAudioCleanup() {
        val store = PendingStore(temp.newFolder())
        val item = store.beginRecording(JobTarget("host", "127.0.0.1", 9000, "phone", false))
        item.file.writeText("recorded audio")
        assertTrue(store.discardRecording(item.requestId))
        assertTrue(item.file.exists()) // Simulate process loss before the recorder/cleanup step.
        val restarted = PendingStore(store.dir)
        assertTrue(restarted.list().isEmpty())
        assertFalse(item.file.exists())
        assertEquals("discarded", restarted.get(item.requestId)!!.job.state)
    }

    @Test fun containerExtensionsResolveFromNameThenMimeType() {
        assertEquals("mp4", AudioFormats.extensionFor("clip.mp4"))
        assertEquals("mkv", AudioFormats.extensionFor("movie.mkv"))
        assertEquals("ogg", AudioFormats.extensionFor("voice.ogg"))
        assertEquals("mp3", AudioFormats.extensionFor("song.mp3"))
        // SAF names often have no extension: the provider MIME type decides.
        assertEquals("mp4", AudioFormats.extensionFor("clip", "video/mp4"))
        assertEquals("mkv", AudioFormats.extensionFor("movie", "video/x-matroska"))
        assertEquals("ogg", AudioFormats.extensionFor("voice", "audio/ogg"))
        assertEquals("ogg", AudioFormats.extensionFor(null, "application/ogg"))
        assertEquals("mp4", AudioFormats.extensionFor("clip", "video/mp4; charset=binary"))
        assertEquals("bin", AudioFormats.extensionFor("noextension", null))
        assertEquals("bin", AudioFormats.extensionFor(null, null))
        assertEquals("bin", AudioFormats.extensionFor("archive.tar.gz.", null))
        // A real extension in the name wins over the MIME type.
        assertEquals("mkv", AudioFormats.extensionFor("movie.mkv", "video/mp4"))
        assertEquals("video/mp4", AudioFormats.mediaTypeFor("mp4"))
        assertEquals("video/x-matroska", AudioFormats.mediaTypeFor("mkv"))
        assertEquals("audio/ogg", AudioFormats.mediaTypeFor("ogg"))
        assertEquals("application/octet-stream", AudioFormats.mediaTypeFor("bin"))
    }

    @Test fun importsAlwaysUseTheLongTimeoutPathAndKeepTheirContentType() {
        val target = JobTarget("h", "127.0.0.1", 9000, "phone", false)
        fun job(format: String, source: String?) = AudioJob(
            requestId = "00000000-0000-0000-0000-000000000000", createdAtMs = 0,
            audioName = "job_00000000-0000-0000-0000-000000000000.$format",
            displayName = "x", format = format, target = target, source = source,
        )
        val recording = PendingStore.uploadPlan(job("ogg", PendingStore.SOURCE_RECORDING))
        assertFalse(recording.longTimeout)
        assertEquals("audio/ogg", recording.mediaType)
        for (container in listOf("ogg", "mp3", "wav", "flac", "mp4", "mkv", "mov")) {
            val plan = PendingStore.uploadPlan(job(container, PendingStore.SOURCE_IMPORT))
            assertTrue("$container must use the long-timeout path", plan.longTimeout)
            assertEquals(AudioFormats.mediaTypeFor(container), plan.mediaType)
        }
        // Legacy sidecar without a source field: a non-ogg container was an import.
        assertTrue(PendingStore.uploadPlan(job("mp3", null)).longTimeout)
        assertFalse(PendingStore.uploadPlan(job("ogg", null)).longTimeout)
    }

    @Test fun importedVideoContainersAreUploadedWithTheirContainerHint() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"spoken words"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val containers = listOf("mp4", "mkv", "ogg")
            for (container in containers) {
                val item = imported(store, host.target, "sample.$container")
                assertEquals(container, item.job.format)
                assertEquals(PendingStore.SOURCE_IMPORT, item.job.source)
                assertTrue(item.file.name.endsWith(".$container"))
                assertTrue(store.process(item, api(), "token", host.target,
                    persist = { _, _ -> }) is PendingStore.Outcome.Completed)
            }
            assertEquals(3, host.requests.size)
            containers.forEachIndexed { index, container ->
                val body = host.bodies[index]
                assertTrue("filename must keep the container: $body", body.contains(".$container\""))
                assertTrue("content type must match the container: $body",
                    body.contains(AudioFormats.mediaTypeFor(container)))
            }
        }
    }

    @Test fun failedDiscardDoesNotClaimSuccessOrSilentlyDeleteAudio() = runBlocking {
        val store = PendingStore(temp.newFolder())
        val recorder = MockRecorder()
        val target = JobTarget("host", "127.0.0.1", 1, "phone", false)
        val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
            store, { target }, hostReady = { false }, persistTranscript = { _, _ -> fail() })
        try {
            pipeline.start(RecordingPipeline.Mode.BATCH)
            awaitCondition { recorder.isActive() }
            val item = store.get(pipeline.sessionId!!)!!
            val metadata = File(store.dir, "job_${item.requestId}.json")
            val original = metadata.readText()
            metadata.writeText("unreadable metadata")
            assertFalse(pipeline.discardCurrentRecording())
            assertTrue(recorder.isActive())
            assertTrue(item.file.exists())
            assertEquals(RecordingPipeline.State.RECORDING, pipeline.state.value)
            metadata.writeText(original)
            assertTrue(pipeline.discardCurrentRecording())
            assertFalse(item.file.exists())
        } finally { pipeline.shutdown() }
    }

    @Test fun emptyTranscriptIsCompletedAndReportedOnceWithoutRetry() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":""}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val recorder = MockRecorder()
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val history = CopyOnWriteArrayList<String>()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target }, hostOutputAllowed = { true },
                persistTranscript = { _, text -> history.add(text) })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.BATCH)
                awaitCondition { recorder.isActive() }
                pipeline.stop()
                awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
                awaitCondition { events.any { it is RecordingPipeline.Event.NoSpeech } }
                val noSpeech = events.filterIsInstance<RecordingPipeline.Event.NoSpeech>().single()
                assertTrue(noSpeech.silent)
                assertEquals(0, noSpeech.peakAmplitude)
                assertTrue(history.isEmpty())
                // HTTP 200 with no words = completed no-speech, so the audio
                // must not stay in the retry queue.
                assertTrue(store.list().isEmpty())
                pipeline.flushPending()
                delay(150)
                assertEquals(1, host.requests.size)
                val receipt = store.get(noSpeech.sessionId)
                assertEquals("complete", receipt?.job?.state)
                assertFalse(receipt!!.file.exists())
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun realMicrophoneLevelWithEmptyTranscriptIsNotReportedAsSilent() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":""}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val recorder = MockRecorder()
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { host.target }, hostOutputAllowed = { true },
                persistTranscript = { _, _ -> })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.BATCH)
                recorder.amplitude = 12_000
                delay(600) // at least two 250 ms amplitude polls
                pipeline.stop()
                awaitCondition { pipeline.state.value == RecordingPipeline.State.IDLE }
                awaitCondition { events.any { it is RecordingPipeline.Event.NoSpeech } }
                val noSpeech = events.filterIsInstance<RecordingPipeline.Event.NoSpeech>().single()
                assertFalse(noSpeech.silent)
                assertEquals(12_000, noSpeech.peakAmplitude)
                assertEquals(12_000, store.get(noSpeech.sessionId)?.job?.peakAmplitude)
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun callModesUseTheAsrSourceAndEverythingElseKeepsMic() {
        assertEquals(
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
            AudioSourceSelector.sourceForMode(AudioManager.MODE_IN_CALL),
        )
        assertEquals(
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
            AudioSourceSelector.sourceForMode(AudioManager.MODE_IN_COMMUNICATION),
        )
        assertEquals(
            MediaRecorder.AudioSource.MIC,
            AudioSourceSelector.sourceForMode(AudioManager.MODE_NORMAL),
        )
        assertTrue(AudioSourceSelector.isCallMode(AudioManager.MODE_IN_CALL))
        assertTrue(AudioSourceSelector.isCallMode(AudioManager.MODE_IN_COMMUNICATION))
        assertFalse(AudioSourceSelector.isCallMode(AudioManager.MODE_NORMAL))
        assertEquals("voice_recognition",
            AudioSourceSelector.label(MediaRecorder.AudioSource.VOICE_RECOGNITION))
        assertEquals("mic", AudioSourceSelector.label(MediaRecorder.AudioSource.MIC))
        // Route separation is only possible for external (headset) call mics.
        assertTrue(CallAudioRoute.isExternalDeviceType(AudioDeviceInfo.TYPE_BLUETOOTH_SCO))
        assertTrue(CallAudioRoute.isExternalDeviceType(AudioDeviceInfo.TYPE_BLE_HEADSET))
        assertTrue(CallAudioRoute.isExternalDeviceType(AudioDeviceInfo.TYPE_WIRED_HEADSET))
        assertTrue(CallAudioRoute.isExternalDeviceType(AudioDeviceInfo.TYPE_USB_HEADSET))
        assertFalse(CallAudioRoute.isExternalDeviceType(AudioDeviceInfo.TYPE_BUILTIN_MIC))
        assertFalse(CallAudioRoute.isExternalDeviceType(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER))
        assertEquals("builtin_mic", CallAudioRoute.typeLabel(AudioDeviceInfo.TYPE_BUILTIN_MIC))
    }

    @Test fun silentPendingJobIsDrainedAfterOneEmptySuccess() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":""}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val item = imported(store, host.target, "silent.ogg")
            var commits = 0
            val outcome = store.process(item, api(), "token", host.target, persist = { _, _ -> commits++ })
            assertTrue(outcome is PendingStore.Outcome.Completed)
            assertEquals("", (outcome as PendingStore.Outcome.Completed).response.text)
            assertEquals(0, commits)
            assertTrue(store.list().isEmpty())
            assertFalse(item.file.exists())
            assertTrue(store.process(item, api(), "token", host.target, persist = { _, _ -> commits++ })
                is PendingStore.Outcome.AlreadyCompleted)
            assertEquals(1, host.requests.size)
        }
    }

    private class FailingStartRecorder : RecordingSource {
        override fun start(outFile: File) {
            // Simulate losing the process-wide recorder race: the pre-check
            // saw no active recorder, but start() finds one.
            throw IllegalStateException("Another recording is already active")
        }
        override fun stop(): File? = null
        override fun stopQuiet() {}
        override fun snapshotTo(dest: File) = false
        override fun isActive() = false
        override fun maxAmplitude() = 0
    }

    @Test fun startRaceWithAnotherRecorderDiscardsTheEmptyJob() = runBlocking {
        val store = PendingStore(temp.newFolder())
        val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
        val pipeline = RecordingPipeline(
            FailingStartRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
            store, { JobTarget("host", "127.0.0.1", 1, "phone", false) },
            hostReady = { false }, persistTranscript = { _, _ -> },
        )
        val collect = launch(start = CoroutineStart.UNDISPATCHED) {
            pipeline.events.collect { events.add(it) }
        }
        try {
            pipeline.start(RecordingPipeline.Mode.BATCH)
            val id = pipeline.sessionId!!
            awaitCondition { pipeline.state.value == RecordingPipeline.State.ERROR }
            val receipt = store.get(id)
            assertEquals("discarded", receipt?.job?.state)
            assertFalse(receipt!!.file.exists())
            assertTrue(store.list().isEmpty())
            assertTrue(events.any {
                it is RecordingPipeline.Event.Error && it.message.contains("already active")
            })
        } finally { pipeline.shutdown(); collect.cancelAndJoin() }
    }

    @Test fun chunkCleanRemovesLegacyAndStaleSnapshotsOnly() {
        val dir = temp.newFolder()
        File(dir, "chunk_0001.ogg").writeText("legacy chunk")
        File(dir, "snapshot_legacy_0001.ogg").writeText("legacy snapshot")
        File(dir, "snapshot_deadbeef_0002.ogg").writeText("orphan snapshot")
        File(dir, "keep.txt").writeText("keep")
        AudioChunker(dir).clean()
        assertFalse(File(dir, "chunk_0001.ogg").exists())
        assertFalse(File(dir, "snapshot_legacy_0001.ogg").exists())
        assertFalse(File(dir, "snapshot_deadbeef_0002.ogg").exists())
        assertTrue(File(dir, "keep.txt").exists())
    }

    @Test fun pruningRemovesOnlyOldFinishedJobs() {
        val dir = temp.newFolder()
        val target = JobTarget("host", "127.0.0.1", 9000, "phone", false)
        val json = Json { encodeDefaults = true }
        fun job(id: String, state: String) = AudioJob(
            requestId = id, createdAtMs = 0,
            audioName = "job_$id.ogg", displayName = state, format = "ogg",
            target = target, state = state,
        )
        fun write(job: AudioJob) {
            File(dir, "job_${job.requestId}.json")
                .writeText(json.encodeToString(AudioJob.serializer(), job))
        }
        val oldComplete = UUID.randomUUID().toString()
        val newComplete = UUID.randomUUID().toString()
        val oldDiscarded = UUID.randomUUID().toString()
        val oldPending = UUID.randomUUID().toString()
        write(job(oldComplete, "complete"))
        write(job(newComplete, "complete"))
        write(job(oldDiscarded, "discarded"))
        write(job(oldPending, "pending"))
        File(dir, "job_$oldDiscarded.ogg").writeText("discarded audio")
        File(dir, "job_$oldPending.ogg").writeText("pending audio")

        val old = System.currentTimeMillis() - 100L * 86_400_000L
        listOf(oldComplete, oldDiscarded, oldPending).forEach {
            File(dir, "job_$it.json").setLastModified(old)
        }
        val store = PendingStore(dir)
        val cutoff = System.currentTimeMillis() - 30L * 86_400_000L
        assertEquals(2, store.pruneCompleted(cutoff))
        assertFalse(File(dir, "job_$oldComplete.json").exists())
        assertFalse(File(dir, "job_$oldDiscarded.json").exists())
        assertFalse(File(dir, "job_$oldDiscarded.ogg").exists())
        assertTrue(File(dir, "job_$newComplete.json").exists())
        assertTrue(File(dir, "job_$oldPending.json").exists())
        assertTrue(File(dir, "job_$oldPending.ogg").exists())
    }

    @Test fun receiptPruningKeepsHistoryReferencesAndDropsOldOnes() = runBlocking {
        val withHistoryDir = temp.newFolder()
        val withHistory = TranscriptStore(withHistoryDir)
        withHistory.append("kept transcript", "auto", "phone", "job-kept")
        // Every timestamp is older than this cutoff, but the History entry
        // still references the job, so its receipt must survive.
        withHistory.pruneReceipts(Long.MAX_VALUE)
        assertTrue(
            File(withHistoryDir, "history_job_receipts.jsonl").readText().contains("job-kept")
        )
        withHistory.append("kept transcript", "auto", "phone", "job-kept")
        assertEquals(1, withHistory.entries.first().size)

        val prunedDir = temp.newFolder()
        val pruned = TranscriptStore(prunedDir)
        pruned.append("temporary transcript", "auto", "phone", "job-gone")
        val entry = pruned.entries.first().single()
        pruned.delete(entry.id)
        // Legacy receipts (plain JSON strings) have no timestamp and count as old.
        File(prunedDir, "history_job_receipts.jsonl").appendText("\"legacy-job\"\n")
        pruned.pruneReceipts(Long.MAX_VALUE)
        val text = File(prunedDir, "history_job_receipts.jsonl").readText()
        assertFalse(text.contains("job-gone"))
        assertFalse(text.contains("legacy-job"))
    }

    // --- Meeting segments -------------------------------------------------

    @Test fun meetingSegmentsUseTheLongTimeoutUploadPlan() {
        val meeting = AudioJob(
            requestId = UUID.randomUUID().toString(), createdAtMs = 0,
            audioName = "job_x.ogg", displayName = "Meeting segment 1", format = "ogg",
            target = JobTarget("host", "127.0.0.1", 9000, "phone", false),
            source = PendingStore.SOURCE_MEETING,
        )
        val plan = PendingStore.uploadPlan(meeting)
        // A five minute segment can take minutes to upload and transcribe.
        assertTrue(plan.longTimeout)
        assertEquals("audio/ogg", plan.mediaType)

        val dictation = meeting.copy(source = PendingStore.SOURCE_RECORDING)
        assertFalse(PendingStore.uploadPlan(dictation).longTimeout)

        val import = meeting.copy(source = PendingStore.SOURCE_IMPORT, format = "mp4")
        assertTrue(PendingStore.uploadPlan(import).longTimeout)
        assertEquals("video/mp4", PendingStore.uploadPlan(import).mediaType)
    }

    @Test fun meetingSegmentJobKeepsItsMeetingIdAndIndex() {
        val dir = temp.newFolder()
        val target = JobTarget("host", "127.0.0.1", 9000, "phone", false)
        val store = PendingStore(dir)
        val item = store.beginRecording(
            target,
            displayName = "Meeting segment 2",
            source = PendingStore.SOURCE_MEETING,
            meetingId = "meeting-abc",
            segmentIndex = 1,
        )
        assertEquals("meeting", item.job.source)
        assertEquals("meeting-abc", item.job.meetingId)
        assertEquals(1, item.job.segmentIndex)
        // A recording in progress is not an uploadable job yet.
        assertTrue(store.list().isEmpty())
        assertEquals("Meeting segment 2", item.job.displayName)

        // Reload from disk: the fields survive a process restart.
        val reloaded = PendingStore(dir)
        val again = reloaded.get(item.requestId)
        assertEquals("meeting-abc", again?.job?.meetingId)
        assertEquals(1, again?.job?.segmentIndex)
        assertEquals("meeting", again?.job?.source)
    }

    @Test fun legacyJobSidecarWithoutMeetingFieldsStillLoads() {
        val dir = temp.newFolder()
        val id = UUID.randomUUID().toString()
        // A sidecar written by the previous app version: no meetingId, no
        // segmentIndex, no source.
        File(dir, "job_$id.json").writeText(
            """{"schemaVersion":1,"requestId":"$id","createdAtMs":1,""" +
                """"audioName":"job_$id.ogg","displayName":"Voice recording",""" +
                """"format":"ogg","target":{"hostIdentity":"h","host":"127.0.0.1",""" +
                """"port":9000,"destination":"phone","textFilters":false},"state":"pending"}"""
        )
        File(dir, "job_$id.ogg").writeText("audio")
        val store = PendingStore(dir)
        val item = store.list().single()
        assertNull(item.job.meetingId)
        assertNull(item.job.segmentIndex)
        assertNull(item.job.source)
        // Legacy ogg recordings keep the short client, not the meeting plan.
        assertFalse(PendingStore.uploadPlan(item.job).longTimeout)
    }

    @Test fun pruningNeverTouchesAnInProgressMeetingSegment() {        val dir = temp.newFolder()
        val target = JobTarget("host", "127.0.0.1", 9000, "phone", false)
        val store = PendingStore(dir)
        val item = store.beginRecording(
            target, displayName = "Meeting segment 1",
            source = PendingStore.SOURCE_MEETING, meetingId = "m1", segmentIndex = 0,
        )
        // Age the sidecar far beyond the retention window.
        File(dir, "job_${item.requestId}.json").setLastModified(
            System.currentTimeMillis() - 400L * 86_400_000L
        )
        assertEquals(0, store.pruneCompleted(System.currentTimeMillis()))
        assertTrue(item.file.exists())
        assertTrue(File(dir, "job_${item.requestId}.json").exists())
    }

    @Test fun discardingAMeetingDropsOnlyItsUnsentSegments() {
        val dir = temp.newFolder()
        val target = JobTarget("host", "127.0.0.1", 9000, "phone", false)
        val store = PendingStore(dir)
        fun segment(meeting: String, index: Int) = store.beginRecording(
            target, displayName = "Meeting segment ${index + 1}",
            source = PendingStore.SOURCE_MEETING, meetingId = meeting, segmentIndex = index,
        )
        val first = segment("meeting-a", 0)
        val second = segment("meeting-a", 1)
        val other = segment("meeting-b", 0)
        // Pretend the first segment already reached the host.
        store.sealRecording(first.requestId)
        store.park(first.requestId)
        File(dir, "job_${first.requestId}.json").writeText(
            File(dir, "job_${first.requestId}.json").readText().replace("\"pending\"", "\"complete\"")
        )

        assertEquals(1, store.discardMeeting("meeting-a"))
        // The unsent segment is tombstoned and its audio is deleted. The
        // sidecar stays so a crash cannot resurrect the job.
        assertFalse(second.file.exists())
        assertTrue(File(dir, "job_${second.requestId}.json").readText().contains("\"discarded\""))
        // The completed segment and the other meeting's open segment are
        // untouched, and the other meeting's audio is still there.
        assertTrue(File(dir, "job_${first.requestId}.json").readText().contains("\"complete\""))
        assertTrue(other.file.exists())
        assertTrue(File(dir, "job_${other.requestId}.json").readText().contains("\"recording\""))
    }
}
