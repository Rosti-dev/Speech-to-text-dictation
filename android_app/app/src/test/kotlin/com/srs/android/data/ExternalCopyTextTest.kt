package com.srs.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.ZoneId

class ExternalCopyTextTest {

    private val utc = ZoneId.of("UTC")
    // 2023-11-14T22:13:20Z
    private val t0 = 1_700_000_000_000L

    @Test
    fun `dictation transcript builds name, key and full text`() {
        val item = ExternalCopyText.transcriptItem(
            id = 0x12345L,
            createdAtMs = t0,
            text = "Hello world",
            source = "recording",
            deviceName = "Pixel 8",
            language = "de",
            zone = utc,
        )
        assertEquals("t:74565", item.key)
        assertEquals(CopyKind.TRANSCRIPT, item.kind)
        assertEquals("Transcripts", item.kind.folder)
        assertEquals("2023-11-14 2213 Dictation 2345.txt", item.fileName)
        assertEquals(t0, item.updatedAtMs)
        assertEquals(
            "VoxNote transcript\n" +
                "Kind: Dictation\n" +
                "Date: 2023-11-14 22:13\n" +
                "Device: Pixel 8\n" +
                "Language: de\n" +
                "\n" +
                "Hello world\n",
            item.text,
        )
    }

    @Test
    fun `transcript omits blank device and auto language`() {
        val item = ExternalCopyText.transcriptItem(
            id = 1L,
            createdAtMs = t0,
            text = "text",
            source = "recording",
            deviceName = "   ",
            language = "auto",
            zone = utc,
        )
        assertEquals(
            "VoxNote transcript\n" +
                "Kind: Dictation\n" +
                "Date: 2023-11-14 22:13\n" +
                "\n" +
                "text\n",
            item.text,
        )
        assertFalse(item.text.contains("Device:"))
        assertFalse(item.text.contains("Language:"))
    }

    @Test
    fun `transcript kind labels follow source and group`() {
        fun label(source: String?, groupId: String? = null): Pair<String, String> {
            val item = ExternalCopyText.transcriptItem(
                id = 0x12345L,
                createdAtMs = t0,
                text = "x",
                source = source,
                deviceName = "",
                language = "auto",
                groupId = groupId,
                zone = utc,
            )
            val kindLine = item.text.lineSequence().first { it.startsWith("Kind: ") }
            return kindLine.removePrefix("Kind: ") to item.fileName
        }

        assertEquals("Dictation" to "2023-11-14 2213 Dictation 2345.txt", label("recording"))
        assertEquals("Dictation" to "2023-11-14 2213 Dictation 2345.txt", label(""))
        assertEquals("Meeting" to "2023-11-14 2213 Meeting 2345.txt", label("meeting"))
        assertEquals("Meeting" to "2023-11-14 2213 Meeting 2345.txt", label("recording", "g1"))
        assertEquals("Meeting" to "2023-11-14 2213 Meeting 2345.txt", label(null, "g1"))
        assertEquals("Imported file" to "2023-11-14 2213 Imported file 2345.txt", label("import"))
        assertEquals("Call" to "2023-11-14 2213 Call 2345.txt", label("call"))
        // Old entries have no source, unknown values are not guessed.
        assertEquals("Transcript" to "2023-11-14 2213 Transcript 2345.txt", label(null))
        assertEquals("Transcript" to "2023-11-14 2213 Transcript 2345.txt", label("mystery"))
    }

    @Test
    fun `note builds name and text and marks edits`() {
        val plain = ExternalCopyText.noteItem(
            id = 0x12345L,
            createdAtMs = t0,
            updatedAtMs = t0,
            title = "Shopping",
            text = "Milk",
            callGroupId = null,
            callWith = null,
            callApp = null,
            callStartedAtMs = null,
            callEndedAtMs = null,
            zone = utc,
        )
        assertEquals("n:74565", plain.key)
        assertEquals(CopyKind.NOTE, plain.kind)
        assertEquals("Notes", plain.kind.folder)
        assertEquals("2023-11-14 2213 Note 2345.txt", plain.fileName)
        assertEquals(
            "VoxNote note\n" +
                "Title: Shopping\n" +
                "Created: 2023-11-14 22:13\n" +
                "\n" +
                "Milk\n",
            plain.text,
        )

        val edited = ExternalCopyText.noteItem(
            id = 0x12345L,
            createdAtMs = t0,
            updatedAtMs = t0 + 120_000L,
            title = "",
            text = "Bread",
            callGroupId = null,
            callWith = null,
            callApp = null,
            callStartedAtMs = null,
            callEndedAtMs = null,
            zone = utc,
        )
        assertEquals(t0 + 120_000L, edited.updatedAtMs)
        assertEquals(
            "VoxNote note\n" +
                "Created: 2023-11-14 22:13\n" +
                "Edited: 2023-11-14 22:15\n" +
                "\n" +
                "Bread\n",
            edited.text,
        )
        assertFalse(edited.text.contains("Title:"))
    }

    @Test
    fun `call note builds name, headers and duration`() {
        val item = ExternalCopyText.noteItem(
            id = 0x10L,
            createdAtMs = t0,
            updatedAtMs = t0,
            title = "Call Alice",
            text = "hello call",
            callGroupId = "call-1",
            callWith = "Alice",
            callApp = "WhatsApp",
            callStartedAtMs = t0,
            callEndedAtMs = t0 + 65_000L,
            zone = utc,
        )
        assertEquals("n:16", item.key)
        assertEquals(CopyKind.CALL, item.kind)
        assertEquals("Calls", item.kind.folder)
        assertEquals("2023-11-14 2213 Call 0010.txt", item.fileName)
        assertEquals(
            "VoxNote call note\n" +
                "Title: Call Alice\n" +
                "With: Alice\n" +
                "App: WhatsApp\n" +
                "Started: 2023-11-14 22:13\n" +
                "Ended: 2023-11-14 22:14\n" +
                "Duration: 01:05\n" +
                "\n" +
                "hello call\n",
            item.text,
        )
    }

    @Test
    fun `call note omits missing metadata and formats long durations`() {
        val bare = ExternalCopyText.noteItem(
            id = 7L,
            createdAtMs = t0,
            updatedAtMs = t0,
            title = "",
            text = "placeholder",
            callGroupId = "call-2",
            callWith = null,
            callApp = "  ",
            callStartedAtMs = null,
            callEndedAtMs = null,
            zone = utc,
        )
        assertEquals("2023-11-14 2213 Call 0007.txt", bare.fileName)
        assertEquals("VoxNote call note\n\nplaceholder\n", bare.text)

        val long = ExternalCopyText.noteItem(
            id = 8L,
            createdAtMs = t0,
            updatedAtMs = t0,
            title = "Call Bob",
            text = "body",
            callGroupId = "call-3",
            callWith = "",
            callApp = "Phone",
            callStartedAtMs = t0,
            callEndedAtMs = t0 + 3_661_000L,
            zone = utc,
        )
        assertTrue(long.text.contains("Started: 2023-11-14 22:13\n"))
        assertTrue(long.text.contains("Ended: 2023-11-14 23:14\n"))
        assertTrue(long.text.contains("Duration: 1:01:01\n"))
        assertFalse(long.text.contains("With:"))
        assertTrue(long.text.contains("App: Phone\n"))
    }

    @Test
    fun `ended before started omits duration`() {
        val item = ExternalCopyText.noteItem(
            id = 9L,
            createdAtMs = t0,
            updatedAtMs = t0,
            title = "",
            text = "x",
            callGroupId = "call-4",
            callWith = null,
            callApp = null,
            callStartedAtMs = t0 + 5_000L,
            callEndedAtMs = t0,
            zone = utc,
        )
        assertFalse(item.text.contains("Duration:"))
        assertTrue(item.text.contains("Started:"))
        assertTrue(item.text.contains("Ended:"))
    }

    @Test
    fun `duration formatting`() {
        assertEquals("00:00", ExternalCopyText.formatDuration(0L))
        assertEquals("00:00", ExternalCopyText.formatDuration(-5_000L))
        assertEquals("00:59", ExternalCopyText.formatDuration(59_999L))
        assertEquals("01:05", ExternalCopyText.formatDuration(65_000L))
        assertEquals("10:00", ExternalCopyText.formatDuration(600_000L))
        assertEquals("1:00:00", ExternalCopyText.formatDuration(3_600_000L))
        assertEquals("1:01:01", ExternalCopyText.formatDuration(3_661_000L))
    }

    @Test
    fun `sanitize keeps safe characters and replaces the rest`() {
        assertEquals(
            "2023-11-14 2213 My_Note_ a_b_c_d_e_f_g",
            ExternalCopyText.sanitizeName("2023-11-14 2213 My/Note: a*b?c\"d<e>f|g"),
        )
        assertEquals("Kopien f_r alle", ExternalCopyText.sanitizeName("Kopien für alle"))
        assertEquals("A-z 0.9_-", ExternalCopyText.sanitizeName("A-z 0.9_-"))
    }

    @Test
    fun `short id uses last four hex digits`() {
        val item = ExternalCopyText.transcriptItem(
            id = 0xabcdefL,
            createdAtMs = t0,
            text = "x",
            source = "recording",
            deviceName = "",
            language = "auto",
            zone = utc,
        )
        assertEquals("2023-11-14 2213 Dictation cdef.txt", item.fileName)
    }

    @Test
    fun `entry overloads map fields`() {
        val transcript = TranscriptEntry(
            id = 7L,
            text = "T",
            createdAtMs = t0,
            language = "de",
            deviceName = "D",
            source = "meeting",
        )
        val t = ExternalCopyText.transcriptItem(transcript, utc)
        assertEquals("t:7", t.key)
        assertEquals("2023-11-14 2213 Meeting 0007.txt", t.fileName)
        assertTrue(t.text.contains("Kind: Meeting\n"))
        assertTrue(t.text.contains("Language: de\n"))

        val note = NoteEntry(
            id = 12L,
            text = "body",
            createdAtMs = t0,
            updatedAtMs = t0,
            title = "Call",
            callGroupId = "g",
            callStartedAtMs = t0,
            callEndedAtMs = t0 + 5_000L,
        )
        val n = ExternalCopyText.noteItem(note, utc)
        assertEquals("n:12", n.key)
        assertEquals(CopyKind.CALL, n.kind)
        assertEquals("2023-11-14 2213 Call 000c.txt", n.fileName)
        assertTrue(n.text.startsWith("VoxNote call note\n"))
        assertTrue(n.text.contains("Duration: 00:05\n"))
    }
}
