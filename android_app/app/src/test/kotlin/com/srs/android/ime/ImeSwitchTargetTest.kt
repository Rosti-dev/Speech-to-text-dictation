package com.srs.android.ime

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The switch key used to send people to the NEXT keyboard because the
 * destination was left to `switchToPreviousInputMethod()`. These tests pin the
 * decision logic that replaced it: an explicit component when one is known,
 * and "ask the user" (null) when it is not.
 */
class ImeSwitchTargetTest {

    private val samsung = "com.samsung.android.honeyboard/.service.HoneyBoardService"
    private val gboard = "com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME"
    private val swift = "com.touchtype.swiftkey/com.touchtype.KeyboardService"
    private val self = "com.srs.android/.ime.VoiceInputIMEService"

    @Test
    fun `remembered keyboard wins when several are enabled`() {
        val chosen = ImeSwitchTarget.choose(
            rememberedId = gboard,
            others = listOf(samsung, gboard, swift),
        )
        assertEquals(gboard, chosen)
    }

    @Test
    fun `short and full class spellings name the same keyboard`() {
        val short = "com.samsung.android.honeyboard/.service.HoneyBoardService"
        val full = "com.samsung.android.honeyboard/com.samsung.android.honeyboard.service.HoneyBoardService"
        assertEquals(full, ImeSwitchTarget.choose(short, listOf(full, gboard)))
    }

    @Test
    fun `single other keyboard is used even without memory`() {
        assertEquals(
            samsung,
            ImeSwitchTarget.choose(rememberedId = "", others = listOf(samsung)),
        )
    }

    @Test
    fun `several keyboards without memory ask the user instead of guessing`() {
        // This is the reported bug: picking one of these blindly is how the
        // switch key ended up on the next keyboard.
        assertNull(ImeSwitchTarget.choose(rememberedId = "", others = listOf(samsung, gboard)))
    }

    @Test
    fun `disabled remembered keyboard falls back to the single remaining one`() {
        assertEquals(
            gboard,
            ImeSwitchTarget.choose(rememberedId = swift, others = listOf(gboard)),
        )
    }

    @Test
    fun `disabled remembered keyboard with several remaining asks the user`() {
        assertNull(
            ImeSwitchTarget.choose(rememberedId = swift, others = listOf(samsung, gboard)),
        )
    }

    @Test
    fun `blank and malformed entries are not candidates`() {
        assertEquals(
            gboard,
            ImeSwitchTarget.choose(rememberedId = "", others = listOf("", "   ", gboard)),
        )
        assertNull(ImeSwitchTarget.choose(rememberedId = "", others = listOf("", "  ")))
    }

    @Test
    fun `self is recognised by package, not by exact id`() {
        assertTrue(ImeSwitchTarget.isSelf(self, "com.srs.android"))
        assertTrue(ImeSwitchTarget.isSelf("com.srs.android/com.srs.android.ime.Other", "com.srs.android"))
        assertFalse(ImeSwitchTarget.isSelf(gboard, "com.srs.android"))
        assertFalse(ImeSwitchTarget.isSelf("garbage", "com.srs.android"))
    }

    @Test
    fun `malformed or blank current ime is not treated as another keyboard`() {
        assertFalse(ImeSwitchTarget.isOther("garbage", "com.srs.android"))
        assertFalse(ImeSwitchTarget.isOther("", "com.srs.android"))
        assertFalse(ImeSwitchTarget.isOther(null, "com.srs.android"))
        assertFalse(ImeSwitchTarget.isOther(self, "com.srs.android"))
        assertTrue(ImeSwitchTarget.isOther(gboard, "com.srs.android"))
        assertTrue(ImeSwitchTarget.isOther(samsung, "com.srs.android"))
    }
}
