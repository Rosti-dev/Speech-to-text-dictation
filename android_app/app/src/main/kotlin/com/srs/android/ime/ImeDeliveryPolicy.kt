package com.srs.android.ime

import android.text.InputType
import android.view.inputmethod.EditorInfo

/**
 * Immutable description of the editor field a keyboard dictation belongs to.
 *
 * `InputConnection` identity is not usable (same-field restartInput replaces
 * the object), and package + fieldId alone are not enough because Compose and
 * WebView reuse one View (same fieldId) while switching the logical field via
 * restartInput. The EditorInfo shape (inputType/imeOptions/privateImeOptions)
 * distinguishes e.g. a normal text field from a password or search field in
 * the same View. Residual risk: a same-View switch to a field with an
 * identical EditorInfo cannot be told apart; the field fingerprint is the
 * best signal the IME gets.
 */
data class EditorFingerprint(
    val packageName: String?,
    val fieldId: Int,
    val inputType: Int,
    val imeOptions: Int,
    val privateImeOptions: String?,
) {
    /** Never auto-insert into password/visible-password targets. */
    val isPassword: Boolean
        get() {
            val cls = inputType and InputType.TYPE_MASK_CLASS
            if (cls != InputType.TYPE_CLASS_TEXT) return false
            val variation = inputType and InputType.TYPE_MASK_VARIATION
            return variation == InputType.TYPE_TEXT_VARIATION_PASSWORD ||
                variation == InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD ||
                variation == InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD
        }

    companion object {
        /** Reads the live editor info; null when the IME has no current field. */
        fun from(info: EditorInfo?): EditorFingerprint? = info?.let {
            EditorFingerprint(
                packageName = it.packageName,
                fieldId = it.fieldId,
                inputType = it.inputType,
                imeOptions = it.imeOptions,
                privateImeOptions = it.privateImeOptions,
            )
        }
    }
}

/** Pure delivery decision for IME text insertion (unit-tested on the JVM). */
object ImeDeliveryPolicy {
    fun allowed(
        deliveryEpoch: Long,
        currentEpoch: Long,
        delivery: EditorFingerprint?,
        current: EditorFingerprint?,
        connectionAvailable: Boolean,
    ): Boolean {
        if (!connectionAvailable) return false
        if (delivery == null || current == null) return false
        if (deliveryEpoch < 0L || deliveryEpoch != currentEpoch) return false
        if (delivery != current) return false
        if (current.isPassword) return false
        return true
    }
}
