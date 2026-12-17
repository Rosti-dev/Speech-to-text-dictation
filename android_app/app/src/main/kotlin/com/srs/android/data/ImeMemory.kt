package com.srs.android.data

import android.content.Context

/**
 * Remembers the last keyboard the user selected before this IME.
 *
 * Why SharedPreferences with [android.content.SharedPreferences.Editor.commit]
 * instead of the DataStore copy in [SettingsStore]: the value is written at the
 * exact moment the user leaves this IME, and Android may kill the IME process
 * immediately after that. An asynchronous write loses that race, the memory
 * stays empty, and the switch key then has no destination to aim at. A
 * synchronous write of a few bytes is cheap and survives the process death.
 *
 * The value is read on the main thread when the switch key is tapped, so it
 * must be available synchronously; DataStore cannot promise that.
 */
class ImeMemory(context: Context) {

    private val prefs =
        context.getSharedPreferences(PREFS_FILE, Context.MODE_PRIVATE)

    /** Component id of the last non-SRS keyboard, or "" when never seen. */
    fun lastOtherIme(): String = prefs.getString(KEY_LAST_OTHER_IME, "").orEmpty()

    fun setLastOtherIme(id: String) {
        prefs.edit().putString(KEY_LAST_OTHER_IME, id).commit()
    }

    private companion object {
        // Deliberately a new file: existing preference file names are part of
        // the upgrade contract and must not be reused for a different schema.
        const val PREFS_FILE = "srs_ime"
        const val KEY_LAST_OTHER_IME = "last_other_ime"
    }
}
