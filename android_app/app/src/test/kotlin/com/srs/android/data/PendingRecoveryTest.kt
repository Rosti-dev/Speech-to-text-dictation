package com.srs.android.data

import com.srs.android.audio.AudioChunker
import com.srs.android.audio.RecordingPipeline
import com.srs.android.audio.RecordingSource
import java.io.File
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.serialization.json.Json
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** Automatic parked-dictation recovery with a loopback mock host. */
class PendingRecoveryTest {
    @get:Rule val temp = TemporaryFolder()

    private class Exchange {
        var response = MockResponse()
    }

    private class Host(private val responder: (Exchange, Int) -> Unit) : AutoCloseable {
        val requests = CopyOnWriteArrayList<Map<String, String>>()
        private val server = MockWebServer().apply {
            dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    requests.add(request.headers.toMultimap().mapKeys { it.key.lowercase() }.mapValues { it.value.first() })
                    val exchange = Exchange()
                    responder(exchange, requests.size)
                    return exchange.response
                }
            }
            start()
        }
        val port: Int get() = server.port
        val target: JobTarget get() = JobTarget("paired-host", "127.0.0.1", port, "phone", false)
        override fun close() { server.shutdown() }
    }

    private fun reply(exchange: Exchange, code: Int, body: String) {
        exchange.response = MockResponse().setResponseCode(code)
            .setHeader("Content-Type", "application/json").setBody(body)
    }

    private fun api(): SrsApi = SrsApi.forTests(lazy {
        OkHttpClient.Builder().retryOnConnectionFailure(false)
            .connectTimeout(1, TimeUnit.SECONDS).readTimeout(3, TimeUnit.SECONDS).build()
    })

    private val json = Json { ignoreUnknownKeys = true; encodeDefaults = true }

    private fun rewriteJob(store: PendingStore, id: String, transform: (AudioJob) -> AudioJob) {
        val file = File(store.dir, "job_$id.json")
        val job = json.decodeFromString(AudioJob.serializer(), file.readText())
        file.writeText(json.encodeToString(AudioJob.serializer(), transform(job)))
    }

    /** A finished (parked) recording job ready for the sweep worker. */
    private fun parkedPendingItem(
        store: PendingStore,
        target: JobTarget,
        automaticRetry: Boolean = true,
        nextAttemptAtMs: Long = 0L,
    ): PendingStore.PendingItem {
        val item = store.beginRecording(target)
        item.file.writeText("mock recording bytes")
        store.sealRecording(item.requestId)
        store.park(item.requestId)
        rewriteJob(store, item.requestId) {
            it.copy(automaticRetry = automaticRetry, nextAttemptAtMs = nextAttemptAtMs)
        }
        return store.get(item.requestId)!!
    }

    private suspend fun awaitCondition(predicate: () -> Boolean) = withTimeout(20_000) {
        while (!predicate()) delay(10)
    }

    private class MockRecorder : RecordingSource {
        @Volatile private var active = false
        @Volatile private var file: File? = null
        override fun start(outFile: File) { file = outFile; outFile.writeText("mock recording bytes"); active = true }
        override fun stop(): File? { active = false; return file }
        override fun stopQuiet() { stop() }
        override fun snapshotTo(dest: File): Boolean {
            if (!active) return false
            file!!.copyTo(dest)
            return true
        }
        override fun isActive() = active
        override fun maxAmplitude(): Int = if (active) 0 else 0
    }

    @Test fun parkedKeyboardRecordingRecoversWhenHostReadyFlipsWithoutExplicitFlush() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"hello again"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val ready = AtomicBoolean(false)
            val recorder = MockRecorder()
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val history = CopyOnWriteArrayList<String>()
            val target = host.target.copy(destination = "phone", textFilters = false)
            val pipeline = RecordingPipeline(recorder, AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { target }, hostOutputAllowed = { false }, hostReady = { ready.get() },
                recoverPending = true, persistTranscript = { _, text -> history.add(text) })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                pipeline.start(RecordingPipeline.Mode.BATCH)
                awaitCondition { recorder.isActive() }
                pipeline.stop()
                awaitCondition {
                    events.any { it is RecordingPipeline.Event.Parked } && store.list().isNotEmpty()
                }
                val parked = events.filterIsInstance<RecordingPipeline.Event.Parked>().single()
                assertTrue(parked.retryable)
                assertEquals("phone", parked.destination)
                assertEquals(0, host.requests.size)
                assertNull(pipeline.sessionId)
                ready.set(true)
                withTimeout(8_000) {
                    awaitCondition { events.any { it is RecordingPipeline.Event.Recovered } }
                }
                val recovered = events.filterIsInstance<RecordingPipeline.Event.Recovered>().single()
                assertEquals("hello again", recovered.text)
                assertEquals("phone", recovered.destination)
                assertEquals(parked.sessionId, recovered.sessionId)
                assertTrue(store.list().isEmpty())
                assertFalse(File(store.dir, "job_${parked.sessionId}.ogg").exists())
                assertEquals(listOf("hello again"), history.toList())
                assertEquals(1, host.requests.size)
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun busyRetryRecoversWhenReadyTransitionIsSwallowed() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"recovered after busy"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val history = CopyOnWriteArrayList<String>()
            val target = host.target.copy(destination = "phone", textFilters = false)
            // Hold the process-wide dispatcher before the worker can run.
            PendingStore.sweepLock.set(true)
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { target }, hostOutputAllowed = { false }, hostReady = { true },
                recoverPending = true, persistTranscript = { _, text -> history.add(text) })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                parkedPendingItem(store, target)
                pipeline.flushPending()
                delay(1_500)
                assertEquals(0, host.requests.size)
                PendingStore.sweepLock.set(false)
                // No further flushPending: the worker's 1 s Busy retry must recover.
                withTimeout(8_000) {
                    awaitCondition { events.any { it is RecordingPipeline.Event.Recovered } }
                }
                assertEquals("recovered after busy", events.filterIsInstance<RecordingPipeline.Event.Recovered>().single().text)
                assertTrue(store.list().isEmpty())
                assertEquals(listOf("recovered after busy"), history.toList())
                assertEquals(1, host.requests.size)
            } finally {
                PendingStore.sweepLock.set(false)
                pipeline.shutdown()
                collect.cancelAndJoin()
            }
        }
    }

    @Test fun nextAttemptAtIsRespectedThenRetried() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"not before due"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val history = CopyOnWriteArrayList<String>()
            val target = host.target.copy(destination = "phone", textFilters = false)
            parkedPendingItem(store, target, nextAttemptAtMs = System.currentTimeMillis() + 1_500L)
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { target }, hostOutputAllowed = { false }, hostReady = { true },
                recoverPending = true, persistTranscript = { _, text -> history.add(text) })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                delay(600)
                assertEquals(0, host.requests.size)
                assertTrue(events.none { it is RecordingPipeline.Event.Recovered })
                withTimeout(8_000) {
                    awaitCondition { events.any { it is RecordingPipeline.Event.Recovered } }
                }
                assertEquals("not before due", events.filterIsInstance<RecordingPipeline.Event.Recovered>().single().text)
                assertTrue(store.list().isEmpty())
                assertEquals(listOf("not before due"), history.toList())
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun workerIdleWithEmptyQueueMakesNoRequests() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"unexpected"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val target = host.target.copy(destination = "phone", textFilters = false)
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { target }, hostOutputAllowed = { false }, hostReady = { true },
                recoverPending = true, persistTranscript = { _, _ -> fail("No job to persist") })
            try {
                pipeline.flushPending()
                delay(700)
                assertEquals(0, host.requests.size)
            } finally { pipeline.shutdown() }
        }
    }

    @Test fun workerIdleWithOnlyNonRetryableJobMakesNoRequests() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"unexpected"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val target = host.target.copy(destination = "phone", textFilters = false)
            parkedPendingItem(store, target, automaticRetry = false)
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { target }, hostOutputAllowed = { false }, hostReady = { true },
                recoverPending = true, persistTranscript = { _, _ -> fail("Non-retryable job must not persist") })
            try {
                pipeline.flushPending()
                delay(700)
                assertEquals(0, host.requests.size)
                assertEquals(1, store.list().size)
            } finally { pipeline.shutdown() }
        }
    }

    @Test fun retryable503FiresCallbackAndKeepsAutomaticRetry() = runBlocking {
        Host { exchange, _ -> reply(exchange, 503, """{"detail":{"code":"queue_full"}}""") }.use { host ->
            val callbacks = CopyOnWriteArrayList<Unit>()
            val store = PendingStore(temp.newFolder(), onRetryablePending = { callbacks.add(Unit) })
            val target = host.target.copy(destination = "phone", textFilters = false)
            val item = parkedPendingItem(store, target)
            callbacks.clear() // ignore the helper's own park()
            val outcome = store.process(item, api(), "token", target,
                allowHostOutput = false, persist = { _, _ -> }, now = { 1_000L }, wait = {})
            assertTrue(outcome is PendingStore.Outcome.Retained)
            assertEquals(1, callbacks.size)
            assertTrue(store.get(item.requestId)!!.job.automaticRetry)
            assertEquals(3, host.requests.size)
        }
    }

    @Test fun nonRetryable400DoesNotFireCallbackFromProcess() = runBlocking {
        Host { exchange, _ -> reply(exchange, 400, """{"detail":{"code":"bad_audio"}}""") }.use { host ->
            val callbacks = CopyOnWriteArrayList<Unit>()
            val store = PendingStore(temp.newFolder(), onRetryablePending = { callbacks.add(Unit) })
            val target = host.target.copy(destination = "phone", textFilters = false)
            val item = parkedPendingItem(store, target)
            callbacks.clear() // ignore the helper's own park()
            val outcome = store.process(item, api(), "token", target,
                allowHostOutput = false, persist = { _, _ -> }, now = { 1_000L }, wait = {})
            assertTrue(outcome is PendingStore.Outcome.Retained)
            assertEquals(0, callbacks.size)
            assertFalse(store.get(item.requestId)!!.job.automaticRetry)
            assertEquals(1, host.requests.size)
        }
    }

    @Test fun parkOnRetryableJobFiresCallbackAfterReleasingLock() {
        val storeRef = arrayOfNulls<PendingStore>(1)
        var calls = 0
        var heldLock: Boolean? = null
        val store = PendingStore(temp.newFolder(), onRetryablePending = {
            calls++
            heldLock = Thread.holdsLock(storeRef[0]!!)
        })
        storeRef[0] = store
        val target = JobTarget("paired-host", "127.0.0.1", 9000, "phone", false)
        val item = store.beginRecording(target)
        item.file.writeText("audio")
        store.sealRecording(item.requestId)
        assertEquals(0, calls)
        store.park(item.requestId)
        assertEquals(1, calls)
        assertEquals(false, heldLock)
        // Already parked in a retryable state: still notifies.
        store.park(item.requestId)
        assertEquals(2, calls)
        // Non-retryable job never notifies from park().
        val manual = store.beginRecording(target)
        manual.file.writeText("audio")
        store.sealRecording(manual.requestId)
        rewriteJob(store, manual.requestId) { it.copy(automaticRetry = false) }
        store.park(manual.requestId)
        assertEquals(2, calls)
    }

    @Test fun oneShotFlushStillRecoversWhenRecoverPendingIsFalse() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"one shot"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val history = CopyOnWriteArrayList<String>()
            val target = host.target.copy(destination = "phone", textFilters = false)
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { target }, hostOutputAllowed = { false },
                recoverPending = false, persistTranscript = { _, text -> history.add(text) })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                parkedPendingItem(store, target)
                delay(300)
                assertEquals(0, host.requests.size)
                pipeline.flushPending()
                withTimeout(8_000) {
                    awaitCondition { events.any { it is RecordingPipeline.Event.Recovered } }
                }
                assertEquals("one shot", events.filterIsInstance<RecordingPipeline.Event.Recovered>().single().text)
                assertTrue(store.list().isEmpty())
                assertEquals(listOf("one shot"), history.toList())
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun storedResponseJobPersistsWithoutPairingOrHost() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"unexpected upload"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val history = CopyOnWriteArrayList<String>()
            val target = host.target.copy(destination = "phone", textFilters = false)
            val item = parkedPendingItem(store, target)
            rewriteJob(store, item.requestId) {
                it.copy(
                    response = AsrResponse("stored text"),
                    state = "succeeded",
                    automaticRetry = false,
                    nextAttemptAtMs = Long.MAX_VALUE,
                )
            }
            val ready = AtomicBoolean(false)
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "" }, { "auto" },
                store, { target }, hostOutputAllowed = { false }, hostReady = { ready.get() },
                recoverPending = true, persistTranscript = { _, text -> history.add(text) })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                withTimeout(8_000) {
                    awaitCondition { events.any { it is RecordingPipeline.Event.Recovered } }
                }
                val recovered = events.filterIsInstance<RecordingPipeline.Event.Recovered>().single()
                assertEquals("stored text", recovered.text)
                assertEquals("phone", recovered.destination)
                assertEquals(item.requestId, recovered.sessionId)
                assertEquals(listOf("stored text"), history.toList())
                assertTrue(store.list().isEmpty())
                assertFalse(File(store.dir, "job_${item.requestId}.ogg").exists())
                assertEquals("complete", store.get(item.requestId)?.job?.state)
                assertEquals(0, host.requests.size)
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun localRetainedIncompleteImportDoesNotStarveLaterRecording() = runBlocking {
        Host { exchange, _ -> reply(exchange, 200, """{"text":"good text"}""") }.use { host ->
            val store = PendingStore(temp.newFolder())
            val events = CopyOnWriteArrayList<RecordingPipeline.Event>()
            val history = CopyOnWriteArrayList<String>()
            val target = host.target.copy(destination = "phone", textFilters = false)
            val bad = "incomplete audio".byteInputStream().use {
                store.importAudio(it, "bad.mp3", target, createdAtMs = 1_000L)
            }
            rewriteJob(store, bad.requestId) {
                it.copy(audioComplete = false, automaticRetry = true, nextAttemptAtMs = 0L)
            }
            val good = parkedPendingItem(store, target)
            val pipeline = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
                store, { target }, hostOutputAllowed = { false }, hostReady = { true },
                recoverPending = true, persistTranscript = { _, text -> history.add(text) })
            val collect = launch(start = CoroutineStart.UNDISPATCHED) { pipeline.events.collect { events.add(it) } }
            try {
                val started = System.currentTimeMillis()
                withTimeout(8_000) {
                    awaitCondition { events.any { it is RecordingPipeline.Event.Recovered } }
                }
                assertTrue(System.currentTimeMillis() - started < 8_000)
                val recovered = events.filterIsInstance<RecordingPipeline.Event.Recovered>().single()
                assertEquals("good text", recovered.text)
                assertEquals(good.requestId, recovered.sessionId)
                assertEquals(listOf("good text"), history.toList())
                // The incomplete import stays parked; only the good job completed.
                assertEquals(listOf(bad.requestId), store.list().map { it.requestId })
                assertEquals(1, host.requests.size)
                delay(300)
                assertEquals(1, host.requests.size)
            } finally { pipeline.shutdown(); collect.cancelAndJoin() }
        }
    }

    @Test fun recoveryWorkerCountTracksLivePipelines() {
        val store = PendingStore(temp.newFolder())
        val target = JobTarget("paired-host", "127.0.0.1", 9000, "phone", false)
        val before = RecordingPipeline.activeRecoveryCount()
        val live = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
            store, { target }, recoverPending = true, persistTranscript = { _, _ -> })
        assertEquals(before + 1, RecordingPipeline.activeRecoveryCount())
        val oneShot = RecordingPipeline(MockRecorder(), AudioChunker(temp.newFolder()), api(), { "token" }, { "auto" },
            store, { target }, recoverPending = false, persistTranscript = { _, _ -> })
        assertEquals(before + 1, RecordingPipeline.activeRecoveryCount())
        live.shutdown()
        live.shutdown()
        assertEquals(before, RecordingPipeline.activeRecoveryCount())
        oneShot.shutdown()
        assertEquals(before, RecordingPipeline.activeRecoveryCount())
    }
}
