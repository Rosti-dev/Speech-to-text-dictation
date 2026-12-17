package com.srs.android.ime

/**
 * Destination logic for the keyboard's switch key, kept free of Android types
 * so it can be unit tested on the JVM.
 *
 * The reason this exists: `switchToPreviousInputMethod()` is documented as
 * "previous", but several OEM implementations (Samsung One UI is the reported
 * one) advance to the NEXT keyboard in the enabled list instead. The switch
 * key therefore never lets that API choose the destination. It picks a
 * component here, asks the system for exactly that component, and only falls
 * back to the system request if the direct one produced nothing.
 *
 * [choose] returns null when the destination is genuinely unknown (several
 * keyboards enabled, no memory of the last one). The caller must then show the
 * system picker: guessing is what sends people to the wrong keyboard.
 */
internal object ImeSwitchTarget {

    /**
     * Canonical `package/class` form. Input method ids and
     * `Settings.Secure.DEFAULT_INPUT_METHOD` may spell the class either fully
     * (`pkg/com.example.Cls`) or with a leading dot (`pkg/.Cls`), so comparing
     * the raw strings is wrong.
     */
    fun normalize(id: String): String {
        val trimmed = id.trim()
        val slash = trimmed.indexOf('/')
        if (slash <= 0 || slash == trimmed.length - 1) return trimmed
        val pkg = trimmed.substring(0, slash)
        val cls = trimmed.substring(slash + 1)
        val full = if (cls.startsWith(".")) pkg + cls else cls
        return "$pkg/$full"
    }

    /** Package part of an input method id, or null when it is malformed. */
    fun packageOf(id: String): String? {
        val normalized = normalize(id)
        val slash = normalized.indexOf('/')
        return if (slash > 0) normalized.substring(0, slash) else null
    }

    /** True when [id] belongs to [packageName], i.e. it is this IME. */
    fun isSelf(id: String, packageName: String): Boolean =
        packageOf(id) == packageName

    /** True when two ids name the same component, however they are spelled. */
    fun matches(a: String, b: String): Boolean =
        normalize(a) == normalize(b)

    /**
     * True only for a well-formed component that does not belong to
     * [packageName]. A blank or malformed setting is "unknown", never proof
     * that the switch landed on another keyboard.
     */
    fun isOther(id: String?, packageName: String): Boolean =
        id != null && packageOf(id) != null && !isSelf(id, packageName)

    /**
     * Pick the keyboard the switch key should go to, or null when the choice
     * is unknown and the user has to be asked.
     *
     * - A remembered keyboard that is still enabled wins.
     * - With exactly one other keyboard there is nothing to guess.
     * - A remembered keyboard that was since disabled is ignored; if it was
     *   the only candidate left, the remaining single keyboard is used.
     * - Several enabled keyboards and no usable memory: unknown, ask.
     */
    fun choose(rememberedId: String, others: List<String>): String? {
        val enabled = others.filter { it.isNotBlank() }
        if (enabled.isEmpty()) return null
        val remembered = if (rememberedId.isNotBlank()) {
            enabled.firstOrNull { matches(it, rememberedId) }
        } else {
            null
        }
        return remembered ?: enabled.singleOrNull()
    }
}
