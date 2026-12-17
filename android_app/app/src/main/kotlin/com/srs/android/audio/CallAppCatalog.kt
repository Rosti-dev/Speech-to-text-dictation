package com.srs.android.audio

import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ResolveInfo
import android.view.inputmethod.InputMethodManager

/**
 * App identity helpers for call recording and the per-app call settings.
 *
 * Android gives no public "is this app on a call" API, so attribution is
 * best-effort and diagnostic: noise packages (SystemUI, keyguard, launchers,
 * keyboards, VoxNote itself) are ignored, known VoIP/dialer packages are
 * recognized, and anything the user put on the ignore list is always treated
 * as a call app so disabling it really stops recording.
 */
object CallAppCatalog {

    data class AppChoice(val packageName: String, val label: String)

    /** Known calling / VoIP packages. Anything else still records unless ignored. */
    private val KNOWN_CALL_PACKAGES = setOf(
        "com.whatsapp",
        "com.whatsapp.w4b",
        "org.telegram.messenger",
        "org.telegram.messenger.web",
        "org.thoughtcrime.securesms",
        "com.discord",
        "com.facebook.orca",
        "com.facebook.messenger",
        "com.viber.voip",
        "com.skype.raider",
        "com.microsoft.teams",
        "com.microsoft.teams.ut",
        "us.zoom.videomeetings",
        "com.google.android.apps.meetings",
        "com.google.android.talk",
        "com.samsung.android.dialer",
        "com.samsung.android.incallui",
        "com.google.android.dialer",
        "com.android.dialer",
        "com.android.phone",
        "com.android.server.telecom",
    )

    private val NOISE_PACKAGES = setOf(
        "android",
        "com.android.systemui",
        "com.android.keyguard",
        "com.samsung.android.app.aodservice",
        "com.samsung.android.app.cocktailbarservice",
        "com.samsung.android.lockscreen",
        "com.samsung.android.emergency",
    )

    fun appLabel(context: Context, packageName: String?): String? {
        val pkg = packageName?.takeIf { it.isNotBlank() } ?: return null
        return try {
            val pm = context.packageManager
            val info = pm.getApplicationInfo(pkg, 0)
            pm.getApplicationLabel(info).toString().takeIf { it.isNotBlank() } ?: pkg
        } catch (_: Exception) {
            pkg
        }
    }

    /** True for packages that must never be treated as the calling app. */
    fun isNoisePackage(context: Context, packageName: String?, ownPackage: String = context.packageName): Boolean {
        val pkg = packageName?.takeIf { it.isNotBlank() } ?: return true
        if (pkg == ownPackage || pkg in NOISE_PACKAGES) return true
        if (pkg in homePackages(context)) return true
        if (pkg in imePackages(context)) return true
        return false
    }

    /** The last foreground package if it is a real app, otherwise null. */
    fun cleanForeground(context: Context, raw: String?): String? =
        raw?.takeIf { it.isNotBlank() && !isNoisePackage(context, it) }

    /**
     * Packages that count as call apps for attribution/refinement. Users can
     * still record calls from any other app; unknown apps simply stay
     * "unknown" for per-app ignore purposes until their package is recognized.
     */
    fun isLikelyCallApp(
        context: Context,
        packageName: String?,
        ignoredPackages: Set<String> = emptySet(),
    ): Boolean {
        val pkg = packageName?.takeIf { it.isNotBlank() } ?: return false
        if (pkg in ignoredPackages) return true
        if (isNoisePackage(context, pkg)) return false
        if (pkg in KNOWN_CALL_PACKAGES) return true
        return runCatching {
            val intent = Intent(Intent.ACTION_DIAL)
            context.packageManager.queryIntentActivities(intent, 0)
                .any { it.activityInfo?.packageName == pkg }
        }.getOrDefault(false)
    }

    /** Launchable apps for the per-app Settings picker, sorted by label. */
    fun launchableApps(context: Context, extraPackages: Collection<String> = emptyList()): List<AppChoice> {
        val pm = context.packageManager
        val result = LinkedHashMap<String, AppChoice>()
        val main = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        val activities: List<ResolveInfo> = runCatching {
            pm.queryIntentActivities(main, 0)
        }.getOrDefault(emptyList())
        for (ri in activities) {
            val pkg = ri.activityInfo?.packageName ?: continue
            if (pkg == context.packageName) continue
            val label = runCatching { ri.loadLabel(pm).toString() }.getOrNull()
                ?.takeIf { it.isNotBlank() } ?: pkg
            if (!result.containsKey(pkg)) result[pkg] = AppChoice(pkg, label)
        }
        // Known call packages may have no launcher icon (for example the
        // Samsung in-call UI) but still matter for per-app recording.
        for (pkg in KNOWN_CALL_PACKAGES) {
            if (result.containsKey(pkg)) continue
            val info = runCatching { pm.getApplicationInfo(pkg, 0) }.getOrNull() ?: continue
            val label = runCatching { pm.getApplicationLabel(info).toString() }.getOrNull()
                ?.takeIf { it.isNotBlank() } ?: pkg
            result[pkg] = AppChoice(pkg, label)
        }
        for (pkg in extraPackages) {
            if (pkg.isBlank() || result.containsKey(pkg)) continue
            result[pkg] = AppChoice(pkg, appLabel(context, pkg) ?: pkg)
        }
        return result.values.sortedWith(compareBy(String.CASE_INSENSITIVE_ORDER) { it.label })
    }

    // PackageManager / IMM binder calls are cached briefly: foreground checks
    // run every call-monitor pulse (1.5 s), home apps and keyboards rarely change.
    @Volatile private var cachedHomeAtMs = 0L
    @Volatile private var cachedHome: Set<String> = emptySet()
    @Volatile private var cachedImeAtMs = 0L
    @Volatile private var cachedIme: Set<String> = emptySet()

    private fun homePackages(context: Context): Set<String> {
        val now = System.currentTimeMillis()
        if (now - cachedHomeAtMs < 60_000L) return cachedHome
        val value = runCatching {
            val intent = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME)
            context.packageManager.queryIntentActivities(intent, PackageManager.MATCH_DEFAULT_ONLY)
                .mapNotNull { it.activityInfo?.packageName }
                .toSet()
        }.getOrDefault(emptySet())
        cachedHome = value
        cachedHomeAtMs = now
        return value
    }

    private fun imePackages(context: Context): Set<String> {
        val now = System.currentTimeMillis()
        if (now - cachedImeAtMs < 60_000L) return cachedIme
        val value = runCatching {
            context.getSystemService(InputMethodManager::class.java)
                ?.enabledInputMethodList
                ?.map { it.packageName }
                ?.toSet()
                ?: emptySet()
        }.getOrDefault(emptySet())
        cachedIme = value
        cachedImeAtMs = now
        return value
    }
}
