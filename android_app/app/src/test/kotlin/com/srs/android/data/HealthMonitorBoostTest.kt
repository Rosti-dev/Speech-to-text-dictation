package com.srs.android.data

import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** boost(true) must wake a probe loop that is sleeping on unboosted backoff. */
class HealthMonitorBoostTest {
    @Test fun boostWakesSleepingProbeLoopForFastRecovery() = runBlocking {
        val calls = AtomicInteger(0)
        val server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse =
                if (calls.incrementAndGet() == 1) {
                    MockResponse().setResponseCode(500).setBody("error")
                } else {
                    MockResponse().setResponseCode(200)
                        .setHeader("Content-Type", "application/json")
                        .setBody(
                            """{"status":"ok","model":"parakeet","model_loaded":true,""" +
                                """"model_ready":true,"available_models":["parakeet"]}"""
                        )
                }
        }
        server.start()
        val api = SrsApi.forTests(lazy {
            OkHttpClient.Builder().retryOnConnectionFailure(false)
                .connectTimeout(1, TimeUnit.SECONDS).readTimeout(3, TimeUnit.SECONDS).build()
        })
        val monitor = HealthMonitor(api, { "" }, { "127.0.0.1" }, { server.port })
        try {
            monitor.start()
            await(10_000) { monitor.status.value is HealthMonitor.Status.Http }
            assertEquals(500, (monitor.status.value as HealthMonitor.Status.Http).code)
            // Unboosted, the first failure backs off for 20 s. Turning the
            // boost on must wake the sleeping loop and re-probe right away.
            val boostedAt = System.currentTimeMillis()
            monitor.boost(true)
            await(3_000) { monitor.status.value is HealthMonitor.Status.Ok }
            assertTrue(System.currentTimeMillis() - boostedAt < 3_000)
            val ok = monitor.status.value as HealthMonitor.Status.Ok
            assertTrue(ok.ready)
            assertEquals(2, calls.get())
        } finally {
            monitor.shutdown()
            server.shutdown()
        }
    }

    private suspend fun await(timeoutMs: Long, predicate: () -> Boolean) = withTimeout(timeoutMs) {
        while (!predicate()) delay(10)
    }
}
