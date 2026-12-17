package com.srs.android.audio

/**
 * Remembers which app is in front so call capture can skip ignored apps.
 *
 * The accessibility service already has to be enabled by the user for the
 * call-audio exemption; it also records the foreground package name from
 * TYPE_WINDOW_STATE_CHANGED events. Only the package name is kept here and
 * nothing is persisted except apps the user explicitly ignores. (Window
 * content is read by the service only on demand to insert a floating-bubble
 * transcript into the focused field.)
 */
object CallAppTracker {

    /** Package name of the last window that gained focus, if any. */
    @Volatile
    var foregroundPackage: String? = null

    /** When [foregroundPackage] was last updated (diagnostics only). */
    @Volatile
    var foregroundPackageAtMs: Long = 0L

    /**
     * Package that triggered the call recording currently running (null when
     * the recording is not a call or the app could not be determined).
     */
    @Volatile
    var activeCallPackage: String? = null
}
