package com.srs.android.audio

import com.srs.android.data.CallAudioStore
import com.srs.android.data.CallMeta
import com.srs.android.data.CallMetaStore
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

/**
 * Pure JVM tests for call audio retention, call metadata storage and the
 * best-effort caller identity helpers. Android call/UI hooks are exercised by
 * the Kotlin compiler and device tests; these pin the file and selection logic.
 */
class CallDataTest {

    @get:Rule
    val temp = TemporaryFolder()

    private fun source(name: String, bytes: Int): File =
        File(temp.root, name).apply { writeBytes(ByteArray(bytes) { it.toByte() }) }

    @Test
    fun `call audio retain copies idempotently and deletes per call`() {
        val store = CallAudioStore(temp.root)
        val src = source("pending.ogg", 2048)
        val first = store.retain("call-1", "req-1", 0, src)
        val second = store.retain("call-1", "req-1", 0, src)
        assertNotNull(first)
        assertEquals(first, second)
        assertEquals("call_audio/call-1/seg_0000_req-1.ogg", first!!.relativePath)
        assertTrue(store.resolve(first.relativePath)!!.isFile)
        assertEquals(2048L, store.totalBytes(listOf(first.relativePath)))
        val removed = store.deleteSegment("call-1", "req-1")
        assertEquals(listOf(first.relativePath), removed)
        assertFalse(store.resolve(first.relativePath)?.isFile == true)
        store.retain("call-2", "req-2", 1, src)
        store.deleteAll()
        assertEquals(0L, store.totalBytes())
    }

    @Test
    fun `call audio respects per call cap and rejects path escape`() {
        val store = CallAudioStore(temp.root, maxBytesPerCall = 100)
        val small = source("small.ogg", 80)
        assertNotNull(store.retain("call-1", "a", 0, small))
        assertNull(store.retain("call-1", "b", 1, small))
        assertTrue(CallAudioStore(temp.root, maxBytesPerCall = 100).retain("call-2", "c", 2, small) != null)
        assertNull(store.resolve("../outside.ogg"))
    }

    @Test
    fun `call meta store persists active marker and abort tombstone`() {
        val dir = File(temp.root, "call_meta")
        val store = CallMetaStore(dir)
        val meta = CallMeta(callId = "call-1", startedAtMs = 100, appPackage = "com.whatsapp", appLabel = "WhatsApp")
        assertTrue(store.save(meta))
        store.setActive("call-1", 100)
        assertEquals(meta, store.load("call-1"))
        assertEquals("call-1", store.active()?.callId)
        assertEquals(1, store.listUnfinished().size)

        // A different call id must not clear the active marker.
        store.clearActiveIf("other")
        assertEquals("call-1", store.active()?.callId)
        store.clearActiveIf("call-1")
        assertNull(store.active())

        store.markAborted("call-1")
        assertTrue(store.isAborted("call-1"))
        assertFalse(store.isAborted("call-2"))
        store.save(meta.copy(endedAtMs = 500))
        assertTrue(store.listUnfinished().isEmpty())
    }

    @Test
    fun `meta and audio cleanup prune tombstones and orphan call audio`() {
        val metaDir = File(temp.root, "call_meta").apply { mkdirs() }
        val metaStore = CallMetaStore(metaDir)
        metaStore.save(CallMeta(callId = "keep-call", startedAtMs = 100))
        metaStore.markAborted("old-call")
        val marker = File(metaDir, "old-call.aborted")
        marker.setLastModified(1_000L)
        assertEquals(1, metaStore.pruneAborted(5_000L))
        assertFalse(marker.exists())
        assertEquals(setOf("keep-call"), metaStore.allCallIds())

        val audioStore = CallAudioStore(temp.root)
        val src = source("prune.ogg", 64)
        audioStore.retain("keep-call", "r1", 0, src)
        audioStore.retain("orphan-call", "r2", 0, src)
        assertEquals(1, audioStore.pruneOrphans(setOf("keep-call")))
        assertTrue(audioStore.resolve("call_audio/keep-call/seg_0000_r1.ogg")?.isFile == true)
        assertFalse(File(temp.root, "call_audio/orphan-call").exists())
    }

    @Test
    fun `call log chooser picks nearest row and name precedence`() {
        val rows = listOf(
            CallLogRow(dateMs = 10_000, number = "+111", cachedName = "Old", durationSec = 10, type = 1),
            CallLogRow(dateMs = 50_000, number = "+222", cachedName = "Alice", durationSec = 30, type = 2),
            CallLogRow(dateMs = 200_000, number = "+333", cachedName = "Later", durationSec = 5, type = 1),
        )
        assertEquals("+222", CallIdentityResolver.chooseCallLogRow(rows, 51_000, 80_000)?.number)
        assertEquals("+333", CallIdentityResolver.chooseCallLogRow(rows, 198_000, 200_000)?.number)
        assertNull(CallIdentityResolver.chooseCallLogRow(rows, 400_000, 410_000))
        // A previous call row 41 s earlier must not be attributed while the
        // current call's CallLog entry is not written yet.
        assertNull(CallIdentityResolver.chooseCallLogRow(rows.take(1), 51_000, 80_000))

        assertEquals("Contact", CallIdentityResolver.displayCallerName("Cached", "Contact", "+1"))
        assertEquals("Cached", CallIdentityResolver.displayCallerName("Cached", null, "+1"))
        assertEquals("+1", CallIdentityResolver.displayCallerName(null, null, "+1"))
        assertNull(CallIdentityResolver.displayCallerName(null, "  ", null))
    }

    @Test
    fun `window caller candidate skips call ui labels and times`() {
        val texts = listOf(
            "WhatsApp",
            "00:12",
            "End call",
            "Mute",
            "Alice",
            "Message",
        )
        assertEquals("Alice", CallIdentityResolver.chooseWindowCallerCandidate(texts, "WhatsApp"))
        assertEquals(
            "+49 123 456",
            CallIdentityResolver.chooseWindowCallerCandidate(listOf("Speaker", "+49 123 456"), "Phone"),
        )
        assertNull(CallIdentityResolver.chooseWindowCallerCandidate(listOf("End call", "WhatsApp", "01:02"), "WhatsApp"))
    }

    @Test
    fun `plausible caller texts returns all candidates and first matches choose`() {
        val texts = listOf(
            "WhatsApp",
            "00:12",
            "End call",
            "Alice",
            "Mute",
            "Bob",
            "+49 123 456",
        )
        val candidates = CallIdentityResolver.plausibleCallerTexts(texts, "WhatsApp")
        assertEquals(listOf("Alice", "Bob", "+49 123 456"), candidates)
        assertEquals(candidates.first(), CallIdentityResolver.chooseWindowCallerCandidate(texts, "WhatsApp"))
    }

    @Test
    fun `plausible caller texts applies the same number and name filters`() {
        val texts = listOf(
            "WhatsApp",
            "01:02",
            "+49 123 456",
            "123456",
            "123456789",
            "A",
            "One two three four five six seven",
            "Alice Smith",
        )
        val candidates = CallIdentityResolver.plausibleCallerTexts(texts, "WhatsApp")
        assertEquals(listOf("+49 123 456", "123456789", "Alice Smith"), candidates)
        assertEquals(
            "+49 123 456",
            CallIdentityResolver.chooseWindowCallerCandidate(texts, "WhatsApp"),
        )
    }

    @Test
    fun `plausible caller texts returns empty when only ui labels remain`() {
        val texts = listOf("End call", "WhatsApp", "01:02", "Mute", "123456")
        assertTrue(CallIdentityResolver.plausibleCallerTexts(texts, "WhatsApp").isEmpty())
        assertNull(CallIdentityResolver.chooseWindowCallerCandidate(texts, "WhatsApp"))
    }

    @Test
    fun `plausible caller texts accepts unicode digit numbers`() {
        val arabicDigits = "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669"
        val texts = listOf("WhatsApp", "01:02", arabicDigits, "Alice")
        assertEquals(listOf(arabicDigits, "Alice"), CallIdentityResolver.plausibleCallerTexts(texts, "WhatsApp"))
        assertEquals(arabicDigits, CallIdentityResolver.chooseWindowCallerCandidate(texts, "WhatsApp"))
    }
}
