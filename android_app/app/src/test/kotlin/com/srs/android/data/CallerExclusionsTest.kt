package com.srs.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pure JVM tests for the excluded-caller helpers: normalization, prefix
 * tolerant number matching, identity extraction, matching rules, entries and
 * JSON persistence.
 */
class CallerExclusionsTest {

    @Test
    fun `normalizeDigits keeps ascii and unicode digits and strips 00 prefix`() {
        assertEquals("0123456789", CallerExclusions.normalizeDigits("\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669"))
        assertEquals("4930123456", CallerExclusions.normalizeDigits("0049 30 123456"))
        assertEquals("4930123456", CallerExclusions.normalizeDigits("+49 (30) 123-456"))
        assertEquals("491701234567", CallerExclusions.normalizeDigits("+49 (0) 170 1234567"))
        assertEquals("030123456", CallerExclusions.normalizeDigits("030/123 456"))
        assertNull(CallerExclusions.normalizeDigits(null))
        assertNull(CallerExclusions.normalizeDigits(""))
        assertNull(CallerExclusions.normalizeDigits("   "))
        assertNull(CallerExclusions.normalizeDigits("abc"))
        assertNull(CallerExclusions.normalizeDigits("00"))
    }

    @Test
    fun `isNumberLike requires dial chars and at least seven digits`() {
        assertTrue(CallerExclusions.isNumberLike("+49 30 123456"))
        assertTrue(CallerExclusions.isNumberLike("(030) 123-456"))
        assertTrue(CallerExclusions.isNumberLike("1234567"))
        assertFalse(CallerExclusions.isNumberLike("123456"))
        assertFalse(CallerExclusions.isNumberLike("Alice"))
        assertFalse(CallerExclusions.isNumberLike("1234567 ext"))
        assertFalse(CallerExclusions.isNumberLike(""))
        assertFalse(CallerExclusions.isNumberLike(null))
    }

    @Test
    fun `nameKey trims collapses and lowercases names only`() {
        assertEquals("alice smith", CallerExclusions.nameKey("  Alice   Smith "))
        assertEquals("müller", CallerExclusions.nameKey("Müller"))
        assertNull(CallerExclusions.nameKey("A"))
        assertNull(CallerExclusions.nameKey("   "))
        assertNull(CallerExclusions.nameKey("123456789"))
        assertNull(CallerExclusions.nameKey("+49 123 456 789"))
        assertNull(CallerExclusions.nameKey("12345"))
        assertNull(CallerExclusions.nameKey(null))
    }

    @Test
    fun `numberKey normalizes and requires four digits`() {
        assertEquals("num:491701234567", CallerExclusions.numberKey("+49 170 1234567"))
        assertEquals("num:030123456", CallerExclusions.numberKey("030 123456"))
        assertEquals("num:4930123456", CallerExclusions.numberKey("0049 30 123456"))
        assertNull(CallerExclusions.numberKey("123"))
        assertNull(CallerExclusions.numberKey("abc"))
        assertNull(CallerExclusions.numberKey(null))
    }

    @Test
    fun `numbersMatch handles prefix variants without mobile or area collisions`() {
        // German mobile +49 vs national 0 trunk.
        assertTrue(CallerExclusions.numbersMatch("491701234567", "01701234567"))
        // German landline +49 30 vs 030.
        assertTrue(CallerExclusions.numbersMatch("4930123456", "030123456"))
        // US +1 vs national 10-digit.
        assertTrue(CallerExclusions.numbersMatch("15551234567", "5551234567"))
        // 00-prefixed international number normalizes to the same digits.
        assertTrue(CallerExclusions.numbersMatch("4930123456", "004930123456".let { CallerExclusions.normalizeDigits(it)!! }))
        // Country code followed by a trunk 0 variant.
        assertTrue(CallerExclusions.numbersMatch("4901701234567", "491701234567"))
        assertTrue(CallerExclusions.numbersMatch("4901701234567", "01701234567"))

        // Different German mobile prefixes must not collide.
        assertFalse(CallerExclusions.numbersMatch("491701234567", "01601234567"))
        // Different US area codes must not collide.
        assertFalse(CallerExclusions.numbersMatch("15551234567", "5559876543"))
        assertFalse(CallerExclusions.numbersMatch("5551234567", "5559876543"))
        // Short numbers match only exactly (no suffix match under 8 digits).
        assertTrue(CallerExclusions.numbersMatch("1234", "1234"))
        assertFalse(CallerExclusions.numbersMatch("1234567", "12345678"))
        assertFalse(CallerExclusions.numbersMatch("1234", "91234"))
    }

    @Test
    fun `identitiesFromCall extracts number and name or number-like name`() {
        val both = CallerExclusions.identitiesFromCall("+49 170 1234567", "Alice")
        assertEquals(setOf("491701234567"), both.numbers)
        assertEquals(setOf("alice"), both.names)

        val numberLikeName = CallerExclusions.identitiesFromCall(null, "+49 170 1234567")
        assertEquals(setOf("491701234567"), numberLikeName.numbers)
        assertTrue(numberLikeName.names.isEmpty())

        val nameOnly = CallerExclusions.identitiesFromCall("12", "Bob")
        assertTrue(nameOnly.numbers.isEmpty())
        assertEquals(setOf("bob"), nameOnly.names)

        val junk = CallerExclusions.identitiesFromCall("12", "A")
        assertTrue(junk.isEmpty)
        assertTrue(CallerExclusions.identitiesFromCall(null, null).isEmpty)
    }

    @Test
    fun `identitiesFromWindowTexts filters app label and supports allowNames false`() {
        val texts = listOf("WhatsApp", "00:12", "End call", "Alice", "+49 170 1234567")
        val all = CallerExclusions.identitiesFromWindowTexts(texts, "WhatsApp")
        assertEquals(setOf("491701234567"), all.numbers)
        assertEquals(setOf("alice"), all.names)

        val numbersOnly = CallerExclusions.identitiesFromWindowTexts(
            texts,
            "WhatsApp",
            allowNames = false,
        )
        assertEquals(setOf("491701234567"), numbersOnly.numbers)
        assertTrue(numbersOnly.names.isEmpty())
    }

    @Test
    fun `matches applies number match and avoids same-name different-number collisions`() {
        val numAndName = ExcludedCaller(
            keys = setOf("num:491701234567", "name:alice"),
            label = "Alice",
        )
        // Same number, different name -> matched by number.
        assertTrue(
            CallerExclusions.matches(
                listOf(numAndName),
                CallIdentities(numbers = setOf("491701234567"), names = setOf("bob")),
            )
        )
        // Same name, different number with a numeric entry -> ignored (numeric
        // entries match by number only).
        assertFalse(
            CallerExclusions.matches(
                listOf(numAndName),
                CallIdentities(numbers = setOf("491601234567"), names = setOf("alice")),
            )
        )
        // Same name with no number at all yet -> still ignored for a numeric entry.
        assertFalse(
            CallerExclusions.matches(
                listOf(numAndName),
                CallIdentities(names = setOf("alice")),
            )
        )

        val nameOnly = ExcludedCaller(keys = setOf("name:alice"), label = "Alice")
        // Call name-only vs entry name -> true.
        assertTrue(
            CallerExclusions.matches(
                listOf(nameOnly),
                CallIdentities(names = setOf("alice")),
            )
        )
        // Name-only entry vs call with a number and the same name -> true.
        assertTrue(
            CallerExclusions.matches(
                listOf(nameOnly),
                CallIdentities(numbers = setOf("491701234567"), names = setOf("alice")),
            )
        )
        // Name-only entry vs different name -> false.
        assertFalse(
            CallerExclusions.matches(
                listOf(nameOnly),
                CallIdentities(numbers = setOf("491701234567"), names = setOf("bob")),
            )
        )
        // Empty identities never match.
        assertFalse(CallerExclusions.matches(listOf(numAndName, nameOnly), CallIdentities()))
    }

    @Test
    fun `entryForCall builds keys label number and name`() {
        val numberAndName = CallerExclusions.entryForCall("+49 170 1234567", "Alice")
        assertNotNull(numberAndName)
        assertEquals(setOf("num:491701234567", "name:alice"), numberAndName!!.keys)
        assertEquals("Alice", numberAndName.label)
        assertEquals("+49 170 1234567", numberAndName.number)
        assertEquals("Alice", numberAndName.name)

        val numberLikeWithName = CallerExclusions.entryForCall(null, "+49 170 1234567")
        assertNotNull(numberLikeWithName)
        assertEquals(setOf("num:491701234567"), numberLikeWithName!!.keys)
        assertEquals("+49 170 1234567", numberLikeWithName.label)
        assertEquals("+49 170 1234567", numberLikeWithName.number)
        assertNull(numberLikeWithName.name)

        val withFallback = CallerExclusions.entryForCall("+49 170 1234567", null, "Alice")
        assertNotNull(withFallback)
        assertEquals(setOf("num:491701234567", "name:alice"), withFallback!!.keys)
        assertEquals("Alice", withFallback.label)
        assertEquals("Alice", withFallback.name)

        val numberLabel = CallerExclusions.entryForCall("+49 170 1234567", null)
        assertEquals("+49 170 1234567", numberLabel!!.label)

        val namePreferred = CallerExclusions.entryForCall(null, "Alice", "Bob")
        assertEquals("Alice", namePreferred!!.label)
        assertEquals(setOf("name:alice", "name:bob"), namePreferred.keys)

        val unusableNumber = CallerExclusions.entryForCall("12", "+49 170 1234567")
        assertNotNull(unusableNumber)
        assertEquals(setOf("num:491701234567"), unusableNumber!!.keys)
        assertEquals("+49 170 1234567", unusableNumber.label)
        assertEquals("+49 170 1234567", unusableNumber.number)
        assertNull(unusableNumber.name)

        assertNull(CallerExclusions.entryForCall(null, null, null))
        assertNull(CallerExclusions.entryForCall("12", "A", "??"))
        // Junk input must never throw.
        assertNull(CallerExclusions.entryForCall("!!!", "\u0000\t", "---"))
    }

    @Test
    fun `entryForNumberInput validates at least six digits`() {
        val entry = CallerExclusions.entryForNumberInput(" +49 170 1234567 ")
        assertNotNull(entry)
        assertEquals(setOf("num:491701234567"), entry!!.keys)
        assertEquals("+49 170 1234567", entry.label)
        assertEquals("+49 170 1234567", entry.number)
        assertNull(entry.name)

        val local = CallerExclusions.entryForNumberInput("030 123456")
        assertEquals(setOf("num:030123456"), local!!.keys)
        assertEquals("030 123456", local.label)

        val international00 = CallerExclusions.entryForNumberInput("0049 30 123456")
        assertEquals(setOf("num:4930123456"), international00!!.keys)

        val withTrunkZero = CallerExclusions.entryForNumberInput("+49 (0) 170 1234567")
        assertNotNull(withTrunkZero)
        assertEquals(setOf("num:491701234567"), withTrunkZero!!.keys)

        assertNotNull(CallerExclusions.entryForNumberInput("123456"))
        assertNull(CallerExclusions.entryForNumberInput("12345"))
        assertNull(CallerExclusions.entryForNumberInput("abc"))
        assertNull(CallerExclusions.entryForNumberInput("abc123456"))
        assertNull(CallerExclusions.entryForNumberInput(""))
        assertNull(CallerExclusions.entryForNumberInput(null))
    }

    @Test
    fun `sameCaller and mergedForAdd keep keys in both upgrade directions`() {
        val nameOnly = ExcludedCaller(keys = setOf("name:alice"), label = "Alice", name = "Alice")
        val full = ExcludedCaller(
            keys = setOf("num:491701234567", "name:alice"),
            label = "Alice",
            number = "+49 170 1234567",
            name = "Alice",
        )
        val other = ExcludedCaller(keys = setOf("num:491601234567"), label = "+49 160 1234567")

        assertTrue(CallerExclusions.sameCaller(nameOnly, full))
        assertFalse(CallerExclusions.sameCaller(full, other))

        // Name-only upgraded to num+name keeps both keys.
        val upgrade = CallerExclusions.mergedForAdd(listOf(nameOnly, other), full)
        assertEquals(2, upgrade.size)
        val upgraded = upgrade.first { it.label == "Alice" }
        assertEquals(setOf("num:491701234567", "name:alice"), upgraded.keys)
        assertEquals("+49 170 1234567", upgraded.number)
        assertEquals("Alice", upgraded.name)

        // num+name merged with an incoming name-only entry keeps the number.
        val nameEntry = ExcludedCaller(keys = setOf("name:alice"), label = "Alice", name = "Alice")
        val downgrade = CallerExclusions.mergedForAdd(listOf(full, other), nameEntry)
        assertEquals(2, downgrade.size)
        val kept = downgrade.first { it.label == "Alice" }
        assertEquals(setOf("name:alice", "num:491701234567"), kept.keys)
        assertEquals("+49 170 1234567", kept.number)
        assertEquals("Alice", kept.name)

        // Cross-format numeric matches merge into one entry keeping both keys.
        val local = ExcludedCaller(keys = setOf("num:030123456"), label = "030 123456", number = "030 123456")
        val international = ExcludedCaller(
            keys = setOf("num:4930123456"),
            label = "+49 30 123456",
            number = "+49 30 123456",
        )
        assertTrue(CallerExclusions.sameCaller(local, international))
        assertTrue(CallerExclusions.sameCaller(international, local))
        val crossFormat = CallerExclusions.mergedForAdd(listOf(local), international)
        assertEquals(1, crossFormat.size)
        assertEquals(setOf("num:4930123456", "num:030123456"), crossFormat.single().keys)
        assertEquals("+49 30 123456", crossFormat.single().label)
    }

    @Test
    fun `encode decode roundtrip and corrupt entries are skipped individually`() {
        val entry = ExcludedCaller(
            keys = setOf("num:491701234567", "name:alice"),
            label = "Alice",
            number = "+49 170 1234567",
            name = "Alice",
        )
        val encoded = CallerExclusions.encodeEntry(entry)
        assertEquals(entry, CallerExclusions.decodeEntry(encoded))

        assertNull(CallerExclusions.decodeEntry("not json"))
        assertNull(CallerExclusions.decodeEntry("{\"keys\":[],\"label\":\"X\"}"))
        assertNull(CallerExclusions.decodeEntry("{\"keys\":[\"name:x\"],\"label\":\"  \"}"))
        assertNull(CallerExclusions.decodeEntry("{\"keys\":[\"bogus\"],\"label\":\"X\"}"))

        val good2 = ExcludedCaller(keys = setOf("num:49160123456"), label = "Bob")
        val decoded = CallerExclusions.decodeSet(
            setOf(
                encoded,
                "not json",
                CallerExclusions.encodeEntry(good2),
                "{\"keys\":[],\"label\":\"X\"}",
                "{\"keys\":[\"bogus\"],\"label\":\"X\"}",
            )
        )
        assertEquals(2, decoded.entries.size)
        assertEquals(setOf(entry, good2), decoded.entries.toSet())
        assertEquals(3, decoded.invalidCount)
    }

    @Test
    fun `sortForUi sorts labels case-insensitively`() {
        val entries = listOf(
            ExcludedCaller(keys = setOf("name:zeta"), label = "zeta"),
            ExcludedCaller(keys = setOf("name:alpha"), label = "Alpha"),
            ExcludedCaller(keys = setOf("name:beta"), label = "beta"),
        )
        assertEquals(
            listOf("Alpha", "beta", "zeta"),
            CallerExclusions.sortForUi(entries).map { it.label },
        )
    }
}
