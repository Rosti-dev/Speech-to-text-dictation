package com.srs.android.data

import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.time.ZoneId

/**
 * Notes are local-only, so these tests are the whole guarantee: they survive a
 * new store instance, an edit keeps its identity, and an export contains every
 * note in reading order. No Android APIs are touched.
 */
class NotesStoreTest {

    @get:Rule
    val temp = TemporaryFolder()

    private fun store() = NotesStore(temp.root)

    private suspend fun awaitNotes(store: NotesStore, count: Int): List<NoteEntry> =
        withTimeout(5_000) { store.notes.first { it.size == count } }

    @Test
    fun `notes survive a new store instance`() = runBlocking {
        val first = store()
        first.add("first note")
        first.add("second note")
        awaitNotes(first, 2)

        val second = store()
        val loaded = awaitNotes(second, 2)
        assertEquals(listOf("second note", "first note"), loaded.map { it.text })
    }

    @Test
    fun `edit keeps the id and updates the text`() = runBlocking {
        val store = store()
        val note = store.add("draft")!!
        awaitNotes(store, 1)
        val before = store.notes.first().single().updatedAtMs

        assertTrue(store.update(note.id, "  final  "))

        val after = store.notes.first().single()
        assertEquals(note.id, after.id)
        assertEquals("final", after.text)
        assertTrue(after.updatedAtMs >= before)
    }

    @Test
    fun `delete and clear remove only what they should`() = runBlocking {
        val store = store()
        val a = store.add("a")!!
        store.add("b")
        awaitNotes(store, 2)

        store.delete(a.id)
        assertEquals(listOf("b"), store.notes.first().map { it.text })

        store.clearAll()
        assertTrue(store.notes.first().isEmpty())
    }

    @Test
    fun `blank notes are rejected`() = runBlocking {
        val store = store()
        assertNull(store.add("   "))
        assertFalse(store.update(1L, " "))
    }

    @Test
    fun `corrupt lines are skipped`() {
        temp.newFile("notes.jsonl").writeText(
            "{\"id\":1,\"text\":\"good\",\"createdAtMs\":1000,\"updatedAtMs\":1000}\n" +
                "not json\n"
        )
        val store = store()
        val loaded = runBlocking {
            withTimeout(5_000) { store.notes.first { it.isNotEmpty() } }
        }
        assertEquals(listOf("good"), loaded.map { it.text })
    }

    @Test
    fun `export is oldest first and marks edits`() {
        val notes = listOf(
            NoteEntry(2, "newer", 2_000, 2_000),
            NoteEntry(1, "older", 1_000, 3_000),
        )
        val text = buildNotesMarkdown(notes, 10_000, ZoneId.of("UTC"))
        assertTrue(text.indexOf("older") < text.indexOf("newer"))
        assertTrue(text.contains("_Edited:"))
        assertTrue(text.contains("Exported:"))
    }

    @Test
    fun `headline round trips and is exported`() = runBlocking {
        val store = store()
        val note = store.add("body text", title = "  Groceries  ")!!
        awaitNotes(store, 1)
        assertEquals("Groceries", note.title)
        assertTrue(store.update(note.id, "body text", title = "Shopping list"))
        val updated = store.notes.first().single()
        assertEquals("Shopping list", updated.title)
        val markdown = buildNotesMarkdown(listOf(updated), 10_000, ZoneId.of("UTC"))
        assertTrue(markdown.contains("- Shopping list"))
    }

    @Test
    fun `call segments append to one note`() = runBlocking {
        val store = store()
        store.appendCall("call-1", "Call 10:30", "hello")
        store.appendCall("call-1", "Call 10:30", "world")
        store.appendCall("call-2", "Call 11:00", "other")
        val notes = withTimeout(5_000) { store.notes.first { it.size == 2 } }
        val call = notes.single { it.callGroupId == "call-1" }
        assertEquals("Call 10:30", call.title)
        assertEquals("hello\nworld", call.text)
        assertEquals("other", notes.single { it.callGroupId == "call-2" }.text)
    }

    @Test
    fun `empty export still has a header`() {
        val text = buildNotesMarkdown(emptyList(), 0, ZoneId.of("UTC"))
        assertTrue(text.startsWith("# VoxNote notes"))
        assertTrue(text.contains("No notes."))
    }

    @Test
    fun `replayed call segment is idempotent and metadata merges`() = runBlocking {
        val store = store()
        val details = CallNoteDetails(
            startedAtMs = 1_000,
            withName = "Alice",
            appLabel = "WhatsApp",
            audioFiles = listOf("call_audio/call-1/a.ogg"),
        )
        store.appendCall("call-1", "Call 10:30", "hello", segmentId = "seg-1", details = details)
        // Same upload replayed after a crash: text must not duplicate.
        store.appendCall("call-1", "Call 10:30", "hello", segmentId = "seg-1", details = details)
        store.appendCall(
            "call-1", "Call 10:30", "world", segmentId = "seg-2",
            details = details.copy(
                endedAtMs = 5_000,
                audioFiles = listOf("call_audio/call-1/a.ogg", "call_audio/call-1/b.ogg"),
            ),
        )
        val note = withTimeout(5_000) { store.notes.first { it.isNotEmpty() } }.single()
        assertEquals("hello\nworld", note.text)
        assertEquals(listOf("seg-1", "seg-2"), note.callSegmentIds)
        assertEquals("Alice", note.callWith)
        assertEquals("WhatsApp", note.callApp)
        assertEquals(1_000L, note.callStartedAtMs)
        assertEquals(5_000L, note.callEndedAtMs)
        assertEquals(2, note.callAudio.size)
    }

    @Test
    fun `metadata only call placeholder survives edits and later transcript`() = runBlocking {
        val store = store()
        val placeholder = store.upsertCall(
            "call-2", "Call 11:00",
            details = CallNoteDetails(2_000, withName = "Bob", appLabel = "Phone"),
        )!!
        assertEquals("", placeholder.text)
        assertTrue(store.update(placeholder.id, "my own note", title = "Renamed call"))
        store.appendCall("call-2", "Call 11:00", "transcript", segmentId = "seg-9")
        store.updateCallDetails("call-2", CallNoteDetails(2_000, endedAtMs = 8_000, withName = "Bob", appLabel = "Phone"))
        val note = withTimeout(5_000) { store.notes.first { it.isNotEmpty() } }.single()
        assertEquals("Renamed call", note.title)
        assertEquals("my own note\ntranscript", note.text)
        assertEquals(8_000L, note.callEndedAtMs)
        assertEquals("Bob", note.callWith)
    }

    @Test
    fun `call metadata and audio are exported`() = runBlocking {
        val store = store()
        store.upsertCall(
            "call-3", "Call 12:00",
            details = CallNoteDetails(
                3_000, endedAtMs = 4_000, withName = "Carol", appLabel = "WhatsApp",
                audioFiles = listOf("call_audio/call-3/a.ogg"),
            ),
        )
        val note = withTimeout(5_000) { store.notes.first { it.isNotEmpty() } }.single()
        val markdown = buildNotesMarkdown(listOf(note), 10_000, ZoneId.of("UTC"))
        assertTrue(markdown.contains("With: Carol"))
        assertTrue(markdown.contains("App: WhatsApp"))
        assertTrue(markdown.contains("Call audio kept: 1 segment(s)"))
    }

    @Test
    fun `deleteByCallGroup removes only that call`() = runBlocking {
        val store = store()
        store.appendCall("call-a", "A", "one")
        store.appendCall("call-b", "B", "two")
        withTimeout(5_000) { store.notes.first { it.size == 2 } }
        assertTrue(store.deleteByCallGroup("call-a"))
        assertEquals(listOf("call-b"), store.notes.first().map { it.callGroupId })
    }
}
