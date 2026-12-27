package com.srs.android.audio

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.AccessibilityServiceInfo
import android.content.Context
import android.os.Bundle
import android.text.Spanned
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityManager
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import com.srs.android.SrsApplication
import com.srs.android.data.DebugLog
import com.srs.android.overlay.FocusedTextEdit

/** Bounded visible-text snapshot from the active call screen (diagnostics/metadata). */
data class CallWindowSnapshot(
    val packageName: String?,
    val texts: List<String>,
)

/**
 * Accessibility service with two narrowly scoped jobs:
 *
 * 1. Android's concurrent-capture policy says: during a voice/VoIP call "the
 *    app can capture audio if it is an accessibility service"
 *    (https://developer.android.com/media/platform/sharing-audio-input).
 *    Enabling this service is the documented way for an ordinary app to keep
 *    receiving the microphone while a call (for example Discord) is active.
 * 2. The floating microphone bubble cannot use the VoxNote keyboard, because
 *    the user wants their normal keyboard. Android has no API for one app to
 *    type into another app except accessibility, so this service inserts the
 *    finished transcript into the focused editable field when the user taps
 *    the bubble. It reads that field only at that moment, and only to compose
 *    the replacement text. Nothing is stored, logged or sent anywhere.
 *
 * It never performs gestures. Window content is requested only on demand when
 * a bubble dictation finishes; no text-change or key events are subscribed to.
 */
class CallMicrophoneAccessibilityService : AccessibilityService() {

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        if (event?.eventType == AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) {
            event.packageName?.toString()?.takeIf { it.isNotBlank() }?.let {
                CallAppTracker.foregroundPackage = it
                CallAppTracker.foregroundPackageAtMs = System.currentTimeMillis()
            }
        }
    }

    override fun onInterrupt() {
        // Nothing to interrupt.
    }

    override fun onUnbind(intent: android.content.Intent?): Boolean {
        if (instance === this) instance = null
        return super.onUnbind(intent)
    }

    override fun onDestroy() {
        if (instance === this) instance = null
        super.onDestroy()
    }

    /**
     * Insert [text] into the focused editable field of the active app.
     *
     * Only a single safe path is used: append/replace at the current selection
     * with ACTION_SET_TEXT and write the result back. This works for standard
     * EditText, WebView and Compose fields. It is deliberately skipped when:
     *  - the node is a password field (its text must not be read or replaced),
     *  - the text is unreadable (null), or carries rich-text spans.
     *
     * A non-empty field with a missing or out-of-range cursor is not refused:
     * FocusedTextEdit.insert appends at the end instead of overwriting existing
     * content. Every refusal logs its reason to the debug log.
     *
     * There is no clipboard fallback: the app is not the focused window or the
     * default IME while the user keeps their normal keyboard, and Android 10+
     * denies background clipboard writes. On failure the caller tells the user
     * the transcript is already saved in History. The clipboard is never read
     * or written here.
     *
     * Returns true only when ACTION_SET_TEXT was accepted by a focused field.
     */
    fun insertIntoFocusedField(text: String): Boolean {
        val log = SrsApplication.instance.debugLog
        val nodes = targetRoots().mapNotNull { findFocusedEditable(it) }
        if (nodes.isEmpty()) {
            log.log(DebugLog.Tag.APP, "bubble insert: no focused editable field", "len=${text.length}")
            return false
        }
        for (node in nodes) {
            if (trySetText(node, text)) {
                log.log(DebugLog.Tag.APP, "bubble insert: set text", "len=${text.length}")
                return true
            }
        }
        log.log(DebugLog.Tag.APP, "bubble insert: field not safely writable", "len=${text.length}")
        return false
    }

    /**
     * Read a bounded list of visible, non-editable texts from the active app
     * window, but only when its package is [expectedPackage] (the attributed
     * call app). Used only while a call is being recorded, for caller-name
     * candidates and call diagnostics. Editable and password nodes are skipped,
     * and the traversal is capped (<= 120 nodes, <= 12 texts, <= 64 chars each).
     */
    fun collectCallWindowSnapshot(expectedPackage: String): CallWindowSnapshot? {
        val roots = targetRoots()
        val root = roots.firstOrNull { it.packageName?.toString() == expectedPackage } ?: return null
        val texts = LinkedHashSet<String>()
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < 120 && texts.size < 12) {
            val node = queue.removeFirst()
            visited++
            if (node.isEditable || node.isPassword) continue
            if (runCatching { node.isVisibleToUser }.getOrDefault(true)) {
                val raw = node.text?.toString()?.takeIf { it.isNotBlank() }
                    ?: node.contentDescription?.toString()?.takeIf { it.isNotBlank() }
                if (raw != null) {
                    val cleaned = raw.replace(Regex("\\s+"), " ").trim().take(64)
                    if (cleaned.isNotEmpty()) texts.add(cleaned)
                }
            }
            val count = runCatching { node.childCount }.getOrDefault(0)
            for (i in 0 until count) {
                runCatching { node.getChild(i) }.getOrNull()?.let { queue.add(it) }
            }
        }
        return CallWindowSnapshot(expectedPackage, texts.toList())
    }

    private fun targetRoots(): List<AccessibilityNodeInfo> {
        val roots = ArrayList<AccessibilityNodeInfo>(2)
        runCatching { rootInActiveWindow }.getOrNull()?.let { roots.add(it) }
        // Usually rootInActiveWindow is already the app being edited. If a
        // keyboard or another window is active instead, the active application
        // window is the only other safe target. Background windows are never
        // used, so text can never land in an app the user is not looking at.
        val activeApp = runCatching {
            windows.firstOrNull {
                it.isActive && it.type == AccessibilityWindowInfo.TYPE_APPLICATION
            }?.root
        }.getOrNull()
        if (activeApp != null && roots.none { it.windowId == activeApp.windowId }) {
            roots.add(activeApp)
        }
        return roots
    }

    private fun findFocusedEditable(root: AccessibilityNodeInfo): AccessibilityNodeInfo? {
        val direct = runCatching { root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT) }.getOrNull()
        if (direct != null) {
            if (direct.isEditable && direct.isEnabled) return direct
            // Some apps expose an editable container a level or two above the
            // view that reports input focus.
            var parent = runCatching { direct.parent }.getOrNull()
            var depth = 0
            while (parent != null && depth < 4) {
                if (parent.isEditable && parent.isEnabled) return parent
                parent = runCatching { parent?.parent }.getOrNull()
                depth++
            }
        }
        // Fallback for WebView / Compose trees where findFocus(FOCUS_INPUT)
        // returns nothing: search the active window for an editable node that
        // reports itself focused. Never pick an unfocused field.
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < 600) {
            val node = queue.removeFirst()
            visited++
            if (node.isEditable && node.isEnabled && node.isFocused) return node
            val count = runCatching { node.childCount }.getOrDefault(0)
            for (i in 0 until count) {
                runCatching { node.getChild(i) }.getOrNull()?.let { queue.add(it) }
            }
        }
        return null
    }

    private fun trySetText(node: AccessibilityNodeInfo, text: String): Boolean {
        val log = SrsApplication.instance.debugLog
        return try {
            if (node.isPassword) {
                log.log(DebugLog.Tag.APP, "bubble insert: skipped", "reason=password")
                return false
            }
            // When a field shows hint text, node.text may be the hint, not
            // content: the field is empty, so start from "".
            val showingHint = runCatching { node.isShowingHintText }.getOrDefault(false)
            val existing: CharSequence
            if (showingHint) {
                existing = ""
            } else {
                val raw = node.text
                if (raw == null) {
                    log.log(DebugLog.Tag.APP, "bubble insert: skipped", "reason=no_text")
                    return false
                }
                existing = raw
            }
            if (existing is Spanned &&
                existing.getSpans(0, existing.length, Any::class.java).isNotEmpty()
            ) {
                // Replacing rich text would silently drop its formatting.
                log.log(DebugLog.Tag.APP, "bubble insert: skipped", "reason=rich_text")
                return false
            }
            val existingText = existing.toString()
            val start = node.textSelectionStart
            val end = node.textSelectionEnd
            val edit = FocusedTextEdit.insert(
                existing = existingText,
                selectionStart = start,
                selectionEnd = end,
                insert = text,
            )
            val args = Bundle().apply {
                putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, edit.text)
            }
            if (!node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) {
                log.log(DebugLog.Tag.APP, "bubble insert: skipped", "reason=set_text_rejected")
                return false
            }
            // Keep the cursor after the inserted words, not wherever the
            // set-text implementation happened to leave it.
            val selection = Bundle().apply {
                putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, edit.cursor)
                putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, edit.cursor)
            }
            runCatching { node.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selection) }
            true
        } catch (e: Exception) {
            log.log(DebugLog.Tag.APP, "bubble insert: skipped", "reason=exception")
            log.logError("bubble insert: set text failed", e)
            false
        }
    }

    companion object {
        /** Set while the system has this service bound; cleared in onUnbind/onDestroy. */
        @Volatile
        private var instance: CallMicrophoneAccessibilityService? = null

        /** True while the system has this service bound. */
        fun isBound(): Boolean = instance != null

        /**
         * Entry point for the floating bubble. Runs on the caller's thread
         * (the main thread in FloatingBubbleService). Returns false when the
         * service is not enabled or the focused field was not safely writable;
         * the caller then reports that the transcript is saved in History.
         */
        fun insertText(text: String): Boolean =
            instance?.insertIntoFocusedField(text) ?: false

        /** Must be called on the main thread while the service is bound. */
        fun snapshotActiveWindow(expectedPackage: String): CallWindowSnapshot? =
            instance?.collectCallWindowSnapshot(expectedPackage)
    }
}

/** Read-only helpers for the UI/diagnostics. */
object CallMicAccess {

    /** True when the VoxNote accessibility service is enabled by the user. */
    fun isEnabled(context: Context): Boolean {
        val manager = context.getSystemService(AccessibilityManager::class.java) ?: return false
        val expected = CallMicrophoneAccessibilityService::class.java.name
        return manager
            .getEnabledAccessibilityServiceList(AccessibilityServiceInfo.FEEDBACK_ALL_MASK)
            .any { info ->
                val service = info.resolveInfo?.serviceInfo
                service != null && service.packageName == context.packageName &&
                    service.name == expected
            }
    }
}
