package com.srs.android.audio

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.CallLog
import android.provider.ContactsContract
import androidx.core.content.ContextCompat
import kotlin.math.abs

/** One CallLog row, kept for diagnostics and identity picking. */
data class CallLogRow(
    val dateMs: Long,
    val number: String?,
    val cachedName: String?,
    val durationSec: Long,
    val type: Int,
)

data class CallerIdentity(
    val withName: String?,
    val number: String?,
    val source: String?,
    val callLogRows: List<CallLogRow> = emptyList(),
)

/**
 * Best-effort "who was the call with" lookup.
 *
 * Cellular calls usually leave a CallLog row (READ_CALL_LOG) and sometimes a
 * cached contact name; ContactsContract.PhoneLookup fills in a missing name if
 * READ_CONTACTS is granted. WhatsApp/VoIP calls often leave no CallLog row at
 * all, so [chooseWindowCallerCandidate] provides a conservative fallback from
 * the call screen's visible text. Diagnostics keep the raw candidates so this
 * can be tuned after a real test call.
 */
class CallIdentityResolver(private val context: Context) {

    companion object {
        /**
         * A CallLog DATE should be the call start. Allow only a small early
         * skew so a previous call's row (up to two minutes earlier) can never
         * be mistaken for this one while the current row is still being
         * written; rows can appear up to two minutes after hang-up.
         */
        private const val CALL_START_SKEW_MS = 10_000L
        private const val CALL_END_SKEW_MS = 120_000L
        /** Broader window used only to include surrounding rows in diagnostics. */
        private const val DIAGNOSTIC_QUERY_SKEW_MS = 120_000L

        /**
         * Pick the CallLog row belonging to this call. Rows starting shortly
         * before our detection time and up to [CALL_END_SKEW_MS] after hang-up
         * are eligible; the closest to call start wins. Pure for unit tests.
         */
        fun chooseCallLogRow(
            rows: List<CallLogRow>,
            startedAtMs: Long,
            endedAtMs: Long?,
        ): CallLogRow? {
            val end = endedAtMs ?: System.currentTimeMillis()
            return rows.filter { row ->
                row.dateMs >= startedAtMs - CALL_START_SKEW_MS &&
                    row.dateMs <= end + CALL_END_SKEW_MS
            }.minByOrNull { abs(it.dateMs - startedAtMs) }
        }

        /** Prefer a resolved contact name, then CallLog's cached name, then the number. */
        fun displayCallerName(cachedName: String?, contactName: String?, number: String?): String? =
            contactName?.trim()?.takeIf { it.isNotEmpty() }
                ?: cachedName?.trim()?.takeIf { it.isNotEmpty() }
                ?: number?.trim()?.takeIf { it.isNotEmpty() }

        private val CALL_UI_WORDS = setOf(
            "whatsapp", "whatsapp business", "whatsapp call", "phone", "telefon", "телефон",
            "end call", "end", "hang up", "decline", "accept", "answer", "anruf beenden",
            "auflegen", "annehmen", "ablehnen", "zavolejte", "ukončit hovor", "принять",
            "отклонить", "завершить вызов", "завершити виклик", "відхилити", "прийняти",
            "mute", "unmute", "stumm", "stummschalten", "speaker", "speakerphone",
            "lautsprecher", "freisprechen", "bluetooth", "keypad", "tastenfeld", "hold",
            "warten", "add call", "anruf hinzufügen", "video call", "videocall",
            "message", "nachricht", "chat", "more", "mehr", "back", "zurück", "назад",
            "динамик", "без звука", "видеозвонок", "сообщение", "вызов", "дзвінок",
            "calling", "ringing", "ruft an", "anruf", "вызов…", "идет вызов",
        )

        private val TIME_LIKE = Regex("^\\d{1,2}[:.]\\d{2}([:.]\\d{2})?$")
        private val DIAL_CHARS = Regex("^[\\p{Nd}\\s+()./-]+$")

        /**
         * Conservative fallback for WhatsApp-style call screens: collect every
         * short text that looks like a contact name or number and not like a
         * button/time/status label, in snapshot order. The whole snapshot is
         * still stored in diagnostics for later tuning.
         */
        fun plausibleCallerTexts(texts: List<String>, appLabel: String? = null): List<String> {
            val app = appLabel?.trim()?.lowercase()
            val out = ArrayList<String>()
            for (raw in texts) {
                val text = raw.replace(Regex("\\s+"), " ").trim()
                if (text.length !in 2..60) continue
                val lower = text.lowercase()
                if (app != null && lower == app) continue
                if (lower in CALL_UI_WORDS) continue
                if (TIME_LIKE.matches(text)) continue
                if (DIAL_CHARS.matches(text)) {
                    // A phone number, but not a clock/duration or short code.
                    val digits = text.count { it.isDigit() }
                    if (digits >= 7 && (text.startsWith("+") || digits >= 9)) out.add(text)
                    continue
                }
                if (!text.any { it.isLetter() }) continue
                // Long sentences are message previews, not caller labels.
                if (text.count { it == ' ' } > 5) continue
                out.add(text)
            }
            return out
        }

        /**
         * Conservative fallback for WhatsApp-style call screens: pick the first
         * plausible caller text (contact name or number).
         */
        fun chooseWindowCallerCandidate(texts: List<String>, appLabel: String? = null): String? =
            plausibleCallerTexts(texts, appLabel).firstOrNull()
    }

    fun hasCallLogPermission(): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.READ_CALL_LOG) ==
            PackageManager.PERMISSION_GRANTED

    fun hasContactsPermission(): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.READ_CONTACTS) ==
            PackageManager.PERMISSION_GRANTED

    /** Resolve cellular/contact metadata plus raw CallLog rows for diagnostics. */
    fun resolve(startedAtMs: Long, endedAtMs: Long?): CallerIdentity {
        val rows = queryCallLogRows(startedAtMs, endedAtMs)
        val best = chooseCallLogRow(rows, startedAtMs, endedAtMs)
        val number = best?.number?.trim()?.takeIf { it.isNotEmpty() }
        val cachedName = best?.cachedName?.trim()?.takeIf { it.isNotEmpty() }
        val contactName = if (cachedName == null && number != null) lookupContactName(number) else null
        val withName = displayCallerName(cachedName, contactName, number)
        val source = when {
            contactName != null -> "contact"
            cachedName != null -> "call_log_name"
            number != null -> "call_log_number"
            else -> null
        }
        return CallerIdentity(withName = withName, number = number, source = source, callLogRows = rows)
    }

    private fun queryCallLogRows(startedAtMs: Long, endedAtMs: Long?): List<CallLogRow> {
        if (!hasCallLogPermission()) return emptyList()
        val end = endedAtMs ?: System.currentTimeMillis()
        val projection = arrayOf(
            CallLog.Calls.DATE,
            CallLog.Calls.NUMBER,
            CallLog.Calls.CACHED_NAME,
            CallLog.Calls.DURATION,
            CallLog.Calls.TYPE,
        )
        return try {
            context.contentResolver.query(
                CallLog.Calls.CONTENT_URI,
                projection,
                "${CallLog.Calls.DATE} >= ? AND ${CallLog.Calls.DATE} <= ?",
                arrayOf(
                    (startedAtMs - DIAGNOSTIC_QUERY_SKEW_MS).toString(),
                    (end + DIAGNOSTIC_QUERY_SKEW_MS).toString(),
                ),
                "${CallLog.Calls.DATE} DESC",
            )?.use { cursor ->
                val rows = ArrayList<CallLogRow>()
                val dateIdx = cursor.getColumnIndexOrThrow(CallLog.Calls.DATE)
                val numberIdx = cursor.getColumnIndexOrThrow(CallLog.Calls.NUMBER)
                val nameIdx = cursor.getColumnIndexOrThrow(CallLog.Calls.CACHED_NAME)
                val durIdx = cursor.getColumnIndexOrThrow(CallLog.Calls.DURATION)
                val typeIdx = cursor.getColumnIndexOrThrow(CallLog.Calls.TYPE)
                while (cursor.moveToNext() && rows.size < 12) {
                    rows.add(
                        CallLogRow(
                            dateMs = cursor.getLong(dateIdx),
                            number = cursor.getString(numberIdx),
                            cachedName = cursor.getString(nameIdx),
                            durationSec = cursor.getLong(durIdx),
                            type = cursor.getInt(typeIdx),
                        )
                    )
                }
                rows
            } ?: emptyList()
        } catch (_: Exception) {
            emptyList()
        }
    }

    private fun lookupContactName(number: String): String? {
        if (!hasContactsPermission()) return null
        return try {
            val uri = Uri.withAppendedPath(
                ContactsContract.PhoneLookup.CONTENT_FILTER_URI,
                Uri.encode(number),
            )
            context.contentResolver.query(
                uri,
                arrayOf(ContactsContract.PhoneLookup.DISPLAY_NAME),
                null,
                null,
                null,
            )?.use { cursor ->
                if (cursor.moveToFirst()) {
                    cursor.getString(0)?.trim()?.takeIf { it.isNotEmpty() }
                } else null
            }
        } catch (_: Exception) {
            null
        }
    }
}
