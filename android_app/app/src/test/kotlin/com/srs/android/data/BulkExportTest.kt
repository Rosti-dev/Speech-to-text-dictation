package com.srs.android.data

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.long
import kotlinx.serialization.json.int
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Test
import java.time.ZoneId

class BulkExportTest {

    private val utc = ZoneId.of("UTC")

    @Test
    fun `single transcript copy is raw text`() {
        val entry = TranscriptEntry(
            id = 1,
            text = "  raw\ntext  ",
            createdAtMs = 0,
            language = "auto",
            deviceName = "",
        )
        assertEquals("  raw\ntext  ", BulkExport.combinedTranscriptText(listOf(entry), utc))
        assertEquals("", BulkExport.combinedTranscriptText(emptyList(), utc))
    }

    @Test
    fun `multiple transcripts are oldest first with headers and blank line`() {
        val newer = TranscriptEntry(
            id = 2,
            text = "  newer text  ",
            createdAtMs = 3_600_000L,
            language = "auto",
            deviceName = "",
        )
        val older = TranscriptEntry(
            id = 1,
            text = " older text ",
            createdAtMs = 0L,
            language = "auto",
            deviceName = "",
        )
        val text = BulkExport.combinedTranscriptText(listOf(newer, older), utc)
        assertEquals(
            "[1970-01-01 00:00]\nolder text\n\n[1970-01-01 01:00]\nnewer text",
            text,
        )
    }

    @Test
    fun `single note copy is raw text`() {
        val note = NoteEntry(id = 1, text = "raw\nbody", createdAtMs = 1000, updatedAtMs = 1000)
        assertEquals("raw\nbody", BulkExport.combinedNotesText(listOf(note), utc))
        assertEquals("", BulkExport.combinedNotesText(emptyList(), utc))
    }

    @Test
    fun `multiple notes include title and call lines oldest first by display timestamp`() {
        val plain = NoteEntry(
            id = 1,
            text = " plain body ",
            createdAtMs = 1_800_000L, // 00:30
            updatedAtMs = 1_800_000L,
            title = "  Title  ",
        )
        // created at 00:00:10, but the call started at 01:00, so it sorts
        // after the plain note (00:30) by noteTimestamp, not createdAtMs.
        val call = NoteEntry(
            id = 2,
            text = "call body",
            createdAtMs = 10_000L,
            updatedAtMs = 10_000L,
            title = "",
            callGroupId = "call-1",
            callStartedAtMs = 3_600_000L,
            callWith = " Alice ",
            callApp = "WhatsApp",
        )
        val text = BulkExport.combinedNotesText(listOf(call, plain), utc)
        assertEquals(
            "[1970-01-01 00:30] - Title\nplain body\n\n" +
                "[1970-01-01 01:00]\nWith: Alice\nApp: WhatsApp\ncall body",
            text,
        )
    }

    @Test
    fun `call note copy omits blank optional metadata lines`() {
        val older = NoteEntry(
            id = 1,
            text = "first",
            createdAtMs = 0,
            updatedAtMs = 0,
        )
        val call = NoteEntry(
            id = 2,
            text = "second",
            createdAtMs = 1_000,
            updatedAtMs = 1_000,
            title = "Call",
            callGroupId = "call-1",
            callStartedAtMs = 1_000,
            callWith = "   ",
            callApp = null,
        )
        assertEquals(
            "[1970-01-01 00:00]\nfirst\n\n[1970-01-01 00:00] - Call\nsecond",
            BulkExport.combinedNotesText(listOf(call, older), utc),
        )
    }

    @Test
    fun `transcripts json is schema v1 allowlisted ordered and round trips`() {
        val newer = TranscriptEntry(
            id = 2,
            text = "new",
            createdAtMs = 2000,
            language = "de",
            deviceName = "Pixel",
            jobId = "secret-job-1",
            groupId = "group-1",
        )
        val older = TranscriptEntry(
            id = 1,
            text = "old",
            createdAtMs = 1000,
            language = "auto",
            deviceName = "",
            jobId = "secret-job-2",
            groupId = null,
        )
        val json = BulkExport.transcriptsJson(listOf(newer, older), exportedAtMs = 123456789L)
        val root = Json.parseToJsonElement(json).jsonObject
        assertEquals(setOf("schemaVersion", "exportedAtMs", "transcripts"), root.keys)
        assertEquals(1, root["schemaVersion"]!!.jsonPrimitive.int)
        assertEquals(123456789L, root["exportedAtMs"]!!.jsonPrimitive.long)
        val array = root["transcripts"]!!.jsonArray
        assertEquals(listOf(1L, 2L), array.map { it.jsonObject["id"]!!.jsonPrimitive.long })
        assertEquals("old", array[0].jsonObject["text"]!!.jsonPrimitive.content)
        assertEquals("new", array[1].jsonObject["text"]!!.jsonPrimitive.content)

        val plainKeys = array[0].jsonObject.keys
        assertEquals(setOf("id", "text", "createdAtMs", "language", "deviceName"), plainKeys)
        assertFalse(plainKeys.contains("groupId"))
        assertFalse(plainKeys.contains("jobId"))

        val groupKeys = array[1].jsonObject.keys
        assertEquals(setOf("id", "text", "createdAtMs", "language", "deviceName", "groupId"), groupKeys)
        assertEquals("group-1", array[1].jsonObject["groupId"]!!.jsonPrimitive.content)
        assertFalse(json.contains("secret-job"))

        val decoded = Json { ignoreUnknownKeys = true }
            .decodeFromString(TranscriptExportFile.serializer(), json)
        assertEquals(1, decoded.schemaVersion)
        assertEquals(123456789L, decoded.exportedAtMs)
        assertEquals(listOf(1L, 2L), decoded.transcripts.map { it.id })
        assertNull(decoded.transcripts[0].groupId)
        assertEquals("group-1", decoded.transcripts[1].groupId)
        assertEquals("Pixel", decoded.transcripts[1].deviceName)
    }

    @Test
    fun `notes json is schema v1 allowlisted ordered and round trips`() {
        val plain = NoteEntry(
            id = 1,
            text = "plain",
            createdAtMs = 1000,
            updatedAtMs = 1500,
            title = "T",
            callAudio = listOf("call_audio/secret/a.ogg"),
            callSegmentIds = listOf("secret-segment"),
        )
        val call = NoteEntry(
            id = 2,
            text = "call",
            createdAtMs = 2000,
            updatedAtMs = 2500,
            title = "",
            callGroupId = "call-1",
            callStartedAtMs = 500,
            callEndedAtMs = 900,
            callWith = "Alice",
            callApp = "Phone",
            callAudio = listOf("call_audio/call-1/secret.ogg"),
            callSegmentIds = listOf("segment-id"),
        )
        val json = BulkExport.notesJson(listOf(plain, call), exportedAtMs = 999L)
        val root = Json.parseToJsonElement(json).jsonObject
        assertEquals(setOf("schemaVersion", "exportedAtMs", "notes"), root.keys)
        assertEquals(1, root["schemaVersion"]!!.jsonPrimitive.int)
        assertEquals(999L, root["exportedAtMs"]!!.jsonPrimitive.long)
        val array = root["notes"]!!.jsonArray
        // Ordered by noteTimestamp: call started at 500, plain created at 1000.
        assertEquals(listOf(2L, 1L), array.map { it.jsonObject["id"]!!.jsonPrimitive.long })

        val callObj = array[0].jsonObject
        assertEquals(
            setOf(
                "id", "title", "text", "createdAtMs", "updatedAtMs",
                "callGroupId", "callStartedAtMs", "callEndedAtMs", "callWith", "callApp",
            ),
            callObj.keys,
        )
        assertFalse(callObj.containsKey("callAudio"))
        assertFalse(callObj.containsKey("callSegmentIds"))
        assertEquals("Alice", callObj["callWith"]!!.jsonPrimitive.content)

        val plainObj = array[1].jsonObject
        assertEquals(
            setOf("id", "title", "text", "createdAtMs", "updatedAtMs"),
            plainObj.keys,
        )
        assertFalse(plainObj.containsKey("callGroupId"))
        assertFalse(json.contains("secret"))
        assertFalse(json.contains("segment-id"))

        val decoded = Json { ignoreUnknownKeys = true }
            .decodeFromString(NoteExportFile.serializer(), json)
        assertEquals(1, decoded.schemaVersion)
        assertEquals(999L, decoded.exportedAtMs)
        assertEquals(listOf(2L, 1L), decoded.notes.map { it.id })
        assertEquals("Alice", decoded.notes[0].callWith)
        assertNull(decoded.notes[1].callGroupId)
    }
}
