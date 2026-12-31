package com.srs.android.data

import android.content.Context
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.floatPreferencesKey
import androidx.datastore.preferences.core.intPreferencesKey
import androidx.datastore.preferences.core.longPreferencesKey
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.core.stringSetPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

/**
 * Application state: pairing, transport, model.
 *
 * `/data/data/<pkg>/files/srs_settings.datastore` for plain values + an
 * EncryptedSharedPreferences for the bearer token. The token is never logged
 * and never serialized to disk in plaintext by this app.
 */
private val Context.prefsDataStore by preferencesDataStore(name = "srs_settings")
private const val SECURE_FILE = "srs_secure_prefs"
private const val KEY_TOKEN = "endpoint_token"
private const val KEY_PAIRING_ID = "pairing_identity"
/** Host-issued device id from pairing v3; used for `/client/logs` filenames. */
private const val KEY_DEVICE_ID = "paired_device_id"
/** Pinned host identity (pairing v3): 64-hex SPKI SHA-256 and certificate PEM. */
private const val KEY_HOST_ID = "host_id"
private const val KEY_CERT_PEM = "host_cert_pem"
private const val KEY_UPDATE_TOKEN = "update_github_token"
/** Default retention for finished job metadata and History dedupe receipts. */
private const val DEFAULT_RETENTION_DAYS = 90
/** Default meeting segment length: 5 minutes. */
private const val DEFAULT_MEETING_SEGMENT_MILLIS = 300_000
/** Retained call audio is auto-deleted after 30 days by default. */
private const val DEFAULT_CALL_AUDIO_RETENTION_DAYS = 30
/** Total retained call audio cap: 1 GB by default. */
private const val DEFAULT_CALL_AUDIO_MAX_MB = 1024

class SettingsStore(private val app: Context) {

    // Owned scope so the .stateIn() wrappers keep updating for the whole
    // process lifetime (the user may bounce between Activity and IME).
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    // --- Plain preferences: host, port, deviceName, streaming, language -----
    private object Plain {
        val HOST = stringPreferencesKey("host_url")
        val PORT = intPreferencesKey("host_port")
        val DEVICE_NAME = stringPreferencesKey("device_name")
        val STREAMING = booleanPreferencesKey("streaming_mode")
        val LANGUAGE = stringPreferencesKey("language_code")
        val SEND_LOGS = booleanPreferencesKey("send_logs_to_host")
        val SEND_QUALITY = booleanPreferencesKey("send_quality_reports")
        val LOGS_BUFFERED = intPreferencesKey("logs_buffered_for_send")
        val CHUNK_MILLIS = intPreferencesKey("chunk_millis")
        val OUTPUT_DESTINATION = stringPreferencesKey("output_destination")
        val KEYBOARD_HEIGHT_FRACTION = floatPreferencesKey("keyboard_height_fraction")
        val COMPACT_KEYBOARD = booleanPreferencesKey("compact_keyboard")
        val AUTO_START = booleanPreferencesKey("auto_start_on_keyboard_open")
        val LIVE_PREVIEW = booleanPreferencesKey("live_preview")
        val FILLER_CLEANUP = booleanPreferencesKey("filler_cleanup")
        val LAST_OTHER_IME = stringPreferencesKey("last_other_ime")
        val METADATA_RETENTION_DAYS = intPreferencesKey("metadata_retention_days")
        val MEETING_SEGMENT_MILLIS = intPreferencesKey("meeting_segment_millis")
        val RECORD_CALLS = booleanPreferencesKey("record_calls")
        val REMOTE_OUTPUT_GRANTED = booleanPreferencesKey("remote_output_granted")
        val IGNORED_CALL_APPS = stringSetPreferencesKey("ignored_call_apps")
        val EXCLUDED_CALLERS = stringSetPreferencesKey("excluded_callers")
        val FLOATING_BUBBLE = booleanPreferencesKey("floating_bubble")
        val PAUSE_MEDIA_ON_RECORD = booleanPreferencesKey("pause_media_on_record")
        val EXTERNAL_COPIES = booleanPreferencesKey("external_copies_enabled")
        val CALL_AUDIO_RETENTION_DAYS = intPreferencesKey("call_audio_retention_days")
        val CALL_AUDIO_MAX_MB = intPreferencesKey("call_audio_max_mb")
        val PAIR_ROLE = stringPreferencesKey("pair_role")
        val PAIR_SCOPES = stringSetPreferencesKey("pair_scopes")
        val UPDATE_AUTO_CHECK = booleanPreferencesKey("update_auto_check")
        val UPDATE_LAST_CHECK_AT = longPreferencesKey("update_last_check_at")
        val UPDATE_NEXT_ALLOWED_AT = longPreferencesKey("update_next_allowed_at")
        val UPDATE_LAST_SEEN_FINGERPRINT = stringPreferencesKey("update_last_seen_fingerprint")
        val UPDATE_LAST_SEEN_VERSION_CODE = longPreferencesKey("update_last_seen_version_code")
        val UPDATE_LAST_INSTALL_RESULT = stringPreferencesKey("update_last_install_result")
        val UPDATE_GITHUB_REPO = stringPreferencesKey("update_github_repo")
        val UPDATE_LAST_OUTCOME = stringPreferencesKey("update_last_outcome")
        val UPDATE_LAST_MESSAGE = stringPreferencesKey("update_last_message")
        val UPDATE_AVAILABLE_RELEASE_JSON = stringPreferencesKey("update_available_release_json")
        val UPDATE_AVAILABLE_ASSET_NAME = stringPreferencesKey("update_available_asset_name")
        val UPDATE_AVAILABLE_REPO = stringPreferencesKey("update_available_repo")
        val UPDATE_AUTO_INSTALL = booleanPreferencesKey("update_auto_install")
    }

    // Serializes pairing credential mutations (startup legacy discard, clear,
    // persist) so a startup discard can never race a fresh pairing save.
    private val pairingMutex = Mutex()

    // Bumped whenever pairing credentials (token or host pin) change so the
    // combined `isPaired` flow re-evaluates without polling encrypted prefs.
    private val credentialRevision = MutableStateFlow(0L)
    private fun bumpCredentialRevision() {
        credentialRevision.update { it + 1 }
    }

    val host: StateFlow<String> = app.prefsDataStore.data.map { it[Plain.HOST] ?: "" }
        .stateIn(scope, SharingStarted.Eagerly, "")
    val port: StateFlow<Int> = app.prefsDataStore.data.map { it[Plain.PORT] ?: 9000 }
        .stateIn(scope, SharingStarted.Eagerly, 9000)
    val deviceName: StateFlow<String> = app.prefsDataStore.data.map { it[Plain.DEVICE_NAME] ?: "" }
        .stateIn(scope, SharingStarted.Eagerly, "")
    val streaming: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.STREAMING] ?: false
    }.stateIn(scope, SharingStarted.Eagerly, false)
    val language: StateFlow<String> = app.prefsDataStore.data.map { it[Plain.LANGUAGE] ?: "auto" }
        .stateIn(scope, SharingStarted.Eagerly, "auto")

    /** Ship the in-app debug log to the host when set (default off). */
    val sendingLogs: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.SEND_LOGS] ?: false
    }.stateIn(scope, SharingStarted.Eagerly, false)
    /** Ship per-transcription quality reports to the host when set (default off). */
    val sendingQuality: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.SEND_QUALITY] ?: false
    }.stateIn(scope, SharingStarted.Eagerly, false)
    /** Internal counter of log lines currently buffered but not yet sent. */
    val logsBuffered: StateFlow<Int> = app.prefsDataStore.data.map {
        it[Plain.LOGS_BUFFERED] ?: 0
    }.stateIn(scope, SharingStarted.Eagerly, 0)
    /** Streamed-chunk length in milliseconds (default 4000 = 4s). */
    val chunkMillis: StateFlow<Int> = app.prefsDataStore.data.map {
        it[Plain.CHUNK_MILLIS] ?: 4000
    }.stateIn(scope, SharingStarted.Eagerly, 4000)

    /**
     * Where dictation text is committed: the phone's focused field ("phone")
     * or the host PC ("host"). Contract with the IME: it reads this value and
     * passes it to SrsApi.transcribe() so the host can paste into its active
     * desktop window. Anything not "phone"/"host" is coerced to "phone".
     */
    val outputDestination: StateFlow<String> = app.prefsDataStore.data.map {
        it[Plain.OUTPUT_DESTINATION]?.takeIf { v -> v == "phone" || v == "host" || v == "notes" } ?: "phone"
    }.stateIn(scope, SharingStarted.Eagerly, "phone")

    /**
     * Last value /health reported for "this device may paste on the PC".
     * While the host is unreachable the remembered grant decides whether
     * "To: PC" can still be selected; without one it is not offered.
     */
    val remoteOutputGranted: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.REMOTE_OUTPUT_GRANTED] ?: false
    }.stateIn(scope, SharingStarted.Eagerly, false)

    suspend fun setRemoteOutputGranted(value: Boolean) {
        app.prefsDataStore.edit { it[Plain.REMOTE_OUTPUT_GRANTED] = value }
    }

    /**
     * Cold-start read straight from disk: fail closed (false) on any error.
     * The StateFlow above starts false until DataStore's first emission, so
     * background jobs must read the persisted grant instead of the flow.
     */
    suspend fun loadRemoteOutputGranted(): Boolean = runCatching {
        app.prefsDataStore.data.first()[Plain.REMOTE_OUTPUT_GRANTED] ?: false
    }.getOrDefault(false)

    /**
     * A remembered PC grant belongs to the current pairing/host; a new pairing
     * or unpair must never inherit the old permission.
     */
    suspend fun resetPcOutputPermission() {
        app.prefsDataStore.edit { prefs ->
            prefs[Plain.REMOTE_OUTPUT_GRANTED] = false
            if (prefs[Plain.OUTPUT_DESTINATION] == "host") {
                prefs[Plain.OUTPUT_DESTINATION] = "phone"
            }
        }
    }

    /**
     * How much of the screen the voice keyboard occupies, as a fraction of the
     * display height. Default 32%; clamped to 15%..55% (55% is the old fixed
     * size). The IME observes this live so a change applies without a restart.
     */
    val keyboardHeightFraction: StateFlow<Float> = app.prefsDataStore.data.map {
        (it[Plain.KEYBOARD_HEIGHT_FRACTION] ?: 0.32f).coerceIn(0.15f, 0.55f)
    }.stateIn(scope, SharingStarted.Eagerly, 0.32f)

    /**
     * One-row "super compact" keyboard: mic, space, enter, backspace, cancel
     * and the keyboard switch only. It wraps its content (~10% of the screen)
     * and ignores [keyboardHeightFraction].
     */
    val compactKeyboard: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.COMPACT_KEYBOARD] ?: false
    }.stateIn(scope, SharingStarted.Eagerly, false)

    /** Start recording automatically when the voice keyboard opens (default on). */
    val autoStart: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.AUTO_START] ?: true
    }.stateIn(scope, SharingStarted.Eagerly, true)

    /** Show interim preview text to the IME while recording (default on). */
    val livePreview: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.LIVE_PREVIEW] ?: true
    }.stateIn(scope, SharingStarted.Eagerly, true)

    /** Strip filler sounds (uh/äh/ähm) from transcripts (default on). */
    val fillerCleanup: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.FILLER_CLEANUP] ?: true
    }.stateIn(scope, SharingStarted.Eagerly, true)

    suspend fun setHost(value: String) = app.prefsDataStore.edit { it[Plain.HOST] = value }
    suspend fun setPort(value: Int) = app.prefsDataStore.edit { it[Plain.PORT] = value }
    suspend fun setDeviceName(value: String) = app.prefsDataStore.edit { it[Plain.DEVICE_NAME] = value }
    suspend fun setStreaming(value: Boolean) = app.prefsDataStore.edit { it[Plain.STREAMING] = value }
    suspend fun setLanguage(value: String) = app.prefsDataStore.edit { it[Plain.LANGUAGE] = value }
    suspend fun setSendingLogs(value: Boolean) = app.prefsDataStore.edit { it[Plain.SEND_LOGS] = value }
    suspend fun setSendingQuality(value: Boolean) = app.prefsDataStore.edit { it[Plain.SEND_QUALITY] = value }
    suspend fun setLogsBuffered(value: Int) = app.prefsDataStore.edit { it[Plain.LOGS_BUFFERED] = value }
    suspend fun setChunkMillis(value: Int) = app.prefsDataStore.edit { it[Plain.CHUNK_MILLIS] = value }

    /**
     * Persist the keyboard height fraction, coercing the value into the
     * supported 0.15f..0.55f range so a bad input can never lock the keyboard
     * to an unusable size.
     */
    suspend fun setKeyboardHeightFraction(v: Float) =
        app.prefsDataStore.edit { it[Plain.KEYBOARD_HEIGHT_FRACTION] = v.coerceIn(0.15f, 0.55f) }

    suspend fun setCompactKeyboard(v: Boolean) =
        app.prefsDataStore.edit { it[Plain.COMPACT_KEYBOARD] = v }

    suspend fun setAutoStart(v: Boolean) = app.prefsDataStore.edit { it[Plain.AUTO_START] = v }
    suspend fun setLivePreview(v: Boolean) = app.prefsDataStore.edit { it[Plain.LIVE_PREVIEW] = v }
    suspend fun setFillerCleanup(v: Boolean) = app.prefsDataStore.edit { it[Plain.FILLER_CLEANUP] = v }

    /**
     * Persist the dictation output destination. Only "phone"/"host" are
     * accepted; anything else is coerced to "phone".
     */
    suspend fun setOutputDestination(value: String) {
        val normalized = when (value) {
            "host" -> "host"
            "notes" -> "notes"
            else -> "phone"
        }
        app.prefsDataStore.edit { it[Plain.OUTPUT_DESTINATION] = normalized }
    }

    /**
     * Apps whose calls are never recorded automatically. The package name is
     * the foreground app when the call started (kept by the accessibility
     * service, which reads only the package name, never window content).
     */
    val ignoredCallApps: StateFlow<Set<String>> = app.prefsDataStore.data.map {
        it[Plain.IGNORED_CALL_APPS] ?: emptySet()
    }.stateIn(scope, SharingStarted.Eagerly, emptySet())

    suspend fun ignoreCallApp(pkg: String) {
        val p = pkg.trim()
        if (p.isEmpty()) return
        app.prefsDataStore.edit { it[Plain.IGNORED_CALL_APPS] = (it[Plain.IGNORED_CALL_APPS] ?: emptySet()) + p }
    }

    suspend fun unignoreCallApp(pkg: String) {
        app.prefsDataStore.edit { it[Plain.IGNORED_CALL_APPS] = (it[Plain.IGNORED_CALL_APPS] ?: emptySet()) - pkg }
    }

    suspend fun clearIgnoredCallApps() {
        app.prefsDataStore.edit { it[Plain.IGNORED_CALL_APPS] = emptySet() }
    }

    /**
     * Persistent exclusion list of callers. Each element is one JSON-encoded
     * [ExcludedCaller]; corrupt entries are skipped individually.
     */
    @Volatile
    private var excludedCache: List<ExcludedCaller> = emptyList()
    private val excludedMutex = Mutex()

    val excludedCallersState: StateFlow<DecodedExcludedCallers> = app.prefsDataStore.data.map { prefs ->
        val decoded = CallerExclusions.decodeSet(prefs[Plain.EXCLUDED_CALLERS] ?: emptySet())
        decoded.copy(entries = CallerExclusions.sortForUi(decoded.entries))
    }.stateIn(scope, SharingStarted.Eagerly, DecodedExcludedCallers(emptyList(), 0))

    /** Warm cache for the synchronous call-recorder path. */
    fun excludedCallersNow(): List<ExcludedCaller> = excludedCache

    private fun splitStoredCallers(raw: Set<String>): Pair<List<ExcludedCaller>, List<String>> {
        val valid = ArrayList<ExcludedCaller>(raw.size)
        val invalid = ArrayList<String>()
        for (item in raw) {
            val entry = CallerExclusions.decodeEntry(item)
            if (entry == null) invalid.add(item) else valid.add(entry)
        }
        return valid to invalid
    }

    /** One-shot disk read for startup warm-up and reconciliation. */
    suspend fun loadExcludedCallers(): List<ExcludedCaller> {
        return excludedMutex.withLock {
            val prefs = app.prefsDataStore.data.first()
            val decoded = CallerExclusions.decodeSet(prefs[Plain.EXCLUDED_CALLERS] ?: emptySet())
            val sorted = CallerExclusions.sortForUi(decoded.entries)
            excludedCache = sorted
            sorted
        }
    }

    suspend fun addExcludedCaller(entry: ExcludedCaller) {
        excludedMutex.withLock {
            var updated: List<ExcludedCaller> = emptyList()
            app.prefsDataStore.edit { prefs ->
                val (current, invalidRaw) = splitStoredCallers(prefs[Plain.EXCLUDED_CALLERS] ?: emptySet())
                val merged = CallerExclusions.mergedForAdd(current, entry)
                prefs[Plain.EXCLUDED_CALLERS] =
                    (invalidRaw + merged.map { CallerExclusions.encodeEntry(it) }).toSet()
                updated = merged
            }
            excludedCache = CallerExclusions.sortForUi(updated)
        }
    }

    suspend fun removeExcludedCaller(entry: ExcludedCaller) {
        excludedMutex.withLock {
            var updated: List<ExcludedCaller> = emptyList()
            app.prefsDataStore.edit { prefs ->
                val (current, invalidRaw) = splitStoredCallers(prefs[Plain.EXCLUDED_CALLERS] ?: emptySet())
                val remaining = current.filterNot {
                    it == entry || CallerExclusions.sameCaller(it, entry)
                }
                prefs[Plain.EXCLUDED_CALLERS] =
                    (invalidRaw + remaining.map { CallerExclusions.encodeEntry(it) }).toSet()
                updated = remaining
            }
            excludedCache = CallerExclusions.sortForUi(updated)
        }
    }

    suspend fun clearExcludedCallers() {
        excludedMutex.withLock {
            app.prefsDataStore.edit { it[Plain.EXCLUDED_CALLERS] = emptySet() }
            excludedCache = emptyList()
        }
    }

    /**
     * Whether the user has a complete pairing v3 state: host, valid port,
     * bearer token AND a validated pinned host certificate.
     */
    val isPaired: Flow<Boolean> = kotlinx.coroutines.flow.combine(
        app.prefsDataStore.data, credentialRevision
    ) { prefs, _ ->
        PairingPolicy.isPairedValue(
            prefs[Plain.HOST],
            prefs[Plain.PORT] ?: 9000,
            hasToken(),
            loadHostPin() != null,
        )
    }

    /** Direct fail-closed read for call sites that cannot await the flow. */
    fun isPairedNow(): Boolean =
        host.value.isNotBlank() && port.value in 1..65535 && hasToken() && loadHostPin() != null

    /** Pairing role advertised by the host ("guest" or "owner"; "" if unset). */
    val pairRole: StateFlow<String> = app.prefsDataStore.data.map {
        it[Plain.PAIR_ROLE] ?: ""
    }.stateIn(scope, SharingStarted.Eagerly, "")

    /** Scopes advertised by the host, in canonical order. */
    val pairScopes: StateFlow<List<String>> = app.prefsDataStore.data.map { prefs ->
        val stored = prefs[Plain.PAIR_SCOPES] ?: emptySet()
        listOf("transcribe", "remote_output").filter { it in stored }
    }.stateIn(scope, SharingStarted.Eagerly, emptyList())

    suspend fun setPairingInfo(role: String, scopes: List<String>) {
        val normalizedRole = if (role == "guest" || role == "owner") role else ""
        val normalizedScopes = scopes
            .filter { it == "transcribe" || it == "remote_output" }
            .distinct()
        app.prefsDataStore.edit { prefs ->
            prefs[Plain.PAIR_ROLE] = normalizedRole
            prefs[Plain.PAIR_SCOPES] = normalizedScopes.toSet()
        }
    }

    /**
     * Last non-SRS keyboard the user selected (component id). The IME's switch
     * button uses it for a deterministic switch instead of relying on the
     * OEM's unreliable "previous input method".
     */
    val lastOtherIme: StateFlow<String> = app.prefsDataStore.data.map {
        it[Plain.LAST_OTHER_IME] ?: ""
    }.stateIn(scope, SharingStarted.Eagerly, "")

    suspend fun setLastOtherIme(id: String) =
        app.prefsDataStore.edit { it[Plain.LAST_OTHER_IME] = id }

    /**
     * How long finished job metadata and History dedupe receipts are kept.
     * 0 means never prune. Transcripts and pending audio are never pruned.
     */
    val metadataRetentionDays: StateFlow<Int> = app.prefsDataStore.data.map {
        (it[Plain.METADATA_RETENTION_DAYS] ?: DEFAULT_RETENTION_DAYS).coerceIn(0, 3650)
    }.stateIn(scope, SharingStarted.Eagerly, DEFAULT_RETENTION_DAYS)

    suspend fun setMetadataRetentionDays(v: Int) =
        app.prefsDataStore.edit { it[Plain.METADATA_RETENTION_DAYS] = v.coerceIn(0, 3650) }

    /** Read the stored value (not the StateFlow's initial value) at startup. */
    suspend fun loadMetadataRetentionDays(): Int =
        (app.prefsDataStore.data.first()[Plain.METADATA_RETENTION_DAYS] ?: DEFAULT_RETENTION_DAYS)
            .coerceIn(0, 3650)

    // --- Automatic copies into Documents/VoxNote (default off) ------------
    private val _externalCopies = MutableStateFlow(false)

    /**
     * Also save transcripts, notes and call notes as text files in the public
     * Documents/VoxNote folder (default off: writing user content into shared
     * storage is opt-in). Kept in a plain StateFlow that [setExternalCopies]
     * updates synchronously, so the copy engine sees a toggle the moment the
     * save returns (no race with the DataStore collector).
     */
    val externalCopies: StateFlow<Boolean> = _externalCopies

    suspend fun setExternalCopies(v: Boolean) {
        app.prefsDataStore.edit { it[Plain.EXTERNAL_COPIES] = v }
        _externalCopies.value = v
    }

    /** One-shot disk read for startup warm-up of [externalCopies]. */
    suspend fun loadExternalCopies(): Boolean {
        val v = app.prefsDataStore.data.first()[Plain.EXTERNAL_COPIES] ?: false
        _externalCopies.value = v
        return v
    }

    // --- App language (UI), not the transcription language ----------------
    /**
     * Length of one meeting segment in milliseconds (default 5 minutes).
     *
     * A meeting is cut into segments so that a long recording never becomes
     * one huge upload and a failure never loses more than one segment.
     */
    val meetingSegmentMillis: StateFlow<Int> = app.prefsDataStore.data.map {
        (it[Plain.MEETING_SEGMENT_MILLIS] ?: DEFAULT_MEETING_SEGMENT_MILLIS).coerceIn(60_000, 3_600_000)
    }.stateIn(scope, SharingStarted.Eagerly, DEFAULT_MEETING_SEGMENT_MILLIS)

    suspend fun setMeetingSegmentMillis(v: Int) =
        app.prefsDataStore.edit { it[Plain.MEETING_SEGMENT_MILLIS] = v.coerceIn(60_000, 3_600_000) }

    /**
     * Record phone and VoIP calls automatically (default off).
     *
     * The capture needs the accessibility-service exemption to survive
     * Android's concurrent-capture rule, and it costs a little battery while
     * it is armed, so it is opt-in.
     */
    val recordCalls: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.RECORD_CALLS] ?: false
    }.stateIn(scope, SharingStarted.Eagerly, false)

    suspend fun setRecordCalls(v: Boolean) =
        app.prefsDataStore.edit { it[Plain.RECORD_CALLS] = v }

    /** One-shot disk read for cold-start call reconciliation. */
    suspend fun loadRecordCalls(): Boolean =
        app.prefsDataStore.data.first()[Plain.RECORD_CALLS] ?: false

    /**
     * The draggable floating microphone bubble over other apps (default off).
     *
     * Opt-in because it keeps one foreground service alive while enabled and
     * needs both "display over other apps" and the accessibility service for
     * automatic insertion. Off means no service, no window, no notification.
     */
    val floatingBubble: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.FLOATING_BUBBLE] ?: false
    }.stateIn(scope, SharingStarted.Eagerly, false)

    suspend fun setFloatingBubble(v: Boolean) =
        app.prefsDataStore.edit { it[Plain.FLOATING_BUBBLE] = v }

    /**
     * Pause music/podcasts while a recording is capturing (default on).
     * Implemented with a transient audio focus request held for the recording
     * session; see MediaFocusController.
     */
    val pauseMediaOnRecord: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.PAUSE_MEDIA_ON_RECORD] ?: true
    }.stateIn(scope, SharingStarted.Eagerly, true)

    suspend fun setPauseMediaOnRecord(v: Boolean) =
        app.prefsDataStore.edit { it[Plain.PAUSE_MEDIA_ON_RECORD] = v }

    /**
     * How long retained call audio is kept (default 30 days). 0 means never
     * auto-delete by age (the storage limit still applies).
     */
    val callAudioRetentionDays: StateFlow<Int> = app.prefsDataStore.data.map {
        (it[Plain.CALL_AUDIO_RETENTION_DAYS] ?: DEFAULT_CALL_AUDIO_RETENTION_DAYS).coerceIn(0, 3650)
    }.stateIn(scope, SharingStarted.Eagerly, DEFAULT_CALL_AUDIO_RETENTION_DAYS)

    suspend fun setCallAudioRetentionDays(v: Int) =
        app.prefsDataStore.edit { it[Plain.CALL_AUDIO_RETENTION_DAYS] = v.coerceIn(0, 3650) }

    suspend fun loadCallAudioRetentionDays(): Int =
        (app.prefsDataStore.data.first()[Plain.CALL_AUDIO_RETENTION_DAYS] ?: DEFAULT_CALL_AUDIO_RETENTION_DAYS)
            .coerceIn(0, 3650)

    /**
     * Total call-audio storage cap in MB (default 1024 = 1 GB). 0 means
     * unlimited. Oldest call audio is removed first when the cap is reached.
     */
    val callAudioMaxMb: StateFlow<Int> = app.prefsDataStore.data.map {
        (it[Plain.CALL_AUDIO_MAX_MB] ?: DEFAULT_CALL_AUDIO_MAX_MB).coerceIn(0, 102400)
    }.stateIn(scope, SharingStarted.Eagerly, DEFAULT_CALL_AUDIO_MAX_MB)

    suspend fun setCallAudioMaxMb(v: Int) =
        app.prefsDataStore.edit { it[Plain.CALL_AUDIO_MAX_MB] = v.coerceIn(0, 102400) }

    suspend fun loadCallAudioMaxMb(): Int =
        (app.prefsDataStore.data.first()[Plain.CALL_AUDIO_MAX_MB] ?: DEFAULT_CALL_AUDIO_MAX_MB)
            .coerceIn(0, 102400)

    /**
     * One-shot disk read for cold-start restore. The StateFlow's initial
     * placeholder is false, so `.value` / `.first()` on it can race the first
     * DataStore emission and wrongly report "off".
     */
    suspend fun loadFloatingBubble(): Boolean =
        app.prefsDataStore.data.first()[Plain.FLOATING_BUBBLE] ?: false

    /** One-shot disk read of the configured host address (never the placeholder). */
    suspend fun loadHost(): String =
        app.prefsDataStore.data.first()[Plain.HOST] ?: ""

    /**
     * The language of the app UI and the keyboard. This is separate from
     * [language], which is the language the host transcribes in.
     *
     * Kept in a plain SharedPreferences file (see [LocaleHelper]) because it
     * must be readable synchronously in `attachBaseContext`. The platform
     * LocaleManager wins on Android 13+, where the user can also change the
     * language in the system settings.
     */
    private val localeState = MutableStateFlow(LocaleHelper.SYSTEM)
    val uiLanguage: StateFlow<String> = localeState

    init {
        // The platform is the source of truth on Android 13+ (the user can
        // change the language in the system settings); older releases use
        // whatever we stored ourselves.
        val tag = LocaleHelper.currentTag(app)
        if (tag.isNotBlank()) {
            localeState.value = tag
            LocaleHelper.apply(app, tag)
        }
        scope.launch {
            app.prefsDataStore.data.collect { prefs ->
                _externalCopies.value = prefs[Plain.EXTERNAL_COPIES] ?: false
            }
        }
    }

    /**
     * Switch the app language. On Android 13+ the platform recreates the UI;
     * on older releases the caller has to recreate the Activity.
     */
    fun setUiLanguage(tag: String) {
        val normalized = if (tag == LocaleHelper.SYSTEM || tag !in LocaleHelper.SUPPORTED) {
            LocaleHelper.SYSTEM
        } else {
            tag
        }
        LocaleHelper.apply(app, normalized)
        localeState.value = normalized
    }

    // --- Secure storage: bearer token + pinned host identity -----------------
    private val securePrefs by lazy(LazyThreadSafetyMode.SYNCHRONIZED) {
        val masterKey = MasterKey.Builder(app)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build()
        EncryptedSharedPreferences.create(
            app,
            SECURE_FILE,
            masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
        )
    }

    // In-memory cache for the pinned host identity (validated on load).
    @Volatile
    private var pinCache: HostPin? = null
    private var pinLoaded = false

    @Synchronized
    private fun invalidatePinCache() {
        pinCache = null
        pinLoaded = true
    }

    // Every read and write of the encrypted prefs is guarded: a keystore or
    // file failure must turn into "not paired" (the pairing screen) instead of
    // killing the app process during first composition.
    fun hasToken(): Boolean = runCatching {
        securePrefs.getString(KEY_TOKEN, null)?.isNotBlank() == true
    }.getOrDefault(false)

    fun loadToken(): String = runCatching {
        securePrefs.getString(KEY_TOKEN, null).orEmpty()
    }.getOrDefault("")

    /** Host-issued paired device id ("" for pre-v3 pairings). */
    fun loadPairedDeviceId(): String = runCatching {
        securePrefs.getString(KEY_DEVICE_ID, null).orEmpty()
    }.getOrDefault("")

    /**
     * Pinned host identity, cached after first read. A missing, malformed or
     * hash-mismatched stored pin is treated as unpaired (cached as null).
     */
    @Synchronized
    fun loadHostPin(): HostPin? {
        if (pinLoaded) return pinCache
        pinLoaded = true
        val loaded = runCatching {
            val id = securePrefs.getString(KEY_HOST_ID, null)
            val pem = securePrefs.getString(KEY_CERT_PEM, null)
            if (id == null || pem == null || !PairingCrypto.isHex64(id)) {
                null
            } else {
                val cert = HostTls.parseCertPem(pem)
                if (cert == null || HostTls.spkiSha256Hex(cert) != id) null
                else HostPin(id, pem)
            }
        }.getOrNull()
        pinCache = loaded
        return loaded
    }

    /** Persist the pinned host identity (validated) and commit synchronously. */
    @Synchronized
    fun saveHostPin(pin: HostPin) {
        val cert = HostTls.parseCertPem(pin.certPem)
        check(
            PairingCrypto.isHex64(pin.hostId) &&
                cert != null &&
                HostTls.spkiSha256Hex(cert) == pin.hostId
        ) { "Invalid host pin" }
        val pem = HostTls.certToPem(cert)
        val saved = runCatching {
            securePrefs.edit()
                .putString(KEY_HOST_ID, pin.hostId)
                .putString(KEY_CERT_PEM, pem)
                .commit()
        }.getOrDefault(false)
        check(saved) { "Could not save pairing credentials" }
        pinCache = HostPin(pin.hostId, pem)
        pinLoaded = true
        bumpCredentialRevision()
    }

    /** Opaque credential reference; no token ever appears in job sidecars. */
    @Synchronized
    fun pairingIdentity(): String {
        if (!hasToken()) return "unpaired"
        val existing = runCatching { securePrefs.getString(KEY_PAIRING_ID, null) }.getOrNull()
        if (!existing.isNullOrBlank()) return existing
        val id = java.util.UUID.randomUUID().toString()
        val saved = runCatching {
            securePrefs.edit().putString(KEY_PAIRING_ID, id).commit()
        }.getOrDefault(false)
        return if (saved) id else "unpaired"
    }

    @Synchronized
    fun saveToken(token: String, deviceId: String? = null) {
        val id = if (token == loadToken()) pairingIdentity() else java.util.UUID.randomUUID().toString()
        val saved = runCatching {
            val editor = securePrefs.edit()
                .putString(KEY_TOKEN, token)
                .putString(KEY_PAIRING_ID, id)
            if (deviceId != null) {
                if (deviceId.isBlank()) editor.remove(KEY_DEVICE_ID)
                else editor.putString(KEY_DEVICE_ID, deviceId.trim())
            }
            editor.commit()
        }.getOrDefault(false)
        check(saved) { "Could not save pairing credentials" }
        bumpCredentialRevision()
    }

    /**
     * Forget the pairing completely: bearer token, pairing id, pinned host
     * identity and the host-advertised role/scopes. Does NOT touch the
     * remembered PC output grant; callers reset that FIRST (fail-closed).
     *
     * The secure commit, the DataStore edit and the revision bump run
     * independently so one failure never skips the others. A failed secure
     * commit drops the pin cache as "not loaded" (so the next read reflects
     * disk) and throws after the cleanup, which callers catch.
     */
    suspend fun clearPairingCredentials() = pairingMutex.withLock {
        val committed = runCatching {
            securePrefs.edit()
                .remove(KEY_TOKEN)
                .remove(KEY_PAIRING_ID)
                .remove(KEY_DEVICE_ID)
                .remove(KEY_HOST_ID)
                .remove(KEY_CERT_PEM)
                .commit()
        }.getOrDefault(false)
        if (committed) {
            invalidatePinCache()
        } else {
            synchronized(this@SettingsStore) {
                pinCache = null
                pinLoaded = false
            }
        }
        runCatching {
            app.prefsDataStore.edit { prefs ->
                prefs.remove(Plain.PAIR_ROLE)
                prefs.remove(Plain.PAIR_SCOPES)
            }
        }
        bumpCredentialRevision()
        if (!committed) {
            throw IllegalStateException("Could not clear pairing credentials")
        }
    }

    /**
     * Persist a complete pairing under the pairing mutex in fail-closed order:
     * reset the remembered PC grant first, then host/role metadata, then the
     * bearer token and the pinned host certificate last.
     */
    suspend fun savePairing(
        host: String,
        port: Int,
        deviceName: String,
        deviceId: String,
        role: String,
        scopes: List<String>,
        token: String,
        pin: HostPin,
    ) = pairingMutex.withLock {
        resetPcOutputPermission()
        setHost(host)
        setPort(port)
        setDeviceName(deviceName)
        setPairingInfo(role, scopes)
        saveToken(token, deviceId)
        saveHostPin(pin)
    }

    /**
     * Startup reconciliation for legacy/partial installs: old tokens without a
     * valid pin, orphan pins, http:// hosts and non-canonical hosts are
     * cleared or migrated by [PairingPolicy.planLegacy]. Returns true when
     * anything was cleared or migrated.
     */
    suspend fun discardLegacyPairing(): Boolean = pairingMutex.withLock {
        val prefs = app.prefsDataStore.data.first()
        val hostRaw = prefs[Plain.HOST] ?: ""
        val plan = PairingPolicy.planLegacy(hasToken(), loadHostPin() != null, hostRaw)
        var changed = false
        if (plan.clearPin) {
            runCatching {
                securePrefs.edit().remove(KEY_HOST_ID).remove(KEY_CERT_PEM).commit()
            }
            invalidatePinCache()
            changed = true
        }
        if (plan.clearCredentials) {
            runCatching {
                securePrefs.edit()
                    .remove(KEY_TOKEN)
                    .remove(KEY_PAIRING_ID)
                    .remove(KEY_DEVICE_ID)
                    .commit()
            }
            app.prefsDataStore.edit { editable ->
                editable.remove(Plain.PAIR_ROLE)
                editable.remove(Plain.PAIR_SCOPES)
            }
            resetPcOutputPermission()
            changed = true
        }
        if (plan.clearHost) {
            app.prefsDataStore.edit { editable -> editable.remove(Plain.HOST) }
            changed = true
        } else {
            val migrated = plan.newHost
            if (migrated != null) {
                app.prefsDataStore.edit { editable -> editable[Plain.HOST] = migrated }
                changed = true
            }
        }
        if (changed) bumpCredentialRevision()
        // An orphan pin without a token (or leftover partial state) must not
        // keep a remembered PC output grant from a previous pairing.
        if (!(hasToken() && loadHostPin() != null)) {
            resetPcOutputPermission()
        }
        changed
    }

    // --- In-app updates (GitHub Releases) ---------------------------------
    /** Check GitHub Releases automatically about once a day (default on). */
    val updateAutoCheck: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.UPDATE_AUTO_CHECK] ?: true
    }.stateIn(scope, SharingStarted.Eagerly, true)

    suspend fun setUpdateAutoCheck(value: Boolean) =
        app.prefsDataStore.edit { it[Plain.UPDATE_AUTO_CHECK] = value }

    /** One-shot disk read for the auto-check gate. */
    suspend fun loadUpdateAutoCheck(): Boolean =
        app.prefsDataStore.data.first()[Plain.UPDATE_AUTO_CHECK] ?: true

    /** Install downloaded updates automatically when nothing is recording (default off). */
    val updateAutoInstall: StateFlow<Boolean> = app.prefsDataStore.data.map {
        it[Plain.UPDATE_AUTO_INSTALL] ?: false
    }.stateIn(scope, SharingStarted.Eagerly, false)

    suspend fun setUpdateAutoInstall(value: Boolean) =
        app.prefsDataStore.edit { it[Plain.UPDATE_AUTO_INSTALL] = value }

    /** One-shot disk read for the auto-install gate. */
    suspend fun loadUpdateAutoInstall(): Boolean =
        app.prefsDataStore.data.first()[Plain.UPDATE_AUTO_INSTALL] ?: false

    /** Last update check result: outcome "" | "uptodate" | "available" | "error". */
    suspend fun setUpdateLastCheckOutcome(outcome: String, message: String = "") {
        app.prefsDataStore.edit { prefs ->
            prefs[Plain.UPDATE_LAST_OUTCOME] = outcome
            prefs[Plain.UPDATE_LAST_MESSAGE] = message
        }
    }

    suspend fun loadUpdateCheckOutcome(): Pair<String, String> {
        val prefs = app.prefsDataStore.data.first()
        return (prefs[Plain.UPDATE_LAST_OUTCOME] ?: "") to
            (prefs[Plain.UPDATE_LAST_MESSAGE] ?: "")
    }

    /** Persist the last available release so the UI can restore it after a restart. */
    suspend fun setUpdateAvailableInfo(releaseJson: String, assetName: String, repo: String) {
        app.prefsDataStore.edit { prefs ->
            prefs[Plain.UPDATE_AVAILABLE_RELEASE_JSON] = releaseJson
            prefs[Plain.UPDATE_AVAILABLE_ASSET_NAME] = assetName
            prefs[Plain.UPDATE_AVAILABLE_REPO] = repo
        }
    }

    suspend fun loadUpdateAvailableInfo(): Triple<String, String, String>? {
        val prefs = app.prefsDataStore.data.first()
        val releaseJson = prefs[Plain.UPDATE_AVAILABLE_RELEASE_JSON] ?: ""
        if (releaseJson.isBlank()) return null
        return Triple(
            releaseJson,
            prefs[Plain.UPDATE_AVAILABLE_ASSET_NAME] ?: "",
            prefs[Plain.UPDATE_AVAILABLE_REPO] ?: "",
        )
    }

    suspend fun clearUpdateAvailableInfo() {
        app.prefsDataStore.edit { prefs ->
            prefs.remove(Plain.UPDATE_AVAILABLE_RELEASE_JSON)
            prefs.remove(Plain.UPDATE_AVAILABLE_ASSET_NAME)
            prefs.remove(Plain.UPDATE_AVAILABLE_REPO)
        }
    }

    /** Custom GitHub update repository ("owner/name"); "" means the default. */
    val updateRepoRaw: StateFlow<String> = app.prefsDataStore.data.map {
        it[Plain.UPDATE_GITHUB_REPO] ?: ""
    }.stateIn(scope, SharingStarted.Eagerly, "")

    /** One-shot disk read of the configured update repository ("" = default). */
    suspend fun loadUpdateRepo(): String =
        app.prefsDataStore.data.first()[Plain.UPDATE_GITHUB_REPO] ?: ""

    /** Persist the normalized update repository, or "" when blank/invalid. */
    suspend fun setUpdateRepo(raw: String) {
        val normalized = UpdatePolicy.normalizeRepo(raw) ?: ""
        app.prefsDataStore.edit { it[Plain.UPDATE_GITHUB_REPO] = normalized }
    }

    /** Optional GitHub API token for updating from private repositories. */
    suspend fun loadUpdateToken(): String = withContext(Dispatchers.IO) {
        runCatching {
            val raw = securePrefs.getString(KEY_UPDATE_TOKEN, null).orEmpty().trim()
            if (UpdatePolicy.isValidToken(raw)) raw else ""
        }.getOrDefault("")
    }

    /**
     * Save (or clear, when blank) the optional update token, committed
     * synchronously on an IO thread. Returns the commit result; invalid
     * tokens are never written and return false.
     */
    suspend fun saveUpdateToken(token: String): Boolean = withContext(Dispatchers.IO) {
        val trimmed = token.trim()
        if (trimmed.isNotEmpty() && !UpdatePolicy.isValidToken(trimmed)) {
            return@withContext false
        }
        runCatching {
            val edit = securePrefs.edit()
            if (trimmed.isEmpty()) {
                edit.remove(KEY_UPDATE_TOKEN)
            } else {
                edit.putString(KEY_UPDATE_TOKEN, trimmed)
            }
            edit.commit()
        }.getOrDefault(false)
    }

    /** Reset the update-check throttle so a new source checks immediately. */
    suspend fun clearUpdateThrottle() {
        app.prefsDataStore.edit { prefs ->
            prefs[Plain.UPDATE_LAST_CHECK_AT] = 0L
            prefs[Plain.UPDATE_NEXT_ALLOWED_AT] = 0L
        }
    }

    /**
     * One-shot disk read of the updater throttling state. Never use the
     * StateFlow `.value` placeholders for throttling: their initial values
     * race the first DataStore emission.
     */
    suspend fun loadUpdateCheckState(): UpdateCheckState {
        val prefs = app.prefsDataStore.data.first()
        return UpdateCheckState(
            lastCheckAtMs = prefs[Plain.UPDATE_LAST_CHECK_AT] ?: 0L,
            nextAllowedAtMs = prefs[Plain.UPDATE_NEXT_ALLOWED_AT] ?: 0L,
            lastSeenFingerprint = prefs[Plain.UPDATE_LAST_SEEN_FINGERPRINT] ?: "",
            lastSeenVersionCode = prefs[Plain.UPDATE_LAST_SEEN_VERSION_CODE] ?: 0L,
        )
    }

    /**
     * Record a completed update check. When [nextAllowedAtMs] is set (rate
     * limit) it becomes the earliest next check; when null an already expired
     * throttle is cleared.
     */
    suspend fun markUpdateChecked(nowMs: Long, nextAllowedAtMs: Long?) {
        app.prefsDataStore.edit { prefs ->
            prefs[Plain.UPDATE_LAST_CHECK_AT] = nowMs
            if (nextAllowedAtMs != null) {
                prefs[Plain.UPDATE_NEXT_ALLOWED_AT] = nextAllowedAtMs
            } else {
                val existing = prefs[Plain.UPDATE_NEXT_ALLOWED_AT] ?: 0L
                if (nowMs >= existing) prefs.remove(Plain.UPDATE_NEXT_ALLOWED_AT)
            }
        }
    }

    /** Network-failure backoff: throttle the next auto check without burning the daily window. */
    suspend fun setUpdateNextAllowedAt(atMs: Long) {
        app.prefsDataStore.edit { it[Plain.UPDATE_NEXT_ALLOWED_AT] = atMs }
    }

    suspend fun setUpdateSeen(fingerprint: String, versionCode: Long) {
        app.prefsDataStore.edit { prefs ->
            prefs[Plain.UPDATE_LAST_SEEN_FINGERPRINT] = fingerprint
            prefs[Plain.UPDATE_LAST_SEEN_VERSION_CODE] = versionCode
        }
    }

    suspend fun setUpdateInstallResult(value: String) {
        app.prefsDataStore.edit { it[Plain.UPDATE_LAST_INSTALL_RESULT] = value }
    }

    /** Read and clear the persisted install result so it is shown only once. */
    suspend fun consumeUpdateInstallResult(): String? {
        var value: String? = null
        app.prefsDataStore.edit { prefs ->
            value = prefs[Plain.UPDATE_LAST_INSTALL_RESULT]
            prefs.remove(Plain.UPDATE_LAST_INSTALL_RESULT)
        }
        return value?.takeIf { it.isNotBlank() }
    }

    /**
     * Where a recording started now would be delivered. "host" is only used
     * while the PC paste is allowed: the live per-device answer from /health
     * when reachable, otherwise the remembered grant. Never selectable without
     * a grant, so a rejected PC job is not created in the first place.
     */
    fun outputDestinationFor(health: HealthMonitor.Status?): String {
        val dest = outputDestination.value.takeIf { it == "phone" || it == "host" || it == "notes" } ?: "phone"
        val liveAllowed = (health as? HealthMonitor.Status.Ok)?.remoteOutputAllowed
        val allowed = DestinationGate.hostAllowed(liveAllowed, remoteOutputGranted.value)
        return DestinationGate.effectiveDestination(dest, allowed)
    }

    fun jobTarget(
        addresses: List<String> = emptyList(),
        health: HealthMonitor.Status? = null,
    ): JobTarget = JobTarget(
        hostIdentity = pairingIdentity(), host = host.value, port = port.value,
        destination = outputDestinationFor(health), textFilters = fillerCleanup.value,
        routeAliases = NetworkAddresses.sanitizeAliases(addresses),
    )
}

/** Persisted updater state read once per throttling decision. */
data class UpdateCheckState(
    val lastCheckAtMs: Long,
    val nextAllowedAtMs: Long,
    val lastSeenFingerprint: String,
    val lastSeenVersionCode: Long,
)
