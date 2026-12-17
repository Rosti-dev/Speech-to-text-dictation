package com.srs.android

import android.content.pm.PackageManager

/**
 * Small indirection over the app's version string so non-Android code (the
 * [com.srs.android.data.LogShipper], which lives in the `data` package) can
 * report the installed version in the logs it ships to the host without a hard
 * dependency on `BuildConfig`.
 */
object BuildConfigWrapper {
    /** Best-effort app version, e.g. "1.0". Falls back to "unknown". */
    val appVersion: String
        get() = try {
            val ctx = SrsApplication.instance
            val info = ctx.packageManager.getPackageInfo(ctx.packageName, 0)
            info.versionName ?: "unknown"
        } catch (_: Exception) {
            "unknown"
        }
}
