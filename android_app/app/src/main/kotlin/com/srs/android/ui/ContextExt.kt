package com.srs.android.ui

import android.app.Activity
import android.content.Context
import android.content.ContextWrapper

/**
 * Unwraps the Activity behind a (possibly themed) Context.
 *
 * Compose hands out the Activity context, but it can be wrapped by a
 * ContextThemeWrapper on some OEM builds, so we peel the wrappers until we
 * find the Activity.
 */
fun Context.findActivity(): Activity? {
    var current: Context? = this
    var depth = 0
    while (current is ContextWrapper && depth < 8) {
        if (current is Activity) return current
        current = current.baseContext
        depth++
    }
    return current as? Activity
}
