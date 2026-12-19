package com.srs.android.data

import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class TranscriptStoreTest {

    @get:Rule
    val temp = TemporaryFolder()

    private fun store() = TranscriptStore(temp.root)

    @Test
    fun `deleteMany removes several entries`() = runBlocking {
        val store = store()
        store.append("one", "auto", "dev", jobId = "j1")
        store.append("two", "auto", "dev", jobId = "j2")
        store.append("three", "auto", "dev", jobId = "j3")
        val entries = store.entries.first()
        assertEquals(3, entries.size)
        val ids = entries.filter { it.text != "three" }.map { it.id }.toSet()
        assertEquals(2, ids.size)

        store.deleteMany(ids)

        assertEquals(listOf("three"), store.entries.first().map { it.text })
    }

    @Test
    fun `deleteMany empty set is a no-op`() = runBlocking {
        val store = store()
        store.append("keep", "auto", "dev", jobId = "j1")
        store.deleteMany(emptySet())
        assertEquals(listOf("keep"), store.entries.first().map { it.text })
    }

    @Test
    fun `deleteMany writes receipts so replayed jobs never re-append`() = runBlocking {
        val store = store()
        store.append("one", "auto", "dev", jobId = "j1")
        store.append("two", "auto", "dev", jobId = "j2")
        store.append("three", "auto", "dev", jobId = "j3")
        val entries = store.entries.first()
        val ids = entries.filter { it.text != "three" }.map { it.id }.toSet()
        store.deleteMany(ids)
        assertEquals(listOf("three"), store.entries.first().map { it.text })

        // Fresh instance: j1/j2 are known only via the receipts written by
        // deleteMany, so replaying those uploads must not re-append.
        val reopened = store()
        reopened.append("replay j1", "auto", "dev", jobId = "j1")
        reopened.append("replay j2", "auto", "dev", jobId = "j2")
        // Still-present j3 jobId is intact: replaying it must not duplicate.
        reopened.append("replay j3", "auto", "dev", jobId = "j3")

        val after = withTimeout(5_000) { reopened.entries.first { it.isNotEmpty() } }
        assertEquals(listOf("three"), after.map { it.text })
    }
}
