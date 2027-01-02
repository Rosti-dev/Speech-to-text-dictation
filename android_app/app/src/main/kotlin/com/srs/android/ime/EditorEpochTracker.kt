package com.srs.android.ime

/**
 * Identifies the editor a keyboard dictation belongs to.
 *
 * An [android.view.inputmethod.InputConnection] object is NOT a stable
 * identity: apps that call `InputMethodService.restartInput` (Compose text
 * fields, WebView, React Native, and others) get a brand new connection object
 * for the SAME editor (`onStartInput(info, restarting = true)`). Comparing
 * connection object identity therefore produced false "Editor changed"
 * results and threw away the transcript. This tracker bumps a single epoch
 * only when the editor really changes:
 *
 *  - a non-restarting `onStartInput` (new field/app/input session),
 *  - a restarting `onStartInput` whose package or field id differs,
 *  - `onFinishInput`.
 *
 * A restarting `onStartInput` for the same package + field id keeps the epoch,
 * so delivery re-fetches the current [android.view.inputmethod.InputConnection]
 * and still inserts into the same field.
 *
 * Pure Kotlin (no Android imports) so the rules are unit-tested on the JVM.
 */
class EditorEpochTracker {
    var epoch: Long = 0L
        private set
    var packageName: String? = null
        private set
    var fieldId: Int = -1
        private set

    /** Record a client start/restart. Returns the (possibly new) epoch. */
    fun onStartInput(packageName: String?, fieldId: Int, restarting: Boolean): Long {
        val sameEditor = restarting &&
            this.packageName != null &&
            packageName == this.packageName &&
            fieldId == this.fieldId
        if (!sameEditor) {
            epoch++
            this.packageName = packageName
            this.fieldId = fieldId
        }
        return epoch
    }

    /** The input finished (field left, app switched, keyboard torn down). */
    fun onFinishInput(): Long {
        epoch++
        return epoch
    }
}
