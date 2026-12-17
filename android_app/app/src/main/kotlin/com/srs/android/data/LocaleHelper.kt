package com.srs.android.data

import android.content.Context
import android.content.SharedPreferences
import android.content.res.Configuration
import android.os.Build
import android.os.LocaleList
import java.util.Locale

/**
 * Per-app UI language (English, Deutsch, Русский, Українська) plus "system".
 *
 * Why this is not a DataStore preference: the chosen language has to be
 * readable SYNCHRONOUSLY in `attachBaseContext`, which runs before any
 * coroutine can deliver a DataStore value. A tiny SharedPreferences file is
 * read in a few microseconds and keeps the startup path simple.
 *
 * Two code paths, because Android only grew a per-app language API in 13:
 *
 * - API 33+ uses the platform [android.app.LocaleManager]. The system shows
 *   the app in Settings > Apps > App languages and recreates our UI for us.
 * - API 29..32 wraps the base context of the Application, the Activity and the
 *   IME service with a configuration context. The Activity has to be
 *   recreated by hand after a change.
 */
object LocaleHelper {

    /** "Follow the system language" marker. */
    const val SYSTEM = "system"

    /** Language tags the app ships translations for, in menu order. */
    val SUPPORTED = listOf("en", "de", "ru", "uk")

    private const val PREFS = "srs_locale"
    private const val KEY = "ui_language"

    private fun prefs(context: Context): SharedPreferences =
        // Do NOT use applicationContext here. SrsApplication.attachBaseContext
        // runs before the platform attaches the Application to its ContextImpl,
        // so getApplicationContext() is null on Android 15 / One UI 7 and the
        // app died on every launch (NPE in LocaleHelper.prefs). The context
        // passed in is already the right ContextImpl for SharedPreferences.
        (context.applicationContext ?: context)
            .getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    /** The tag the user picked: [SYSTEM] or a BCP-47 tag like "de". */
    fun stored(context: Context): String =
        prefs(context).getString(KEY, SYSTEM) ?: SYSTEM

    private fun store(context: Context, tag: String) {
        prefs(context).edit().putString(KEY, tag).apply()
    }

    /**
     * Wrap [base] so its resources resolve in the selected language.
     * Returns [base] unchanged for "system" or an unknown tag.
     */
    fun wrap(base: Context): Context {
        val tag = stored(base)
        if (tag == SYSTEM || tag.isBlank()) return base
        val locale = Locale.forLanguageTag(tag)
        if (locale.language.isEmpty()) return base
        val config = Configuration(base.resources.configuration)
        config.setLocale(locale)
        config.setLayoutDirection(locale)
        return try {
            base.createConfigurationContext(config)
        } catch (e: Exception) {
            // A locale override must never stop the app from starting.
            base
        }
    }

    /**
     * Apply [tag] to the whole app and remember it.
     *
     * On Android 13+ this goes through the system LocaleManager, which
     * recreates the visible UI on its own. On older releases the caller has to
     * recreate the Activity (see `MainActivity.recreate`).
     */
    fun apply(context: Context, tag: String) {
        val normalized = if (tag == SYSTEM || tag !in SUPPORTED) SYSTEM else tag
        store(context, normalized)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            runCatching {
                val manager = context.getSystemService(android.app.LocaleManager::class.java)
                val locales = if (normalized == SYSTEM) LocaleList.getEmptyLocaleList()
                else LocaleList.forLanguageTags(normalized)
                manager.setApplicationLocales(locales)
            }
        }
    }

    /**
     * The language the platform currently shows for this app. On Android 13+
     * the user can change it in the system settings without the app noticing,
     * so the platform is the source of truth there.
     */
    fun currentTag(context: Context): String {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            runCatching {
                val manager = context.getSystemService(android.app.LocaleManager::class.java)
                val locales = manager.applicationLocales
                if (!locales.isEmpty) {
                    val tag = locales[0]?.toLanguageTag().orEmpty()
                    if (tag.isNotBlank()) return tag.substringBefore('-')
                }
            }
        }
        return stored(context)
    }
}
