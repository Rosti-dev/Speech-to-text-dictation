package com.srs.android.data

import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import java.util.Locale

/** A persistent caller exclusion entry with one or more normalized identity keys. */
@Serializable
data class ExcludedCaller(
    val keys: Set<String>,
    val label: String,
    val number: String? = null,
    val name: String? = null,
)

/** Normalized caller identities (phone digits and/or lower-case names) for matching. */
data class CallIdentities(
    val numbers: Set<String> = emptySet(),
    val names: Set<String> = emptySet(),
) {
    fun plus(other: CallIdentities): CallIdentities = CallIdentities(
        numbers = numbers + other.numbers,
        names = names + other.names,
    )

    val isEmpty: Boolean get() = numbers.isEmpty() && names.isEmpty()
}

/** Decoded exclusion list plus how many stored entries were unreadable. */
data class DecodedExcludedCallers(
    val entries: List<ExcludedCaller>,
    val invalidCount: Int,
)

/**
 * Pure helpers for the excluded-caller list. No Android dependencies except
 * the pure companion call [com.srs.android.audio.CallIdentityResolver.plausibleCallerTexts].
 */
object CallerExclusions {
    const val NUMBER_PREFIX = "num:"
    const val NAME_PREFIX = "name:"
    const val MIN_SUFFIX_MATCH_DIGITS = 8
    const val MIN_MANUAL_DIGITS = 6
    const val MIN_CALL_DIGITS = 4

    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
    }

    private val WHITESPACE = Regex("\\s+")
    private val PAREN_ZERO = Regex("\\(\\s*0\\s*\\)")

    /**
     * Keep only decimal digits (normalizing Unicode decimal digits to ASCII),
     * drop parenthesized-zero groups like "(0)", strip a leading international
     * "00" prefix, and return null when no digits remain.
     */
    fun normalizeDigits(raw: String?): String? {
        if (raw == null) return null
        val source = raw.replace(PAREN_ZERO, "")
        val builder = StringBuilder(source.length)
        for (ch in source) {
            val digit = Character.digit(ch, 10)
            if (digit >= 0) builder.append(('0'.code + digit).toChar())
        }
        if (builder.isEmpty()) return null
        var digits = builder.toString()
        if (digits.startsWith("00")) digits = digits.substring(2)
        return digits.ifEmpty { null }
    }

    /** True when [raw] looks like a phone number: dial characters only, >= 7 digits. */
    fun isNumberLike(raw: String?): Boolean {
        if (raw.isNullOrBlank()) return false
        val text = raw.trim()
        var digits = 0
        for (ch in text) {
            when {
                Character.digit(ch, 10) >= 0 -> digits++
                ch.isWhitespace() -> Unit
                ch in "+-()./" -> Unit
                else -> return false
            }
        }
        return digits >= 7
    }

    /** Normalized contact name key: trimmed, collapsed whitespace, lower-case; null if unusable. */
    fun nameKey(raw: String?): String? {
        if (raw == null) return null
        val cleaned = raw.trim().replace(WHITESPACE, " ")
        if (cleaned.length < 2) return null
        if (isNumberLike(cleaned)) return null
        if (cleaned.none { it.isLetter() }) return null
        return cleaned.lowercase(Locale.ROOT)
    }

    /** Normalized numeric key ("num:<digits>") for numbers with at least 4 digits. */
    fun numberKey(raw: String?): String? {
        val digits = normalizeDigits(raw) ?: return null
        if (digits.length < MIN_CALL_DIGITS) return null
        return NUMBER_PREFIX + digits
    }

    /**
     * Compare two normalized digit strings. Handles country prefixes (00/+ and
     * trunk 0) by comparing leading-zero-stripped and trunk-zero-removed
     * variants, and permits suffix matches only when the shorter number has at
     * least [MIN_SUFFIX_MATCH_DIGITS] digits so different area/carrier prefixes
     * cannot collide.
     */
    fun numbersMatch(aDigits: String, bDigits: String): Boolean {
        if (aDigits.isEmpty() || bDigits.isEmpty()) return false
        fun variants(digits: String): Set<String> {
            val out = LinkedHashSet<String>()
            out.add(digits)
            val stripped = digits.trimStart('0')
            if (stripped.isNotEmpty() && stripped != digits) out.add(stripped)
            for (index in 1..3) {
                if (index < digits.length && digits[index] == '0') {
                    out.add(digits.removeRange(index, index + 1))
                }
            }
            return out
        }
        val left = variants(aDigits)
        val right = variants(bDigits)
        for (a in left) {
            for (b in right) {
                if (a == b) return true
                val shorter = if (a.length <= b.length) a else b
                val longer = if (a.length <= b.length) b else a
                if (shorter.length >= MIN_SUFFIX_MATCH_DIGITS && longer.endsWith(shorter)) return true
            }
        }
        return false
    }

    /** Identities from one call's stored number and display name. */
    fun identitiesFromCall(number: String?, withName: String?): CallIdentities {
        val numbers = LinkedHashSet<String>()
        val names = LinkedHashSet<String>()
        normalizeDigits(number)
            ?.takeIf { it.length >= MIN_CALL_DIGITS }
            ?.let { numbers.add(it) }
        if (!withName.isNullOrBlank()) {
            if (isNumberLike(withName)) {
                normalizeDigits(withName)
                    ?.takeIf { it.length >= MIN_CALL_DIGITS }
                    ?.let { numbers.add(it) }
            } else {
                nameKey(withName)?.let { names.add(it) }
            }
        }
        return CallIdentities(numbers, names)
    }

    /** Identities from call-screen texts using the shared plausible-candidate filter. */
    fun identitiesFromWindowTexts(
        texts: List<String>,
        appLabel: String?,
        allowNames: Boolean = true,
    ): CallIdentities {
        val numbers = LinkedHashSet<String>()
        val names = LinkedHashSet<String>()
        val plausible = com.srs.android.audio.CallIdentityResolver.plausibleCallerTexts(texts, appLabel)
        for (text in plausible) {
            if (isNumberLike(text)) {
                normalizeDigits(text)?.let { numbers.add(it) }
            } else if (allowNames) {
                nameKey(text)?.let { names.add(it) }
            }
        }
        return CallIdentities(numbers, names)
    }

    private fun numericKeyDigits(keys: Set<String>): List<String> = keys
        .filter { it.startsWith(NUMBER_PREFIX) }
        .map { it.removePrefix(NUMBER_PREFIX) }
        .filter { it.isNotEmpty() }

    private fun nameKeyNames(keys: Set<String>): List<String> = keys
        .filter { it.startsWith(NAME_PREFIX) }
        .map { it.removePrefix(NAME_PREFIX) }
        .filter { it.isNotEmpty() }

    /**
     * True when any exclusion entry matches the call's identities. Numeric
     * entries match by number only (avoiding same-name/different-number
     * collisions); name-only entries (for example WhatsApp-name exclusions)
     * match by name.
     */
    fun matches(entries: Collection<ExcludedCaller>, identities: CallIdentities): Boolean {
        if (identities.isEmpty) return false
        for (entry in entries) {
            val numKeys = numericKeyDigits(entry.keys)
            val nameKeys = nameKeyNames(entry.keys)
            if (numKeys.any { key -> identities.numbers.any { numbersMatch(key, it) } }) return true
            if (numKeys.isEmpty() && nameKeys.any { it in identities.names }) return true
        }
        return false
    }

    /** Build an exclusion entry from a past call's metadata, or null when no identity is usable. */
    fun entryForCall(number: String?, withName: String?, fallback: String? = null): ExcludedCaller? {
        val num = number?.trim()?.takeIf { it.isNotEmpty() }
        val with = withName?.trim()?.takeIf { it.isNotEmpty() }
        val fb = fallback?.trim()?.takeIf { it.isNotEmpty() }

        val usableNum = num?.takeIf { numberKey(it) != null }
        val usableWithNum = with?.takeIf { isNumberLike(it) && numberKey(it) != null }
        val usableFbNum = fb?.takeIf { isNumberLike(it) && numberKey(it) != null }

        val keys = LinkedHashSet<String>()
        usableNum?.let { numberKey(it)?.let { key -> keys.add(key) } }
        usableWithNum?.let { numberKey(it)?.let { key -> keys.add(key) } }
        usableFbNum?.let { numberKey(it)?.let { key -> keys.add(key) } }
        if (with != null && !isNumberLike(with)) nameKey(with)?.let { keys.add(NAME_PREFIX + it) }
        if (fb != null && !isNumberLike(fb)) nameKey(fb)?.let { keys.add(NAME_PREFIX + it) }
        if (keys.isEmpty()) return null

        fun realName(raw: String?): String? {
            val trimmed = raw?.trim()?.takeIf { it.isNotEmpty() } ?: return null
            if (isNumberLike(trimmed)) return null
            if (trimmed.none { it.isLetter() }) return null
            return trimmed
        }

        val realName = realName(with) ?: realName(fb)
        val label = realName ?: usableNum ?: usableWithNum ?: usableFbNum ?: keys.first()
        val entryNumber = usableNum ?: usableWithNum ?: usableFbNum
        return ExcludedCaller(
            keys = keys,
            label = label,
            number = entryNumber,
            name = realName,
        )
    }

    /** Build an entry from a manually entered phone number, or null when invalid. */
    fun entryForNumberInput(raw: String?): ExcludedCaller? {
        if (raw == null) return null
        for (ch in raw) {
            when {
                Character.digit(ch, 10) >= 0 -> Unit
                ch.isWhitespace() -> Unit
                ch in "+-()./" -> Unit
                else -> return null
            }
        }
        val digits = normalizeDigits(raw) ?: return null
        if (digits.length < MIN_MANUAL_DIGITS) return null
        val trimmed = raw.trim()
        return ExcludedCaller(
            keys = setOf(NUMBER_PREFIX + digits),
            label = trimmed,
            number = trimmed,
            name = null,
        )
    }

    fun sameCaller(a: ExcludedCaller, b: ExcludedCaller): Boolean {
        val aNums = numericKeyDigits(a.keys)
        val bNums = numericKeyDigits(b.keys)
        if (aNums.any { x -> bNums.any { y -> numbersMatch(x, y) } }) return true
        val bNames = nameKeyNames(b.keys)
        return nameKeyNames(a.keys).any { it in bNames }
    }

    fun mergedForAdd(existing: List<ExcludedCaller>, entry: ExcludedCaller): List<ExcludedCaller> {
        val overlapping = existing.filter { sameCaller(it, entry) }
        val merged = ExcludedCaller(
            keys = entry.keys + overlapping.flatMap { it.keys }.toSet(),
            label = entry.label,
            number = entry.number ?: overlapping.firstNotNullOfOrNull { it.number },
            name = entry.name ?: overlapping.firstNotNullOfOrNull { it.name },
        )
        return existing.filterNot { sameCaller(it, entry) || it == entry } + merged
    }

    fun encodeEntry(entry: ExcludedCaller): String =
        json.encodeToString(ExcludedCaller.serializer(), entry)

    fun decodeEntry(raw: String): ExcludedCaller? = runCatching {
        val entry = json.decodeFromString(ExcludedCaller.serializer(), raw)
        val validKeys = entry.keys.isNotEmpty() && entry.keys.all { key ->
            (key.startsWith(NUMBER_PREFIX) && key.length > NUMBER_PREFIX.length) ||
                (key.startsWith(NAME_PREFIX) && key.length > NAME_PREFIX.length)
        }
        if (!validKeys || entry.label.isBlank()) null else entry
    }.getOrNull()

    fun decodeSet(raw: Set<String>): DecodedExcludedCallers {
        val entries = ArrayList<ExcludedCaller>(raw.size)
        var invalid = 0
        for (item in raw) {
            val entry = decodeEntry(item)
            if (entry == null) invalid++ else entries.add(entry)
        }
        return DecodedExcludedCallers(entries, invalid)
    }

    fun sortForUi(entries: List<ExcludedCaller>): List<ExcludedCaller> =
        entries.sortedBy { it.label.lowercase(Locale.ROOT) }
}
