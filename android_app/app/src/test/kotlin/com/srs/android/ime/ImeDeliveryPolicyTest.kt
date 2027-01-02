package com.srs.android.ime

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ImeDeliveryPolicyTest {
    private val text = EditorFingerprint(
        packageName = "com.example.app",
        fieldId = 42,
        inputType = 0x00000001, // TYPE_CLASS_TEXT | TYPE_TEXT_VARIATION_NORMAL
        imeOptions = 0x00000006,
        privateImeOptions = null,
    )

    private fun allowed(
        deliveryEpoch: Long = 1L,
        currentEpoch: Long = 1L,
        delivery: EditorFingerprint? = text,
        current: EditorFingerprint? = text,
        connectionAvailable: Boolean = true,
    ) = ImeDeliveryPolicy.allowed(deliveryEpoch, currentEpoch, delivery, current, connectionAvailable)

    @Test
    fun sameEditorWithFreshConnectionIsAllowed() {
        // Same-field restartInput: epoch/fingerprint unchanged, new connection.
        assertTrue(allowed())
    }

    @Test
    fun epochChangeBlocksDelivery() {
        assertFalse(allowed(deliveryEpoch = 1L, currentEpoch = 2L))
        assertFalse(allowed(deliveryEpoch = -1L, currentEpoch = -1L))
        assertFalse(allowed(deliveryEpoch = -1L, currentEpoch = 3L))
    }

    @Test
    fun missingConnectionBlocksDelivery() {
        assertFalse(allowed(connectionAvailable = false))
        assertFalse(allowed(delivery = null))
        assertFalse(allowed(current = null))
    }

    @Test
    fun changedEditorInfoBlocksDelivery() {
        // Same View, different logical field: Compose/WebView restartInput
        // changes the EditorInfo while package + fieldId stay the same.
        val search = text.copy(inputType = 0x00000001 or 0x00000003) // VARIATION_SEARCH
        assertFalse(allowed(current = search))
        val noSuggestions = text.copy(imeOptions = 0x00000006 or 0x00800000)
        assertFalse(allowed(current = noSuggestions))
        val privateOptions = text.copy(privateImeOptions = "com.example.mode=number")
        assertFalse(allowed(current = privateOptions))
        val otherField = text.copy(fieldId = 7)
        assertFalse(allowed(current = otherField))
        val otherPackage = text.copy(packageName = "com.other.app")
        assertFalse(allowed(current = otherPackage))
    }

    @Test
    fun passwordTargetsAreNeverFilled() {
        // TYPE_TEXT_VARIATION_PASSWORD = 0x80, WEB_PASSWORD = 0xe0,
        // VISIBLE_PASSWORD = 0x90 on TYPE_CLASS_TEXT (0x01).
        for (variation in listOf(0x80, 0xe0, 0x90)) {
            val password = text.copy(inputType = 0x00000001 or variation)
            assertTrue("variation $variation must be a password", password.isPassword)
            // Even a matching "delivery" password fingerprint is refused.
            assertFalse(allowed(delivery = password, current = password))
            assertFalse(allowed(delivery = text, current = password))
        }
        assertFalse(text.isPassword)
        // Password variations on a non-text class are not text passwords.
        assertFalse(text.copy(inputType = 0x00000002 or 0x80).isPassword)
    }
}
