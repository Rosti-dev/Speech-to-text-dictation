package com.srs.android.ui

import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.srs.android.BuildConfig
import com.srs.android.R
import com.srs.android.SrsApplication
import com.srs.android.audio.AudioChunker
import com.srs.android.audio.AudioRecorder
import com.srs.android.audio.AudioSourceSelector
import com.srs.android.audio.CallMicAccess
import com.srs.android.audio.MeetingRecorder
import com.srs.android.data.CallAudioStore
import com.srs.android.data.CallerExclusions
import com.srs.android.data.CopyItem
import com.srs.android.data.DebugLog
import com.srs.android.data.ExternalCopyText
import com.srs.android.data.ExcludedCaller
import com.srs.android.data.DestinationGate
import com.srs.android.data.AudioFormats
import com.srs.android.data.HealthMonitor
import com.srs.android.data.HostIdentityException
import com.srs.android.data.HostPin
import com.srs.android.data.HostUrl
import com.srs.android.data.NoteEntry
import com.srs.android.data.NotesStore
import com.srs.android.data.PairCompletePollResponse
import com.srs.android.data.PairMeResponse
import com.srs.android.data.PairingApproval
import com.srs.android.data.PairingCrypto
import com.srs.android.data.PairingSas
import com.srs.android.data.PendingStore
import com.srs.android.data.PendingStore.PendingItem
import com.srs.android.data.SrsApi
import com.srs.android.data.SettingsStore
import com.srs.android.data.TranscriptEntry
import com.srs.android.data.TranscriptStore
import com.srs.android.data.TranscriptText
import com.srs.android.data.UpdateCheckState
import com.srs.android.data.UpdatePolicy
import com.srs.android.data.UpdatePolicy.SelectedRelease
import com.srs.android.data.UpdateStatePolicy
import com.srs.android.data.UpdateStatePolicy.UpdateStartupEffect
import com.srs.android.data.GitHubRelease
import com.srs.android.data.JobTarget
import com.srs.android.update.InstallGate
import com.srs.android.update.UpdateManager
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.json.Json
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch
import java.io.File
import java.io.IOException
import java.time.ZoneId
import java.util.UUID

/**
 * One ViewModel backing both the Pairing screen and the Main screen.
 * Holds references to the shared singletons from [SrsApplication] and exposes
 * state flows that Compose collects directly.
 *
 * The HealthMonitor is created here so its lifecycle matches the ViewModel
 * (which outlives configuration changes but stops when the user leaves the
 * activity). The RecordingPipeline is created per-screen because both the
 * Main activity and the IME need their own pipeline instance with its own
 * scope.
 */
class SrsViewModel(
    val settings: SettingsStore,
    val transcripts: TranscriptStore,
    val api: SrsApi,
    val recorder: AudioRecorder,
    val chunker: AudioChunker,
    val debugLog: DebugLog,
    val pending: PendingStore,
    private val notesStore: NotesStore,
    /** Application context: used to read/copy user-picked audio files. */
    private val appContext: Context,
) : ViewModel() {

    // --- Pairing (v3 method 3: matching code + host Allow) -----------------
    sealed interface PairingState {
        data object Idle : PairingState
        data object InFlight : PairingState
        data class Codes(val code: String, val role: String) : PairingState
        data class WaitingForHost(val code: String, val role: String) : PairingState
        data class Done(
            val deviceName: String,
            val role: String,
            val scopes: List<String>,
        ) : PairingState
        data class Failed(val message: String, val detail: String? = null) : PairingState
    }

    data class PairParams(
        val host: String,
        val port: Int?,
        val deviceName: String,
        val role: String = "guest",
    )

    private data class PendingPairing(
        val host: String,
        val port: Int,
        val deviceName: String,
        val pin: HostPin,
        val sessionId: String,
        val claimToken: String,
        val role: String,
        val code: String,
        val startedAtMs: Long,
    )

    private val _pairingState = MutableStateFlow<PairingState>(PairingState.Idle)
    val pairingState: StateFlow<PairingState> = _pairingState.asStateFlow()

    private var pendingPairing: PendingPairing? = null
    private var pairingJob: Job? = null

    /** Roles/permissions the host advertised for this pairing (Settings UI). */
    val pairRole: StateFlow<String> = settings.pairRole
    val pairScopes: StateFlow<List<String>> = settings.pairScopes

    private fun failPairing(state: PairingState.Failed) {
        pendingPairing = null
        _pairingState.value = state
    }

    private fun identityFailure(e: HostIdentityException): PairingState.Failed {
        val message = appContext.getString(
            if (e.expired) R.string.ui_pair_error_cert_invalid
            else R.string.ui_pair_error_host_changed
        )
        val detail = e.message?.takeIf { it.isNotBlank() && it != message }
        return PairingState.Failed(message, detail)
    }

    private fun beginHttpFailure(e: SrsApi.HttpException): PairingState.Failed {
        val why = e.reason
        val detail = (e.detailMessage ?: e.body).take(160).takeIf { it.isNotBlank() }
        val message = when {
            why == "pair_expired" || e.code == 410 ->
                appContext.getString(R.string.ui_pair_error_expired)
            why == "pair_session_claimed" -> appContext.getString(R.string.ui_pair_error_claimed)
            why == "pair_invalid_claim" -> appContext.getString(R.string.ui_pair_error_invalid)
            why == "pair_mode_off" -> appContext.getString(R.string.ui_pair_error_mode_off)
            why == "pair_role_not_allowed" -> appContext.getString(R.string.ui_pair_error_role_not_allowed)
            why == "pair_busy" -> appContext.getString(R.string.ui_pair_error_busy)
            e.code == 429 -> appContext.getString(R.string.ui_pair_error_rate)
            else -> appContext.getString(R.string.ui_pair_error_http_status, e.code)
        }
        return PairingState.Failed(message, detail?.takeIf { it != message })
    }

    private fun beginFailure(e: Exception): PairingState.Failed = when (e) {
        is HostIdentityException -> identityFailure(e)
        is SrsApi.HttpException -> beginHttpFailure(e)
        is IOException -> PairingState.Failed(
            appContext.getString(R.string.ui_pair_error_reach),
            e.message ?: e.javaClass.simpleName,
        )
        is IllegalStateException -> PairingState.Failed(
            appContext.getString(R.string.ui_pair_error_invalid),
            e.message,
        )
        else -> PairingState.Failed(appContext.getString(R.string.ui_pair_error_generic), e.message)
    }

    private fun pollHttpFailure(e: SrsApi.HttpException): PairingState.Failed {
        val why = e.reason
        val detail = (e.detailMessage ?: e.body).take(160).takeIf { it.isNotBlank() }
        val message = when {
            e.code == 410 || why == "pair_expired" ->
                appContext.getString(R.string.ui_pair_error_expired)
            why == "pair_denied" -> appContext.getString(R.string.ui_pair_error_denied)
            why == "pair_cancelled" -> appContext.getString(R.string.ui_pair_error_cancelled)
            why == "pair_invalid_claim" -> appContext.getString(R.string.ui_pair_error_invalid)
            why == "pair_session_claimed" -> appContext.getString(R.string.ui_pair_error_claimed)
            e.code == 429 -> appContext.getString(R.string.ui_pair_error_rate)
            e.code == 403 || e.code == 409 -> appContext.getString(R.string.ui_pair_error_invalid)
            else -> appContext.getString(R.string.ui_pair_error_http_status, e.code)
        }
        return PairingState.Failed(message, detail?.takeIf { it != message })
    }

    fun pair(params: PairParams) {
        val rawHost = params.host.trim()
        if (rawHost.startsWith("http://", ignoreCase = true)) {
            _pairingState.value = PairingState.Failed(appContext.getString(R.string.ui_pair_error_http))
            return
        }
        val entry = HostUrl.parseEntry(rawHost)
        val port = params.port
        if (entry == null || port == null || port !in 1..65535) {
            _pairingState.value = PairingState.Failed(appContext.getString(R.string.ui_pair_error_host))
            return
        }
        val hostNorm = entry.host
        val name = params.deviceName.trim().ifBlank { "android" }.take(64)
        val requestedRole = if (params.role == "owner") "owner" else "guest"

        pairingJob?.cancel()
        pairingJob = null
        pendingPairing = null
        _pairingState.value = PairingState.InFlight
        // Never log secrets: no session id, claim token, code or bearer.
        debugLog.log(
            DebugLog.Tag.PAIR,
            "→ POST /pair/begin",
            "host=$hostNorm:$port dev=$name role=$requestedRole",
        )
        pairingJob = viewModelScope.launch {
            try {
                // Fail closed: drop any previous PC-output grant and stale
                // pairing material before contacting a new host.
                settings.resetPcOutputPermission()
                settings.clearPairingCredentials()
                val nonceB64 = PairingCrypto.b64Url(PairingCrypto.randomNonce16())
                val ephB64 = PairingCrypto.b64Url(PairingCrypto.generateP256SpkiDer())
                val observed = api.pairBegin(
                    host = hostNorm,
                    port = port,
                    deviceName = name,
                    platform = "android",
                    phoneNonceB64 = nonceB64,
                    phoneEphPubB64 = ephB64,
                    role = requestedRole,
                )
                val resp = observed.response
                val claimBytes = PairingCrypto.b64UrlDecodeCanonical(resp.claim_token)
                val hostNonceBytes = PairingCrypto.b64UrlDecodeCanonical(resp.host_nonce)
                val hostEphBytes = PairingCrypto.b64UrlDecodeCanonical(resp.host_eph_pub)
                val valid = PairingCrypto.isSessionId(resp.session_id) &&
                    claimBytes != null && claimBytes.size == 32 &&
                    (resp.role == "guest" || resp.role == "owner") &&
                    hostNonceBytes != null && hostNonceBytes.size == 16 &&
                    hostEphBytes != null && PairingCrypto.isP256SpkiDer(hostEphBytes) &&
                    PairingCrypto.isHex64(resp.host_id)
                if (!valid) throw IllegalStateException("Invalid pairing response")
                if (resp.host_id != observed.pin.hostId) {
                    throw HostIdentityException("Host identity mismatch. Start pairing again.")
                }
                val code = PairingSas.compute(
                    sessionId = resp.session_id,
                    role = resp.role,
                    phoneNonceB64 = nonceB64,
                    hostNonceB64 = resp.host_nonce,
                    phoneEphPubB64 = ephB64,
                    hostEphPubB64 = resp.host_eph_pub,
                    hostSpkiB64 = observed.hostSpkiB64,
                )
                pendingPairing = PendingPairing(
                    host = hostNorm,
                    port = port,
                    deviceName = name,
                    pin = observed.pin,
                    sessionId = resp.session_id,
                    claimToken = resp.claim_token,
                    role = resp.role,
                    code = code,
                    startedAtMs = System.currentTimeMillis(),
                )
                _pairingState.value = PairingState.Codes(code, resp.role)
                debugLog.log(
                    DebugLog.Tag.PAIR,
                    "← POST /pair/begin",
                    "host=$hostNorm:$port role=${resp.role}",
                )
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                failPairing(beginFailure(e))
                // Never log secrets (session id, claim token, code, bearer).
                debugLog.log(DebugLog.Tag.PAIR, "pair begin failed", e.javaClass.simpleName)
            }
        }
    }

    fun confirmPairing() {
        val p = pendingPairing ?: return
        if (_pairingState.value !is PairingState.Codes) return
        _pairingState.value = PairingState.WaitingForHost(p.code, p.role)
        pairingJob = viewModelScope.launch {
            try {
                val deadline = p.startedAtMs + 135_000L
                var approved: PairCompletePollResponse? = null
                var lastPollIssue: String? = null
                while (approved == null) {
                    if (System.currentTimeMillis() >= deadline) {
                        failPairing(PairingState.Failed(
                            appContext.getString(R.string.ui_pair_error_expired), lastPollIssue,
                        ))
                        return@launch
                    }
                    try {
                        val poll = api.pairCompleteSas(
                            host = p.host,
                            port = p.port,
                            pin = p.pin,
                            sessionId = p.sessionId,
                            claimToken = p.claimToken,
                        )
                        when (poll.status) {
                            "pending" -> Unit
                            "approved" -> {
                                if (poll.host_id != p.pin.hostId ||
                                    poll.token.isNullOrBlank() ||
                                    poll.device_id.isNullOrBlank() ||
                                    (poll.role != null && poll.role != p.role)
                                ) {
                                    failPairing(PairingState.Failed(
                                        appContext.getString(R.string.ui_pair_error_invalid)
                                    ))
                                    return@launch
                                }
                                approved = poll
                            }
                            else -> {
                                failPairing(PairingState.Failed(
                                    appContext.getString(R.string.ui_pair_error_invalid)
                                ))
                                return@launch
                            }
                        }
                    } catch (e: CancellationException) {
                        throw e
                    } catch (e: HostIdentityException) {
                        failPairing(identityFailure(e))
                        debugLog.log(DebugLog.Tag.PAIR, "pair poll identity failed", e.javaClass.simpleName)
                        return@launch
                    } catch (e: SrsApi.HttpException) {
                        if (e.code in 500..599) {
                            lastPollIssue = e.detailMessage ?: "HTTP ${e.code}"
                        } else {
                            failPairing(pollHttpFailure(e))
                            debugLog.log(
                                DebugLog.Tag.PAIR,
                                "pair poll failed",
                                "HTTP ${e.code}",
                            )
                            return@launch
                        }
                    } catch (e: IOException) {
                        // Transient transport failure: retry until the deadline.
                        lastPollIssue = e.message ?: e.javaClass.simpleName
                    } catch (e: Exception) {
                        failPairing(PairingState.Failed(
                            appContext.getString(R.string.ui_pair_error_generic), e.message,
                        ))
                        return@launch
                    }
                    if (approved == null) delay(1_000L)
                }

                val approvedResp = approved ?: return@launch
                val token = approvedResp.token!!
                var me: PairMeResponse? = null
                var lastMeIssue: String? = null
                while (me == null) {
                    if (System.currentTimeMillis() >= deadline) {
                        failPairing(PairingState.Failed(
                            appContext.getString(R.string.ui_pair_error_expired), lastMeIssue,
                        ))
                        return@launch
                    }
                    try {
                        val candidate = api.pairMe(token, p.host, p.port, p.pin)
                        if (candidate.role != p.role) {
                            failPairing(PairingState.Failed(
                                appContext.getString(R.string.ui_pair_error_invalid)
                            ))
                            return@launch
                        }
                        me = PairingApproval.validate(approvedResp, candidate, p.pin)
                    } catch (e: CancellationException) {
                        throw e
                    } catch (e: HostIdentityException) {
                        failPairing(identityFailure(e))
                        debugLog.log(DebugLog.Tag.PAIR, "pair me identity failed", e.javaClass.simpleName)
                        return@launch
                    } catch (e: SrsApi.HttpException) {
                        if (e.code in 500..599) {
                            lastMeIssue = e.detailMessage ?: "HTTP ${e.code}"
                        } else {
                            val detail = (e.detailMessage ?: e.body).take(160)
                                .takeIf { it.isNotBlank() }
                            val message = if (e.code == 401 || e.code == 403) {
                                appContext.getString(R.string.ui_pair_error_me)
                            } else {
                                appContext.getString(R.string.ui_pair_error_http_status, e.code)
                            }
                            failPairing(PairingState.Failed(message, detail))
                            debugLog.log(DebugLog.Tag.PAIR, "pair me failed", "HTTP ${e.code}")
                            return@launch
                        }
                    } catch (e: IOException) {
                        lastMeIssue = e.message ?: e.javaClass.simpleName
                    } catch (e: IllegalStateException) {
                        failPairing(PairingState.Failed(
                            appContext.getString(R.string.ui_pair_error_me), e.message,
                        ))
                        return@launch
                    } catch (e: Exception) {
                        failPairing(PairingState.Failed(
                            appContext.getString(R.string.ui_pair_error_generic), e.message,
                        ))
                        return@launch
                    }
                    if (me == null) delay(1_000L)
                }

                val meResp = me ?: return@launch
                if (meResp.role != p.role) {
                    failPairing(PairingState.Failed(
                        appContext.getString(R.string.ui_pair_error_invalid)
                    ))
                    return@launch
                }
                ensureActive()
                try {
                    // Fail-closed persist order under the pairing mutex: reset
                    // the remembered PC grant first, persist host/role, then
                    // the token and pin last.
                    settings.savePairing(
                        host = p.host,
                        port = p.port,
                        deviceName = meResp.name.ifBlank { p.deviceName },
                        deviceId = meResp.device_id,
                        role = meResp.role,
                        scopes = meResp.scopes,
                        token = token,
                        pin = p.pin,
                    )
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    failPairing(PairingState.Failed(
                        appContext.getString(R.string.ui_pair_error_generic), e.message,
                    ))
                    debugLog.log(DebugLog.Tag.PAIR, "pair save failed", e.javaClass.simpleName)
                    return@launch
                }
                if (!settings.isPairedNow()) {
                    failPairing(PairingState.Failed(
                        appContext.getString(R.string.ui_pair_error_generic)
                    ))
                    debugLog.log(DebugLog.Tag.PAIR, "pair save not persisted", "isPaired=false")
                    return@launch
                }
                pendingPairing = null
                _pairingState.value = PairingState.Done(
                    meResp.name.ifBlank { p.deviceName },
                    meResp.role,
                    meResp.scopes,
                )
                debugLog.log(
                    DebugLog.Tag.PAIR,
                    "← paired",
                    "role=${meResp.role} scopes=${meResp.scopes.joinToString(",")}",
                )
            } catch (e: CancellationException) {
                throw e
            }
        }
    }

    fun cancelPairing() {
        pairingJob?.cancel()
        pairingJob = null
        pendingPairing = null
        _pairingState.value = PairingState.Idle
    }

    fun unpair() {
        pairingJob?.cancel()
        pairingJob = null
        pendingPairing = null
        _pairingState.value = PairingState.Idle
        // Fail-closed order: clear the old pairing's remembered PC grant first,
        // then all pairing credentials (token, pairing id, pinned pin). Each
        // step runs in its own runCatching so a DataStore error in the grant
        // reset never prevents credential clearing.
        viewModelScope.launch {
            runCatching { settings.resetPcOutputPermission() }
            runCatching { settings.clearPairingCredentials() }.onFailure {
                _pairingState.value = PairingState.Failed(
                    appContext.getString(R.string.ui_pair_error_generic),
                    it.message,
                )
            }
        }
    }

    fun clearPairState() { _pairingState.value = PairingState.Idle }

    // --- Live settings ----------------------------------------------------
    val streaming: StateFlow<Boolean> = settings.streaming.stateIn(
        viewModelScope, SharingStarted.Eagerly, false
    )
    fun setStreaming(value: Boolean) = viewModelScope.launch { settings.setStreaming(value) }

    fun setSendingLogs(value: Boolean) = viewModelScope.launch { settings.setSendingLogs(value) }
    fun setSendingQuality(value: Boolean) = viewModelScope.launch { settings.setSendingQuality(value) }

    val history: StateFlow<List<TranscriptEntry>> =
        transcripts.entries.stateIn(viewModelScope, SharingStarted.Lazily, emptyList())
    val historyLoaded: StateFlow<Boolean> =
        transcripts.loaded.stateIn(viewModelScope, SharingStarted.Eagerly, false)

    // --- Notes ------------------------------------------------------------
    val notes: StateFlow<List<NoteEntry>> =
        notesStore.notes.stateIn(viewModelScope, SharingStarted.Lazily, emptyList())
    val notesLoaded: StateFlow<Boolean> =
        notesStore.loaded.stateIn(viewModelScope, SharingStarted.Eagerly, false)

    fun addNote(text: String, title: String = "") = viewModelScope.launch {
        runCatching { notesStore.add(text, title) }
            .onFailure { debugLog.logError("Note add failed", it) }
    }
    fun updateNote(id: Long, text: String, title: String = "") = viewModelScope.launch {
        runCatching { notesStore.update(id, text, title) }
            .onFailure { debugLog.logError("Note update failed", it) }
    }
    private val _notesMessage = MutableStateFlow<String?>(null)

    /** Transient status line for the Notes screen Snackbar; cleared after showing. */
    val notesMessage: StateFlow<String?> = _notesMessage.asStateFlow()
    fun clearNotesMessage() { _notesMessage.value = null }

    /** Single-note delete: keeps the old silent success behavior. */
    fun deleteNote(id: Long) = deleteNotesInternal(setOf(id), batch = false)

    /** Multi-select delete with success/partial/failure feedback. */
    fun deleteNotes(ids: Set<Long>) = deleteNotesInternal(ids, batch = true)

    private fun deleteNotesInternal(ids: Set<Long>, batch: Boolean) {
        if (ids.isEmpty()) return
        viewModelScope.launch {
            var total = 0
            try {
                withContext(Dispatchers.IO) {
                    val selected = notesStore.notes.first().filter { it.id in ids }
                    total = selected.size
                    if (total == 0) return@withContext
                    val app = SrsApplication.instance
                    val callIds = selected.mapNotNull { it.callGroupId }.distinct()
                    cancelCallTranscriptionIf(callIds.toSet())
                    if (callIds.isNotEmpty()) {
                        // Tombstone + clean call data (which also deletes the
                        // call note) BEFORE anything else, on IO. If the call is
                        // still recording, abort it first so it cannot keep
                        // uploading dead segments.
                        val m = app.meeting
                        if (m.isCallRecording && m.meetingId != null && m.meetingId in callIds &&
                            (m.isActive || m.status.value is MeetingRecorder.Status.Finishing)
                        ) {
                            runCatching { m.abort() }
                                .onFailure { debugLog.logError("Active call abort failed", it) }
                        }
                    }
                    for (callId in callIds) {
                        val callNotes = selected.filter { it.callGroupId == callId }
                        val cleanup = runCatching { app.callSessions.deleteCallCompletely(callId) }
                        if (cleanup.isFailure) {
                            debugLog.logError("Call cleanup failed", cleanup.exceptionOrNull())
                            // Fallback: still try deleting the affected notes
                            // individually; the remaining check reports what
                            // actually survived.
                            callNotes.forEach { note ->
                                runCatching { notesStore.delete(note.id) }
                                    .onFailure { debugLog.logError("Note delete failed", it) }
                            }
                        }
                    }
                    selected.filter { it.callGroupId == null }.forEach { note ->
                        runCatching { notesStore.delete(note.id) }
                            .onFailure { debugLog.logError("Note delete failed", it) }
                    }
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                debugLog.logError("Notes delete failed", e)
            }
            if (total == 0) return@launch
            val remaining = runCatching { notesStore.notes.first().count { it.id in ids } }
                .getOrElse { total }
            val deleted = (total - remaining).coerceAtLeast(0)
            if (!batch) {
                if (remaining > 0) {
                    _notesMessage.value = appContext.getString(R.string.notes_delete_failed)
                }
                return@launch
            }
            _notesMessage.value = when {
                remaining == 0 -> appContext.getString(R.string.notes_deleted_count, total)
                deleted == 0 -> appContext.getString(R.string.notes_delete_failed)
                else -> appContext.getString(R.string.notes_delete_partial, deleted, total)
            }
        }
    }
    fun clearNotes() = viewModelScope.launch {
        val app = SrsApplication.instance
        withContext(Dispatchers.IO) {
            val callIds = notes.value.mapNotNull { it.callGroupId }
                .plus(runCatching { pending.callGroupIds() }.getOrDefault(emptyList()))
                .distinct()
            cancelCallTranscriptionIf(callIds.toSet())
            val m = app.meeting
            if (m.isCallRecording && m.meetingId != null && m.meetingId in callIds &&
                (m.isActive || m.status.value is MeetingRecorder.Status.Finishing)
            ) {
                runCatching { m.abort() }
                    .onFailure { debugLog.logError("Active call abort failed", it) }
            }
            // Calls first: tombstone + delete call notes/audio/meta/pending,
            // then clear the remaining ordinary notes. A crash between the two
            // steps can never resurrect a call note.
            if (callIds.isNotEmpty()) {
                runCatching { app.callSessions.deleteAllCallData(callIds) }
                    .onFailure { debugLog.logError("Call cleanup failed", it) }
            }
            runCatching { notesStore.clearAll() }
                .onFailure { debugLog.logError("Notes clear failed", it) }
        }
    }

    /** Snapshot for the share, export and email actions. */
    fun notesMarkdown(): String = notesStore.exportText()

    // --- Manual call transcription from retained audio ---------------------
    private val _callTranscribing = MutableStateFlow<String?>(null)
    val callTranscribing: StateFlow<String?> = _callTranscribing.asStateFlow()
    private val _callTranscribeMessage = MutableStateFlow<String?>(null)
    val callTranscribeMessage: StateFlow<String?> = _callTranscribeMessage.asStateFlow()
    fun clearCallTranscribeMessage() { _callTranscribeMessage.value = null }

    private var callTranscribeJob: Job? = null

    /**
     * Cancel an in-flight manual call transcription if its call is being
     * deleted/cleared, so it cannot recreate the note afterwards.
     */
    private fun cancelCallTranscriptionIf(callIds: Set<String>) {
        val active = _callTranscribing.value ?: return
        if (active in callIds) {
            callTranscribeJob?.cancel()
            callTranscribeJob = null
            _callTranscribing.value = null
            _callTranscribeMessage.value = null
        }
    }

    /**
     * Transcribe a call note's retained OGG/Opus segments on the host and put
     * the text into the call note (Calls tab, never typed/pasted on the PC).
     * Used by the Transcribe button when a call has audio but no transcript.
     */
    fun transcribeCallAudio(note: NoteEntry) {
        val callId = note.callGroupId ?: return
        if (_callTranscribing.value != null) return
        if (note.callAudio.isEmpty()) {
            _callTranscribeMessage.value = appContext.getString(R.string.call_transcribe_no_audio)
            return
        }
        _callTranscribing.value = callId
        _callTranscribeMessage.value = null
        callTranscribeJob = viewModelScope.launch {
            val app = SrsApplication.instance
            try {
                val files = withContext(Dispatchers.IO) {
                    CallAudioStore(appContext.filesDir).existing(*note.callAudio.toTypedArray())
                }
                if (files.isEmpty()) {
                    _callTranscribeMessage.value = appContext.getString(R.string.call_transcribe_no_audio)
                    _callTranscribing.value = null
                    return@launch
                }
                val target = jobTarget().copy(destination = "phone")
                val tok = settings.loadToken()
                if (tok.isBlank() || target.host.isBlank()) {
                    _callTranscribeMessage.value = appContext.getString(R.string.ime_pair_to_continue)
                    _callTranscribing.value = null
                    return@launch
                }
                val parts = ArrayList<String>()
                var lastError: String? = null
                try {
                    for (file in files) {
                        val requestId = UUID.randomUUID().toString()
                        val response = api.transcribeFile(
                            token = tok,
                            host = target.host,
                            port = target.port,
                            audio = file,
                            outputDestination = "phone",
                            textFilters = target.textFilters,
                            requestId = requestId,
                            mediaType = "audio/ogg",
                        )
                        val text = TranscriptText.clean(response.text, target.textFilters)
                        if (text.isNotBlank()) parts.add(text)
                    }
                } catch (e: CancellationException) {
                    _callTranscribing.value = null
                    throw e
                } catch (e: Exception) {
                    lastError = e.message ?: e.javaClass.simpleName
                    debugLog.logError("call manual transcription failed", e)
                }
                if (parts.isNotEmpty()) {
                    withContext(Dispatchers.IO) {
                        runCatching { app.callSessions.appendManualCallTranscript(callId, parts.joinToString("\n")) }
                            .onFailure { debugLog.logError("call note update failed", it) }
                    }
                    _callTranscribeMessage.value = appContext.getString(R.string.call_transcribe_done)
                } else if (lastError != null) {
                    _callTranscribeMessage.value = appContext.getString(R.string.call_transcribe_failed, lastError)
                } else {
                    _callTranscribeMessage.value = appContext.getString(R.string.call_transcribe_no_speech)
                }
                _callTranscribing.value = null
            } finally {
                // Only clear our own handle; a cancelled job may overlap a new one.
                if (callTranscribeJob === coroutineContext[Job]) callTranscribeJob = null
            }
        }
    }

    val language: StateFlow<String> = settings.language
    fun setLanguage(value: String) = viewModelScope.launch { settings.setLanguage(value) }

    val chunkMillis: StateFlow<Int> = settings.chunkMillis
    fun setChunkMillis(value: Int) = viewModelScope.launch { settings.setChunkMillis(value) }

    // --- Voice keyboard (IME v3) ------------------------------------------
    val keyboardHeightFraction: StateFlow<Float> = settings.keyboardHeightFraction.stateIn(
        viewModelScope, SharingStarted.Lazily, 0.32f
    )
    fun setKeyboardHeightFraction(value: Float) =
        viewModelScope.launch { settings.setKeyboardHeightFraction(value) }

    val compactKeyboard: StateFlow<Boolean> = settings.compactKeyboard.stateIn(
        viewModelScope, SharingStarted.Lazily, false
    )
    fun setCompactKeyboard(value: Boolean) =
        viewModelScope.launch { settings.setCompactKeyboard(value) }

    val metadataRetentionDays: StateFlow<Int> = settings.metadataRetentionDays

    /**
     * The app UI language ("system", "en", "de", "ru", "uk"). This is the
     * language of the screens and the keyboard, NOT the language the host
     * transcribes in (see [language]).
     */
    val uiLanguage: StateFlow<String> = settings.uiLanguage

    /**
     * Switch the app language. The caller recreates the Activity on Android
     * versions without a per-app language API.
     */
    fun setUiLanguage(tag: String) = settings.setUiLanguage(tag)

    /** Length of one meeting segment in milliseconds. */
    val meetingSegmentMillis: StateFlow<Int> = settings.meetingSegmentMillis

    fun setMeetingSegmentMillis(millis: Int) =
        viewModelScope.launch { settings.setMeetingSegmentMillis(millis) }

    /** Record phone and VoIP calls automatically (opt-in). */
    val recordCalls: StateFlow<Boolean> = settings.recordCalls

    fun setRecordCalls(value: Boolean) =
        viewModelScope.launch { settings.setRecordCalls(value) }

    /** Pause playing media while a recording captures (default on). */
    val pauseMediaOnRecord: StateFlow<Boolean> = settings.pauseMediaOnRecord.stateIn(
        viewModelScope, SharingStarted.Lazily, true
    )

    fun setPauseMediaOnRecord(value: Boolean) =
        viewModelScope.launch { settings.setPauseMediaOnRecord(value) }

    /** Retained call audio retention (days, 0 = never) and storage cap (MB, 0 = unlimited). */
    val callAudioRetentionDays: StateFlow<Int> = settings.callAudioRetentionDays.stateIn(
        viewModelScope, SharingStarted.Lazily, 30
    )
    val callAudioMaxMb: StateFlow<Int> = settings.callAudioMaxMb.stateIn(
        viewModelScope, SharingStarted.Lazily, 1024
    )

    suspend fun updateCallAudioRetentionDays(days: Int) {
        settings.setCallAudioRetentionDays(days)
        withContext(Dispatchers.IO) {
            runCatching { SrsApplication.instance.callSessions.pruneCallAudioNow() }
                .onFailure { debugLog.logError("Call audio pruning failed", it) }
        }
    }

    suspend fun updateCallAudioMaxMb(mb: Int) {
        settings.setCallAudioMaxMb(mb)
        withContext(Dispatchers.IO) {
            runCatching { SrsApplication.instance.callSessions.pruneCallAudioNow() }
                .onFailure { debugLog.logError("Call audio pruning failed", it) }
        }
    }

    suspend fun clearCallAudioNow() {
        withContext(Dispatchers.IO) {
            runCatching { SrsApplication.instance.callSessions.deleteAllCallAudio() }
                .onFailure { debugLog.logError("Call audio clear failed", it) }
        }
    }

    /** Opt-in floating microphone circle over other apps. */
    val floatingBubble: StateFlow<Boolean> = settings.floatingBubble.stateIn(
        viewModelScope, SharingStarted.Lazily, false
    )

    fun setFloatingBubble(value: Boolean) =
        viewModelScope.launch { settings.setFloatingBubble(value) }

    // --- Copies into public Documents/VoxNote (opt-in) ---------------------
    sealed interface ExternalCopyStatus {
        data object Idle : ExternalCopyStatus
        data class Copying(val done: Int, val total: Int) : ExternalCopyStatus
        data class Done(val copied: Int, val total: Int, val atMs: Long) : ExternalCopyStatus
        data class Error(val message: String) : ExternalCopyStatus
    }

    /** Opt-in: also keep text copies in Documents/VoxNote (survive uninstall). */
    val externalCopies: StateFlow<Boolean> = settings.externalCopies

    private val _externalCopyStatus = MutableStateFlow<ExternalCopyStatus>(ExternalCopyStatus.Idle)
    val externalCopyStatus: StateFlow<ExternalCopyStatus> = _externalCopyStatus.asStateFlow()

    private var externalCopyJob: Job? = null

    /**
     * Turning on also copies everything already stored once. Turning off
     * stops further writes but leaves existing copies in Documents/VoxNote.
     */
    fun setExternalCopies(enabled: Boolean) = viewModelScope.launch {
        try {
            settings.setExternalCopies(enabled)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            _externalCopyStatus.value = ExternalCopyStatus.Error(e.message ?: e.javaClass.simpleName)
            return@launch
        }
        externalCopyJob?.cancel()
        externalCopyJob = null
        if (enabled) {
            startExternalCopy()
        } else {
            _externalCopyStatus.value = ExternalCopyStatus.Idle
        }
    }

    /** "Copy everything now": upserts every transcript, note and call note. */
    fun copyEverythingNow() {
        if (externalCopyJob?.isActive == true) return
        if (!settings.externalCopies.value) return
        startExternalCopy()
    }

    private fun startExternalCopy() {
        externalCopyJob = viewModelScope.launch {
            val mirror = SrsApplication.instance.externalCopies
            if (!settings.externalCopies.value) {
                _externalCopyStatus.value = ExternalCopyStatus.Idle
                return@launch
            }
            _externalCopyStatus.value = ExternalCopyStatus.Copying(0, 0)
            try {
                val (copied, total) = withContext(Dispatchers.IO) {
                    mirror.copyAll(
                        itemsProvider = { collectExternalCopyItems() },
                        onProgress = { done, total ->
                            // Turning copies off mid-run must not leave a
                            // "Copying" status behind.
                            if (settings.externalCopies.value) {
                                _externalCopyStatus.value =
                                    ExternalCopyStatus.Copying(done.coerceAtMost(total), total)
                            }
                        },
                    )
                }
                _externalCopyStatus.value = if (!settings.externalCopies.value) {
                    ExternalCopyStatus.Idle
                } else {
                    ExternalCopyStatus.Done(
                        copied = copied,
                        total = total,
                        atMs = System.currentTimeMillis(),
                    )
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _externalCopyStatus.value = if (!settings.externalCopies.value) {
                    ExternalCopyStatus.Idle
                } else {
                    ExternalCopyStatus.Error(e.message ?: e.javaClass.simpleName)
                }
            }
        }
    }

    private suspend fun collectExternalCopyItems(): List<CopyItem> {
        // Wait (bounded) for both stores to finish their initial load so a
        // "Copy everything now" right after cold start does not snapshot an
        // empty list. Called from the copy consumer's provider on IO.
        val t0 = System.nanoTime()
        while (!transcripts.loaded.value || !notesStore.loaded.value) {
            if (System.nanoTime() - t0 > 5_000_000_000L) break
            delay(25)
        }
        val zone = ZoneId.systemDefault()
        val transcriptsNow = runCatching { transcripts.entries.first() }.getOrDefault(emptyList())
        val notesNow = runCatching { notesStore.notes.first() }.getOrDefault(emptyList())
        return transcriptsNow.map { ExternalCopyText.transcriptItem(it, zone) } +
            notesNow.map { ExternalCopyText.noteItem(it, zone) }
    }

    /**
     * Persist the retention window and prune immediately. Transcripts and
     * pending audio are never touched by pruning.
     */
    fun setMetadataRetentionDays(days: Int) = viewModelScope.launch {
        settings.setMetadataRetentionDays(days)
        if (days > 0) {
            val cutoff = System.currentTimeMillis() - days * 86_400_000L
            withContext(Dispatchers.IO) {
                try {
                    pending.pruneCompleted(cutoff)
                } catch (e: CancellationException) {
                    throw e
                } catch (_: Exception) {
                }
                try {
                    transcripts.pruneReceipts(cutoff)
                } catch (e: CancellationException) {
                    throw e
                } catch (_: Exception) {
                }
            }
            refreshPending()
        }
    }

    val autoStart: StateFlow<Boolean> = settings.autoStart.stateIn(
        viewModelScope, SharingStarted.Lazily, true
    )
    fun setAutoStart(value: Boolean) = viewModelScope.launch { settings.setAutoStart(value) }

    val livePreview: StateFlow<Boolean> = settings.livePreview.stateIn(
        viewModelScope, SharingStarted.Lazily, true
    )
    fun setLivePreview(value: Boolean) = viewModelScope.launch { settings.setLivePreview(value) }

    val fillerCleanup: StateFlow<Boolean> = settings.fillerCleanup.stateIn(
        viewModelScope, SharingStarted.Lazily, true
    )
    fun setFillerCleanup(value: Boolean) = viewModelScope.launch { settings.setFillerCleanup(value) }

    val isPaired: StateFlow<Boolean> = settings.isPaired.stateIn(
        viewModelScope, SharingStarted.Lazily, false
    )
    val host: StateFlow<String> = settings.host
    val port: StateFlow<Int> = settings.port
    val deviceName: StateFlow<String> = settings.deviceName
    val outputDestination: StateFlow<String> = settings.outputDestination.stateIn(
        viewModelScope, SharingStarted.Lazily, "phone"
    )
    fun setOutputDestination(value: String) = viewModelScope.launch { settings.setOutputDestination(value) }

    val ignoredCallApps: StateFlow<Set<String>> = settings.ignoredCallApps.stateIn(
        viewModelScope, SharingStarted.Lazily, emptySet()
    )
    fun ignoreCallApp(pkg: String) = viewModelScope.launch { settings.ignoreCallApp(pkg) }
    fun unignoreCallApp(pkg: String) = viewModelScope.launch { settings.unignoreCallApp(pkg) }
    fun clearIgnoredCallApps() = viewModelScope.launch { settings.clearIgnoredCallApps() }

    /** Persistent excluded-caller list and the count of unreadable stored entries. */
    val excludedCallers: StateFlow<List<ExcludedCaller>> = settings.excludedCallersState
        .map { it.entries }
        .stateIn(viewModelScope, SharingStarted.Eagerly, emptyList())
    val excludedCallerParseErrors: StateFlow<Int> = settings.excludedCallersState
        .map { it.invalidCount }
        .stateIn(viewModelScope, SharingStarted.Eagerly, 0)
    fun excludeCaller(entry: ExcludedCaller) = viewModelScope.launch { settings.addExcludedCaller(entry) }
    fun unexcludeCaller(entry: ExcludedCaller) = viewModelScope.launch { settings.removeExcludedCaller(entry) }
    fun clearExcludedCallers() = viewModelScope.launch { settings.clearExcludedCallers() }

    /** Build the exclusion entry for a past call from its stored metadata. */
    suspend fun excludedCallerForCall(callGroupId: String?, callWith: String?): ExcludedCaller? {
        val meta = if (callGroupId.isNullOrBlank()) {
            null
        } else {
            withContext(Dispatchers.IO) {
                runCatching { SrsApplication.instance.callMeta.load(callGroupId) }.getOrNull()
            }
        }
        return CallerExclusions.entryForCall(meta?.number, meta?.withName ?: callWith, callWith)
    }

    // --- History mutations ------------------------------------------------
    fun deleteEntry(id: Long) = viewModelScope.launch {
        try { withContext(Dispatchers.IO) { transcripts.delete(id) } }
        catch (e: Exception) {
            if (e is CancellationException) throw e
            _pendingMessage.value = "Could not delete History entry: ${e.message}"
        }
    }
    fun deleteEntries(ids: Set<Long>) {
        if (ids.isEmpty()) return
        viewModelScope.launch {
            try { withContext(Dispatchers.IO) { transcripts.deleteMany(ids) } }
            catch (e: Exception) {
                if (e is CancellationException) throw e
                _pendingMessage.value = "Could not delete History entries: ${e.message}"
            }
        }
    }
    fun persistTranscript(text: String, lang: String, dev: String) =
        viewModelScope.launch { transcripts.append(text, lang, dev, source = "recording") }
    fun clearHistory() = viewModelScope.launch {
        try { withContext(Dispatchers.IO) { transcripts.clearAll() } }
        catch (e: Exception) {
            if (e is CancellationException) throw e
            _pendingMessage.value = "Could not clear History: ${e.message}"
        }
    }
    fun setHostPortDevice(h: String, p: Int, d: String) {
        val entry = HostUrl.parseEntry(h) ?: return
        val effective = entry.port ?: p
        if (effective !in 1..65535) return
        viewModelScope.launch {
            settings.setHost(entry.host)
            settings.setPort(effective)
            settings.setDeviceName(d)
        }
    }

    // --- Audio-file transcription ------------------------------------------
    /**
     * State of a user-picked audio file being transcribed on the host. The
     * file is copied to durable storage (SAF grants are short-lived). Failed
     * imports use exactly the same identity and recovery path as dictations.
     */
    sealed interface FileJob {
        data object Idle : FileJob
        data class Working(val name: String) : FileJob
        data class Done(val name: String, val text: String) : FileJob
        data class Empty(val name: String) : FileJob
        data class Failed(val name: String, val message: String) : FileJob
        data class Saved(val name: String, val message: String) : FileJob
    }

    private val _fileJob = MutableStateFlow<FileJob>(FileJob.Idle)
    val fileJob: StateFlow<FileJob> = _fileJob.asStateFlow()

    fun clearFileJob() { _fileJob.value = FileJob.Idle }

    private fun target(): JobTarget = jobTarget()

    /** Job target for a recording started now (PC only while allowed). */
    fun jobTarget(): JobTarget = settings.jobTarget(
        (health.status.value as? HealthMonitor.Status.Ok)?.addresses.orEmpty(),
        health.status.value,
    )

    private suspend fun process(item: PendingItem, manual: Boolean = false): PendingStore.Outcome = try {
        pending.process(item, api, token, target(), allowHostOutput = hostOutputNow(), manual = manual, persist = { job, text ->
            SrsApplication.instance.persistJobTranscript(job, text)
        })
    } catch (e: CancellationException) {
        throw e
    } catch (e: Exception) {
        PendingStore.Outcome.Retained("Could not prepare retry - audio retained: ${e.message}")
    }

    /** Pick result handler: publish audio + immutable scope before any POST. */
    fun transcribePickedFile(uri: Uri) {
        if (_fileJob.value is FileJob.Working) return
        _fileJob.value = FileJob.Working("Selected audio")
        val scope = try { target() } catch (e: Exception) {
            _fileJob.value = FileJob.Failed("Selected audio", "Could not read pairing; source retained")
            return
        }
        viewModelScope.launch {
            val name = withContext(Dispatchers.IO) { queryDisplayName(uri) }
            _fileJob.value = FileJob.Working(name)
            val item = try {
                withContext(Dispatchers.IO) {
                    // The container decides how the host decodes the upload.
                    // SAF names often have no extension, so the MIME type is
                    // the fallback (video/mp4 -> mp4, video/x-matroska -> mkv).
                    val extension = AudioFormats.extensionFor(name, queryMimeType(uri))
                    val input = appContext.contentResolver.openInputStream(uri)
                        ?: throw IOException("Could not open the selected file")
                    input.use { pending.importAudio(it, name, scope, extension) }
                }
            } catch (e: CancellationException) { throw e
            } catch (e: Exception) {
                _fileJob.value = FileJob.Failed(name, e.message ?: "Could not save audio; source retained")
                return@launch
            }
            when (val outcome = withContext(Dispatchers.IO) { process(item) }) {
                is PendingStore.Outcome.Completed -> _fileJob.value = if (outcome.response.text.isBlank())
                    FileJob.Empty(name) else FileJob.Done(name, outcome.response.text)
                is PendingStore.Outcome.Retained -> _fileJob.value = FileJob.Saved(name, outcome.message)
                PendingStore.Outcome.Busy -> _fileJob.value = FileJob.Saved(name, "Saved - another audio job is processing")
                PendingStore.Outcome.AlreadyCompleted -> _fileJob.value = FileJob.Saved(name, "Already saved to History")
                PendingStore.Outcome.HostNotAllowed -> _fileJob.value = FileJob.Saved(name, PendingStore.Outcome.HostNotAllowed.message)
            }
            refreshPending()
        }
    }

    /** SAF display name, falling back to the URI's last path segment. */
    private fun queryDisplayName(uri: Uri): String {
        var name = uri.lastPathSegment?.substringAfterLast('/') ?: "media"
        runCatching {
            appContext.contentResolver.query(
                uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null,
            )?.use { c ->
                if (c.moveToFirst()) {
                    val idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    if (idx >= 0) {
                        c.getString(idx)?.takeIf { it.isNotBlank() }?.let { name = it }
                    }
                }
            }
        }
        return name
    }

    /** Provider MIME type, used when the display name has no extension. */
    private fun queryMimeType(uri: Uri): String? =
        runCatching { appContext.contentResolver.getType(uri) }.getOrNull()

    // --- Microphone self-test ---------------------------------------------
    /**
     * Result of a local 3 s capture test. It never touches the host or history:
     * it only answers "does this app/device receive microphone audio at all,
     * right now?" Use it before a call, then during a call, to distinguish a
     * device/mic problem from Android's call concurrency policy.
     */
    sealed interface MicTest {
        data object Idle : MicTest
        data object Running : MicTest
        data class Done(
            val peak: Int,
            val source: String,
            val inCall: Boolean,
            val callExemptionEnabled: Boolean,
        ) : MicTest
        data class Failed(val message: String) : MicTest
    }

    private val _micTest = MutableStateFlow<MicTest>(MicTest.Idle)
    val micTest: StateFlow<MicTest> = _micTest.asStateFlow()

    fun runMicTest() {
        if (_micTest.value == MicTest.Running) return
        if (recorder.isActive()) {
            _micTest.value = MicTest.Failed("A recording is already active")
            return
        }
        _micTest.value = MicTest.Running
        viewModelScope.launch(Dispatchers.IO) {
            val file = File(appContext.cacheDir, "mic_selftest.ogg")
            val focus = SrsApplication.instance.mediaFocus
            val focusOwner = "mic_test"
            try {
                val am = appContext.getSystemService(android.media.AudioManager::class.java)
                val inCall = AudioSourceSelector.isCallMode(
                    am?.mode ?: android.media.AudioManager.MODE_NORMAL
                )
                recorder.start(file)
                focus.acquire(focusOwner)
                var peak = 0
                val until = System.currentTimeMillis() + 3_000L
                while (System.currentTimeMillis() < until) {
                    peak = maxOf(peak, recorder.maxAmplitude())
                    delay(100L)
                }
                val source = recorder.captureSource()
                recorder.stop()
                focus.release(focusOwner)
                val bytes = file.length()
                runCatching { file.delete() }
                val exemption = CallMicAccess.isEnabled(appContext)
                _micTest.value = MicTest.Done(peak, source, inCall, exemption)
                debugLog.log(
                    DebugLog.Tag.RECORDER,
                    "mic self-test",
                    "peak_amplitude=$peak source=$source in_call=$inCall " +
                        "call_exemption=$exemption bytes=$bytes",
                )
            } catch (e: CancellationException) {
                recorder.stopQuiet()
                focus.release(focusOwner)
                runCatching { file.delete() }
                throw e
            } catch (e: Exception) {
                recorder.stopQuiet()
                focus.release(focusOwner)
                runCatching { file.delete() }
                _micTest.value = MicTest.Failed(e.message ?: "Microphone test failed")
                debugLog.logError("mic self-test failed", e)
            }
        }
    }

    fun clearMicTest() { _micTest.value = MicTest.Idle }

    // --- Pending recordings (failed uploads) ------------------------------
    private val _pendingItems = MutableStateFlow<List<PendingItem>>(emptyList())
    val pendingItems: StateFlow<List<PendingItem>> = _pendingItems.asStateFlow()

    private val _pendingMessage = MutableStateFlow<String?>(null)

    /** Transient status line for the History Snackbar; cleared after showing. */
    val pendingMessage: StateFlow<String?> = _pendingMessage.asStateFlow()

    fun clearPendingMessage() { _pendingMessage.value = null }

    /** Re-read the parked recordings from disk (oldest first). */
    fun refreshPending() {
        viewModelScope.launch(Dispatchers.IO) { refreshPendingFromDisk() }
    }

    private fun refreshPendingFromDisk() {
        try {
            pending.migrateIfNeeded(target())
            _pendingItems.value = pending.list()
        } catch (e: Exception) {
            _pendingMessage.value = "Could not read saved audio - files retained: ${e.message}"
        }
    }

    /**
     * Upload one parked recording now. Serialized against the pipeline's
     * automatic flush and the periodic loop via [PendingStore.sweepLock] so the
     * same file can never be committed twice. The lock is always released.
     */
    fun retryPending(item: PendingItem) {
        viewModelScope.launch {
            _pendingMessage.value = when (val outcome = withContext(Dispatchers.IO) { process(item, manual = true) }) {
                is PendingStore.Outcome.Completed -> if (outcome.response.text.isBlank())
                    "No speech detected - audio job completed" else "Transcribed and saved to History"
                is PendingStore.Outcome.Retained -> outcome.message
                PendingStore.Outcome.Busy -> "Another audio job is processing - try again later"
                PendingStore.Outcome.AlreadyCompleted -> "Already saved to History"
                PendingStore.Outcome.HostNotAllowed -> PendingStore.Outcome.HostNotAllowed.message
            }
            refreshPending()
        }
    }

    /**
     * Retry parked recordings toward a destination the user picked: "host"
     * (paste on the PC, only when allowed), "phone" (transcript stays on the
     * phone) or "notes" (saved as a note). Call recordings always go to Notes.
     */
    fun retryPendingTo(items: List<PendingItem>, destination: String) {
        if (items.isEmpty()) return
        viewModelScope.launch {
            val normalized = when (destination) {
                "host" -> "host"
                "notes" -> "notes"
                else -> "phone"
            }
            val hasNonCall = items.any { it.job.source != PendingStore.SOURCE_CALL }
            if (normalized == "host" && hasNonCall && !hostOutputNow()) {
                _pendingMessage.value = "The host has not allowed remote typing for this device"
                return@launch
            }
            var saved = 0
            var lastMessage: String? = null
            for (item in items) {
                // Calls are always notes, never PC or editor.
                val dest = if (item.job.source == PendingStore.SOURCE_CALL) "notes" else normalized
                val retargeted = withContext(Dispatchers.IO) { pending.retarget(item.requestId, dest) }
                if (!retargeted) {
                    lastMessage = "Could not switch this recording's destination"
                    continue
                }
                when (val outcome = withContext(Dispatchers.IO) { process(item, manual = true) }) {
                    is PendingStore.Outcome.Completed -> {
                        if (outcome.response.text.isBlank()) {
                            lastMessage = "No speech detected - audio job completed"
                        } else {
                            saved++
                        }
                    }
                    is PendingStore.Outcome.Retained -> lastMessage = outcome.message
                    PendingStore.Outcome.Busy -> lastMessage = "Another audio job is processing - try again later"
                    PendingStore.Outcome.AlreadyCompleted -> saved++
                    PendingStore.Outcome.HostNotAllowed -> lastMessage = PendingStore.Outcome.HostNotAllowed.message
                }
            }
            _pendingMessage.value = if (items.size == 1) {
                if (saved > 0) {
                    val dest = if (items[0].job.source == PendingStore.SOURCE_CALL) "notes" else normalized
                    when (dest) {
                        "notes" -> "Saved to Notes"
                        "host" -> "Sent to PC"
                        else -> "Transcribed and saved"
                    }
                } else {
                    lastMessage ?: "Could not transcribe this recording"
                }
            } else {
                "Saved $saved of ${items.size}" + (lastMessage?.let { " ($it)" } ?: "")
            }
            refreshPending()
        }
    }

    fun retryPendingTo(item: PendingItem, destination: String) = retryPendingTo(listOf(item), destination)

    /** Retry a parked job that was bound for the PC, this time with phone output. */
    fun retryPendingOnPhone(item: PendingItem) = retryPendingTo(listOf(item), "phone")

    fun deletePending(item: PendingItem) = viewModelScope.launch(Dispatchers.IO) {
        try {
            if (!pending.delete(item)) {
                _pendingMessage.value = "Could not delete - recording may be in use"
            } else if (item.job.source == PendingStore.SOURCE_CALL) {
                runCatching { SrsApplication.instance.callSessions.forgetCallSegment(item.job) }
            }
            refreshPendingFromDisk()
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            _pendingMessage.value = "Could not delete saved audio: ${e.message}"
        }
    }

    fun deleteAllPending() = viewModelScope.launch(Dispatchers.IO) {
        try {
            val callJobs = _pendingItems.value.filter { it.job.source == PendingStore.SOURCE_CALL }
            val removed = pending.deleteAll()
            callJobs.forEach { item ->
                runCatching { SrsApplication.instance.callSessions.forgetCallSegment(item.job) }
            }
            _pendingMessage.value = if (removed == 0 && _pendingItems.value.isNotEmpty())
                "Could not delete saved audio - a job may be processing" else "Deleted $removed saved recordings"
            refreshPendingFromDisk()
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            _pendingMessage.value = "Could not delete saved audio: ${e.message}"
        }
    }

    /**
     * Periodic background retry for parked recordings.
     *
     * Every tick waits [backoffMs] (30s base, doubling on failure, capped at
     * 10min). It only acts when there is something to upload AND the host is
     * currently [HealthMonitor.Status.Ok]; an empty queue or an unhealthy host
     * resets the backoff so recovery is quick once the host returns. The oldest
     * recording is always tried first, under the same shared lock as
     * [retryPending], with job-ID-based History deduplication.
     */
    private fun startPendingRetryLoop() {
        if (retryJob != null) return
        retryJob = viewModelScope.launch {
            var backoffMs = 30_000L
            while (true) {
                delay(backoffMs)
                withContext(Dispatchers.IO) { refreshPendingFromDisk() }
                val items = _pendingItems.value
                if (items.isEmpty()) { backoffMs = 30_000L; continue }
                val ready = (health.status.value as? HealthMonitor.Status.Ok)?.ready == true
                if (!ready && items.none { it.job.response != null }) {
                    backoffMs = 30_000L
                    continue
                }
                val succeeded = try {
                    val identity = target().hostIdentity
                    val allowHost = hostOutputNow()
                    val item = items.firstOrNull { it.job.response != null ||
                        (ready && it.job.target.hostIdentity == identity && it.job.automaticRetry &&
                            it.job.nextAttemptAtMs <= System.currentTimeMillis() &&
                            DestinationGate.hostUploadAllowed(it.job.target.destination, allowHost)) }
                    if (item == null) {
                        false
                    } else {
                        when (withContext(Dispatchers.IO) { process(item) }) {
                            is PendingStore.Outcome.Completed -> true
                            PendingStore.Outcome.HostNotAllowed -> false
                            else -> false
                        }
                    }
                } catch (e: Exception) {
                    if (e is CancellationException) throw e
                    false
                }
                refreshPending()
                backoffMs = if (succeeded) 30_000L else (backoffMs * 2).coerceAtMost(600_000L)
            }
        }
    }

    private fun stopPendingRetryLoop() {
        retryJob?.cancel()
        retryJob = null
    }

    /**
     * Foreground: resume the health poll and the durable-queue retry loop.
     * Called when the activity reaches ON_START.
     */
    fun onUiVisible() {
        health.start()
        startPendingRetryLoop()
        refreshPending()
        viewModelScope.launch(Dispatchers.IO) {
            runCatching { SrsApplication.instance.updates.onAppForegrounded() }
            val st = _updateUiState.value
            if (st is UpdateUiState.AwaitingUser) {
                val ready = SrsApplication.instance.updates.readyForUi()
                if (ready != null && SrsApplication.instance.updates.pendingState() == "committed") {
                    // retryAwaitingInstall re-committed while visible; the
                    // confirmation dialog / PENDING_USER_ACTION broadcast is
                    // driving this install now.
                    _updateUiState.value = UpdateUiState.Installing
                } else if (ready != null) {
                    val busy = runCatching { SrsApplication.instance.isCaptureBusyForUpdate() }
                        .getOrDefault(false)
                    _updateUiState.value = UpdateUiState.Ready(
                        ready.targetVersionCode,
                        UpdateStatePolicy.readyLabel(ready.targetName, ready.tag, ready.targetVersionCode),
                        blockedByRecording = busy,
                        cancelled = ready.state == "cancelled",
                    )
                } else if (SrsApplication.instance.updates.pendingState() != "awaiting_user") {
                    _updateUiState.value = UpdateUiState.Idle
                }
            }
            refreshInstallPermissionState()
        }
        refreshUpdateInstallBlocked()
        checkForUpdates(manual = false)
    }

    /**
     * Background: stop /health polling and disk/retry work. Nothing is lost:
     * the IME's own pipeline still retries while the keyboard is in use, and
     * the queue is durable. Called when the activity reaches ON_STOP.
     */
    fun onUiHidden() {
        health.stop()
        stopPendingRetryLoop()
    }


    /** Retry-loop job; stopped while the UI is in the background. */
    private var retryJob: Job? = null

    // --- Pipeline + health -----------------------------------------------
    val token: String get() = settings.loadToken()

    val health = HealthMonitor(
        api = api,
        token = { token },
        host = { host.value },
        port = { port.value },
    )

    /**
     * Whether "To: PC" may be selected right now: the host's live per-device
     * answer when reachable, or the last remembered grant while it is not.
     * Without a grant the PC destination is not offered at all.
     */
    val hostOutputAllowed: StateFlow<Boolean> =
        kotlinx.coroutines.flow.combine(health.status, settings.remoteOutputGranted) { st, granted ->
            DestinationGate.hostAllowed((st as? HealthMonitor.Status.Ok)?.remoteOutputAllowed, granted)
        }.stateIn(viewModelScope, SharingStarted.Lazily, false)

    /**
     * Direct fail-closed read for call sites that cannot rely on the lazily
     * started [hostOutputAllowed] StateFlow having been collected yet
     * (background retry loop, pending jobs, pipeline gates).
     */
    fun hostOutputNow(): Boolean = DestinationGate.hostAllowed(
        (health.status.value as? HealthMonitor.Status.Ok)?.remoteOutputAllowed,
        settings.remoteOutputGranted.value,
    )

    // --- In-app updates (GitHub Releases) ---------------------------------
    sealed interface UpdateUiState {
        data object Idle : UpdateUiState
        data object Checking : UpdateUiState
        data class UpToDate(val tag: String) : UpdateUiState
        data class Available(
            val tag: String,
            val assetName: String,
            val sizeBytes: Long,
            val repo: String,
            val token: String,
            val versionCode: Long? = null,
        ) : UpdateUiState
        data class Downloading(val doneBytes: Long, val totalBytes: Long) : UpdateUiState
        data class Ready(
            val targetVersionCode: Long,
            val targetName: String,
            val blockedByRecording: Boolean,
            val cancelled: Boolean,
        ) : UpdateUiState
        data object AwaitingUser : UpdateUiState
        data object Installing : UpdateUiState
        data object NeedPermission : UpdateUiState
        data class Installed(val targetName: String = "") : UpdateUiState
        data class Updated(val fromName: String?, val toName: String) : UpdateUiState
        data class Error(val message: String) : UpdateUiState
    }

    /** Always-visible last-check summary for Settings. */
    data class UpdateInfo(
        val lastCheckedAtMs: Long,
        val lastOutcome: String,
        val lastMessage: String,
        val lastTag: String,
    )

    private val _updateUiState = MutableStateFlow<UpdateUiState>(UpdateUiState.Idle)
    val updateUiState: StateFlow<UpdateUiState> = _updateUiState.asStateFlow()

    private val _updateInfo = MutableStateFlow(UpdateInfo(0L, "", "", ""))
    val updateInfo: StateFlow<UpdateInfo> = _updateInfo.asStateFlow()

    private val updateJson = Json {
        ignoreUnknownKeys = true
        isLenient = true
    }

    val updateAutoCheck: StateFlow<Boolean> = settings.updateAutoCheck
    fun setUpdateAutoCheck(enabled: Boolean) = viewModelScope.launch {
        settings.setUpdateAutoCheck(enabled)
        runCatching {
            SrsApplication.instance.updates.reschedulePeriodicFromStoredSetting()
        }
    }

    val updateAutoInstall: StateFlow<Boolean> = settings.updateAutoInstall
    fun setUpdateAutoInstall(value: Boolean) = viewModelScope.launch {
        settings.setUpdateAutoInstall(value)
        runCatching { SrsApplication.instance.updates.onAutoInstallChanged(value) }
    }

    /** Custom GitHub update repository ("owner/name"); "" means the default. */
    val updateRepoRaw: StateFlow<String> = settings.updateRepoRaw

    enum class SaveUpdateResult { OK, INVALID_REPO, INVALID_TOKEN, SAVE_FAILED }

    private var pendingUpdate: SelectedRelease? = null
    private var pendingRepo: String? = null
    private var pendingToken: String? = null
    private var lastReleaseHtmlUrl: String? = null
    /** Download / install flow. Never used by the periodic release check. */
    private var updateJob: Job? = null
    /**
     * Release check only. Kept separate from [updateJob] so an on-open check
     * cannot make installReadyFromNotification() drop a notification tap.
     */
    private var checkJob: Job? = null
    private var pendingUpdatedNotice: String? = null

    /** One-time "Updated to version ..." notice for the main screen snackbar. */
    fun consumeUpdatedNotice(): String? {
        val value = pendingUpdatedNotice
        pendingUpdatedNotice = null
        return value
    }

    /** Newest release page URL from the last successful check (if known). */
    fun latestReleaseUrl(): String? = lastReleaseHtmlUrl

    private fun setLatestReleaseUrl(raw: String?, repo: String) {
        lastReleaseHtmlUrl = raw?.takeIf {
            it.isNotBlank() && UpdatePolicy.isAllowedReleaseWebUrl(it, repo)
        }
    }

    private fun clearPendingUpdate() {
        pendingUpdate = null
        pendingRepo = null
        pendingToken = null
    }

    /** Load the stored update token off the main thread for the settings field. */
    suspend fun loadUpdateTokenDraft(): String =
        runCatching { settings.loadUpdateToken() }.getOrDefault("")

    /**
     * Persist the update source and return only after persistence completed.
     *
     * Blank repo input, or the default repository typed out explicitly, stores
     * "" (default repository). A null or unedited token ([tokenEdited] false)
     * keeps the existing token; a blank edited token clears it. Changing the
     * effective repo clears the cached releases response and the check
     * throttle; seen fingerprints are repo-scoped. Cancels an in-flight
     * check/download and resets the update state.
     */
    suspend fun saveUpdateSource(
        repoInput: String,
        tokenInput: String?,
        tokenEdited: Boolean,
    ): SaveUpdateResult {
        val rawRepo = repoInput.trim()
        val normalizedRepo = if (rawRepo.isEmpty()) {
            ""
        } else {
            UpdatePolicy.normalizeRepo(rawRepo) ?: return SaveUpdateResult.INVALID_REPO
        }
        // Saving the pre-filled default text must not pin the preference.
        val storedRepo =
            if (normalizedRepo.equals(UpdatePolicy.DEFAULT_REPO, ignoreCase = true)) "" else normalizedRepo
        val rawToken = tokenInput.orEmpty()
        val tokenToSave: String? = when {
            !tokenEdited -> null
            rawToken.isBlank() -> ""
            !UpdatePolicy.isValidToken(rawToken) -> return SaveUpdateResult.INVALID_TOKEN
            else -> rawToken
        }

        updateJob?.cancel()
        updateJob = null
        checkJob?.cancel()
        checkJob = null
        clearPendingUpdate()
        _updateUiState.value = UpdateUiState.Idle

        val currentRaw = runCatching { settings.loadUpdateRepo() }
            .getOrElse { return SaveUpdateResult.SAVE_FAILED }
        val repoChanged =
            UpdatePolicy.effectiveRepo(normalizedRepo) != UpdatePolicy.effectiveRepo(currentRaw)
        if (repoChanged || storedRepo != currentRaw) {
            val saved = runCatching { settings.setUpdateRepo(storedRepo) }.isSuccess
            if (!saved) return SaveUpdateResult.SAVE_FAILED
        }
        if (repoChanged) {
            SrsApplication.instance.updates.clearCache()
            runCatching { settings.clearUpdateAvailableInfo() }
            // Best effort: the repo was already written above, so a failed
            // throttle clear must not fail the whole save.
            runCatching { settings.clearUpdateThrottle() }
            lastReleaseHtmlUrl = null
        }
        if (tokenToSave != null) {
            val saved = runCatching { settings.saveUpdateToken(tokenToSave) }
                .getOrDefault(false)
            if (!saved) return SaveUpdateResult.SAVE_FAILED
        }
        return SaveUpdateResult.OK
    }

    private fun installFailedMessage(message: String?): String =
        message?.takeIf { it.isNotBlank() }
            ?: appContext.getString(R.string.settings_updates_install_failed)

    /**
     * The user may grant "install unknown apps" in system settings and come
     * back to a NeedPermission screen; offer the download again immediately.
     */
    private fun refreshInstallPermissionState() {
        if (_updateUiState.value !is UpdateUiState.NeedPermission) return
        val allowed = runCatching {
            appContext.packageManager.canRequestPackageInstalls()
        }.getOrDefault(false)
        if (!allowed) return
        val updates = SrsApplication.instance.updates
        val ready = updates.readyForUi()
        if (ready != null) {
            val busy = runCatching { SrsApplication.instance.isCaptureBusyForUpdate() }
                .getOrDefault(false)
            _updateUiState.value = UpdateUiState.Ready(
                ready.targetVersionCode,
                UpdateStatePolicy.readyLabel(ready.targetName, ready.tag, ready.targetVersionCode),
                blockedByRecording = busy,
                cancelled = ready.state == "cancelled",
            )
            return
        }
        val selected = pendingUpdate
        val repo = pendingRepo
        val token = pendingToken
        _updateUiState.value = if (selected != null && repo != null && token != null) {
            UpdateUiState.Available(
                selected.tag,
                selected.asset.name,
                selected.asset.size,
                repo,
                token,
                UpdatePolicy.assetVersionCodeHint(selected.asset),
            )
        } else {
            UpdateUiState.Idle
        }
    }

    /** Manual or throttled (once a day, auto-check on) GitHub Releases check. */
    fun checkForUpdates(manual: Boolean) {
        if (checkJob?.isActive == true) return
        checkJob = viewModelScope.launch(Dispatchers.IO) {
            try {
                if (!manual) {
                    val auto = runCatching { settings.loadUpdateAutoCheck() }.getOrDefault(true)
                    if (!auto) return@launch
                    val st = runCatching { settings.loadUpdateCheckState() }.getOrNull()
                    val now = System.currentTimeMillis()
                    if (st != null &&
                        !UpdatePolicy.autoCheckDue(
                            st.lastCheckAtMs,
                            st.nextAllowedAtMs,
                            now,
                            minIntervalMs = UpdatePolicy.ON_OPEN_CHECK_INTERVAL_MS,
                        )
                    ) {
                        return@launch
                    }
                }
                val previous = _updateUiState.value
                val keepReady = previous is UpdateUiState.Ready ||
                    previous is UpdateUiState.AwaitingUser ||
                    previous is UpdateUiState.Installing
                if (!keepReady) _updateUiState.value = UpdateUiState.Checking
                val updates = SrsApplication.instance.updates
                when (val outcome = updates.checkLatest()) {
                    is UpdateManager.CheckOutcome.UpToDate -> {
                        clearPendingUpdate()
                        setLatestReleaseUrl(outcome.htmlUrl, outcome.repo)
                        if (!keepReady) _updateUiState.value = UpdateUiState.UpToDate(outcome.tag)
                        updates.persistOutcome(outcome)
                        _updateInfo.value = UpdateInfo(
                            System.currentTimeMillis(), "uptodate", outcome.tag, outcome.tag
                        )
                    }
                    is UpdateManager.CheckOutcome.Available -> {
                        pendingUpdate = outcome.selected
                        pendingRepo = outcome.repo
                        pendingToken = outcome.token
                        setLatestReleaseUrl(
                            outcome.selected.release.html_url,
                            outcome.repo,
                        )
                        if (!keepReady) _updateUiState.value = UpdateUiState.Available(
                            outcome.selected.tag,
                            outcome.selected.asset.name,
                            outcome.selected.asset.size,
                            outcome.repo,
                            outcome.token,
                            UpdatePolicy.assetVersionCodeHint(outcome.selected.asset),
                        )
                        updates.persistOutcome(outcome)
                        _updateInfo.value = UpdateInfo(
                            System.currentTimeMillis(),
                            "available",
                            outcome.selected.tag,
                            outcome.selected.tag,
                        )
                    }
                    is UpdateManager.CheckOutcome.Error -> {
                        if (!keepReady) _updateUiState.value = if (manual) {
                            UpdateUiState.Error(outcome.message)
                        } else {
                            UpdateUiState.Idle
                        }
                        updates.persistOutcome(outcome)
                        _updateInfo.value = UpdateInfo(
                            System.currentTimeMillis(), "error", outcome.message, ""
                        )
                    }
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _updateUiState.value = if (manual) {
                    UpdateUiState.Error(e.message ?: "Update check failed")
                } else {
                    UpdateUiState.Idle
                }
            }
        }
    }

    /** Download and verify the pending update, then commit it when safe. */
    fun downloadAndInstallUpdate() {
        val selected = pendingUpdate
        if (selected == null) {
            // The release selection may be gone after a restart or a trip to
            // the install-permission settings; a verified ready record can
            // still be installed directly.
            if (updateJob?.isActive == true) return
            updateJob = viewModelScope.launch(Dispatchers.IO) {
                val ready = runCatching { SrsApplication.instance.updates.readyForUi() }
                    .getOrNull()
                if (ready != null) installReadyInternal(userInitiated = true)
            }
            return
        }
        val repo = pendingRepo ?: return
        val token = pendingToken ?: return
        if (updateJob?.isActive == true) return
        _updateUiState.value = UpdateUiState.Downloading(0L, selected.asset.size)
        updateJob = viewModelScope.launch(Dispatchers.IO) {
            try {
                val updates = SrsApplication.instance.updates
                val outcome = updates.downloadUpdate(
                    selected,
                    repo,
                    token,
                    onProgress = { done, total ->
                        if (_updateUiState.value is UpdateUiState.Downloading) {
                            _updateUiState.value = UpdateUiState.Downloading(done, total)
                        }
                    },
                )
                when (outcome) {
                    UpdateManager.InstallOutcome.NeedPermission ->
                        _updateUiState.value = UpdateUiState.NeedPermission
                    is UpdateManager.InstallOutcome.UpToDate -> {
                        clearPendingUpdate()
                        _updateUiState.value = UpdateUiState.UpToDate(outcome.tag)
                        runCatching { settings.setUpdateLastCheckOutcome("uptodate", outcome.tag) }
                        runCatching { settings.clearUpdateAvailableInfo() }
                        _updateInfo.value = UpdateInfo(
                            System.currentTimeMillis(), "uptodate", outcome.tag, outcome.tag
                        )
                    }
                    is UpdateManager.InstallOutcome.Error ->
                        _updateUiState.value = UpdateUiState.Error(outcome.message)
                    is UpdateManager.InstallOutcome.Ready -> {
                        val busy = runCatching {
                            SrsApplication.instance.isCaptureBusyForUpdate()
                        }.getOrDefault(true)
                        if (busy) {
                            _updateUiState.value = UpdateUiState.Ready(
                                outcome.targetVersionCode,
                                outcome.targetName,
                                blockedByRecording = true,
                                cancelled = false,
                            )
                        } else {
                            installReadyInternal(userInitiated = true)
                        }
                    }
                    UpdateManager.InstallOutcome.Installing ->
                        _updateUiState.value = UpdateUiState.Installing
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _updateUiState.value = UpdateUiState.Error(e.message ?: "Update failed")
            }
        }
    }

    /** Manual "Install now" for a downloaded, verified update. */
    fun installReadyUpdate() {
        val st = _updateUiState.value as? UpdateUiState.Ready ?: return
        if (updateJob?.isActive == true) return
        val busy = runCatching { SrsApplication.instance.isCaptureBusyForUpdate() }
            .getOrDefault(true)
        if (busy) {
            _updateUiState.value = st.copy(blockedByRecording = true)
            return
        }
        updateJob = viewModelScope.launch(Dispatchers.IO) {
            installReadyInternal(userInitiated = true)
        }
    }

    /**
     * Install a downloaded, verified update when the user taps the update-ready
     * notification (content or Install action). MainActivity routes to Settings
     * first, so the app is visible and commitReady shows the system installer.
     */
    fun installReadyFromNotification() {
        // Only a download/install job blocks this path now; an on-open check
        // runs under checkJob and is cancelled below instead.
        if (updateJob?.isActive == true) return
        checkJob?.cancel()
        checkJob = null
        updateJob = viewModelScope.launch(Dispatchers.IO) {
            try {
                // Handles an awaiting-user session first (relaunch while visible).
                runCatching { SrsApplication.instance.updates.onAppForegrounded() }
                if (SrsApplication.instance.updates.pendingState() == "committed" ||
                    InstallGate.isCommitted
                ) {
                    // Already committed (dismissed installer / repeated tap):
                    // never start a second commit; show the installing state.
                    _updateUiState.value = UpdateUiState.Installing
                    return@launch
                }
                val ready = SrsApplication.instance.updates.readyForUi()
                if (ready == null) {
                    // Nothing installable (already installed, invalid or cleared):
                    // refresh from persisted state like the visible path does.
                    if (_updateUiState.value is UpdateUiState.NeedPermission) {
                        refreshInstallPermissionState()
                    } else {
                        _updateUiState.value = restoreUpdateUiState()
                    }
                    return@launch
                }
                val busy = runCatching { SrsApplication.instance.isCaptureBusyForUpdate() }
                    .getOrDefault(true)
                _updateUiState.value = UpdateUiState.Ready(
                    ready.targetVersionCode,
                    UpdateStatePolicy.readyLabel(ready.targetName, ready.tag, ready.targetVersionCode),
                    blockedByRecording = busy,
                    cancelled = ready.state == "cancelled",
                )
                if (busy) return@launch
                installReadyInternal(userInitiated = true)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _updateUiState.value = UpdateUiState.Error(e.message ?: "Update failed")
            }
        }
    }

    private suspend fun installReadyInternal(userInitiated: Boolean) {
        _updateUiState.value = UpdateUiState.Installing
        try {
            val updates = SrsApplication.instance.updates
            val outcome = updates.installReady(userInitiated)
            val busy = runCatching { SrsApplication.instance.isCaptureBusyForUpdate() }
                .getOrDefault(false)
            when (outcome) {
                UpdateManager.InstallOutcome.Installing ->
                    _updateUiState.value = UpdateUiState.Installing
                is UpdateManager.InstallOutcome.Ready -> _updateUiState.value = UpdateUiState.Ready(
                    outcome.targetVersionCode,
                    outcome.targetName,
                    blockedByRecording = !userInitiated && busy,
                    cancelled = false,
                )
                is UpdateManager.InstallOutcome.Error ->
                    _updateUiState.value = UpdateUiState.Error(outcome.message)
                UpdateManager.InstallOutcome.NeedPermission ->
                    _updateUiState.value = UpdateUiState.NeedPermission
                is UpdateManager.InstallOutcome.UpToDate -> {
                    clearPendingUpdate()
                    _updateUiState.value = UpdateUiState.UpToDate(outcome.tag)
                }
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            _updateUiState.value = UpdateUiState.Error(e.message ?: "Update failed")
        }
    }

    /** Refresh the Recording-blocked flag of a Ready state; returns busy. */
    fun refreshUpdateInstallBlocked(): Boolean {
        val busy = runCatching { SrsApplication.instance.isCaptureBusyForUpdate() }
            .getOrDefault(false)
        val st = _updateUiState.value
        if (st is UpdateUiState.Ready && st.blockedByRecording != busy) {
            _updateUiState.value = st.copy(blockedByRecording = busy)
        }
        return busy
    }

    init {
        // Poll /health while the ViewModel is alive. The monitor self-throttles
        // when no host is configured (returns Idle) and speeds up via boost()
        // from MainScreen while recording.
        health.start()
        // Remember the host's remote-typing answer; if it says no, do not
        // leave the user pointing at the PC.
        viewModelScope.launch {
            health.status.collect { st ->
                if (st is HealthMonitor.Status.Ok) {
                    runCatching { settings.setRemoteOutputGranted(st.remoteOutputAllowed) }
                    if (!st.remoteOutputAllowed && settings.outputDestination.value == "host") {
                        runCatching { settings.setOutputDestination("phone") }
                    }
                }
            }
        }
        // Move any recordings from the old cacheDir location, list what's
        // parked, then keep retrying them in the background.
        refreshPending()
        viewModelScope.launch {
            pending.problems.collect { problems ->
                if (problems.isNotEmpty()) _pendingMessage.value = problems.last()
            }
        }
        startPendingRetryLoop()
        // 1. Apply the synchronous startup reconciliation effects first.
        // reconcileStartupSync consumes the persisted record once; a second
        // ViewModel in the same process gets an empty, idempotent result.
        // It hits SharedPreferences/DataStore and the restore hashes the
        // installed APK, so the whole startup block runs off the main thread.
        viewModelScope.launch(Dispatchers.IO) {
            val startupEffects = runCatching {
                SrsApplication.instance.updates.reconcileStartupSync()
            }.getOrDefault(emptyList())
            // Restore the always-visible last-check summary.
            val checkState = runCatching { settings.loadUpdateCheckState() }.getOrNull()
            val (outcome, message) = runCatching { settings.loadUpdateCheckOutcome() }
                .getOrNull() ?: ("" to "")
            val lastTag = if (outcome == "uptodate" || outcome == "available") message else ""
            _updateInfo.value = UpdateInfo(
                lastCheckedAtMs = checkState?.lastCheckAtMs ?: 0L,
                lastOutcome = outcome,
                lastMessage = message,
                lastTag = lastTag,
            )
            // Legacy install-result migration: only "installed" matters, and
            // only when the state is still Idle (never overwrite an
            // Updated/Error/Ready restore). Failure strings are ignored.
            val legacy = runCatching { settings.consumeUpdateInstallResult() }.getOrNull()
            val restored = if (startupEffects.isEmpty()) {
                runCatching { restoreUpdateUiState() }.getOrNull()
            } else {
                null
            }
            withContext(Dispatchers.Main.immediate) {
                applyStartupUpdateEffects(startupEffects)
                if (legacy == "installed" && _updateUiState.value is UpdateUiState.Idle) {
                    _updateUiState.value = UpdateUiState.Installed(
                        UpdateStatePolicy.versionLabel(BuildConfig.VERSION_CODE.toLong())
                    )
                }
                if (_updateUiState.value is UpdateUiState.Idle && restored != null) {
                    _updateUiState.value = restored
                }
                checkForUpdates(manual = false)
            }
        }
        viewModelScope.launch(Dispatchers.IO) {
            SrsApplication.instance.updates.installEvents.collect { event ->
                _updateUiState.value = when {
                    event.awaitingUser -> UpdateUiState.AwaitingUser
                    event.aborted -> {
                        val ready = SrsApplication.instance.updates.readyForUi()
                        val busy = runCatching {
                            SrsApplication.instance.isCaptureBusyForUpdate()
                        }.getOrDefault(false)
                        if (ready != null) {
                            UpdateUiState.Ready(
                                ready.targetVersionCode,
                                UpdateStatePolicy.readyLabel(ready.targetName, ready.tag, ready.targetVersionCode),
                                blockedByRecording = busy,
                                cancelled = ready.state == "cancelled",
                            )
                        } else {
                            UpdateUiState.Idle
                        }
                    }
                    event.success -> UpdateUiState.Installed(
                        UpdateStatePolicy.versionLabel(BuildConfig.VERSION_CODE.toLong())
                    )
                    else -> UpdateUiState.Error(installFailedMessage(event.message))
                }
            }
        }
    }

    private fun applyStartupUpdateEffects(effects: List<UpdateStartupEffect>) {
        for (effect in effects) {
            when (effect) {
                is UpdateStartupEffect.Updated -> {
                    val fromName = if (effect.fromVc > 0L && effect.fromVc != effect.toVc) {
                        UpdateStatePolicy.versionLabel(effect.fromVc)
                    } else {
                        null
                    }
                    _updateUiState.value = UpdateUiState.Updated(
                        fromName,
                        UpdateStatePolicy.versionLabel(effect.toVc),
                    )
                    pendingUpdatedNotice = UpdateStatePolicy.versionLabel(effect.toVc)
                }
                is UpdateStartupEffect.NotInstalled -> {
                    _updateUiState.value = UpdateUiState.Error(
                        appContext.getString(
                            R.string.settings_updates_not_installed,
                            UpdateStatePolicy.versionLabel(effect.targetVc),
                        )
                    )
                }
            }
        }
    }

    private suspend fun restoreUpdateUiState(): UpdateUiState {
        val updates = SrsApplication.instance.updates
        val ready = updates.readyForUi()
        if (ready != null) {
            val busy = runCatching { SrsApplication.instance.isCaptureBusyForUpdate() }
                .getOrDefault(false)
            return UpdateUiState.Ready(
                ready.targetVersionCode,
                UpdateStatePolicy.readyLabel(ready.targetName, ready.tag, ready.targetVersionCode),
                blockedByRecording = busy,
                cancelled = ready.state == "cancelled",
            )
        }
        if (updates.pendingState() == "awaiting_user") {
            return UpdateUiState.AwaitingUser
        }
        val availableInfo = runCatching { settings.loadUpdateAvailableInfo() }.getOrNull()
        if (availableInfo != null) {
            val (releaseJson, assetName, repo) = availableInfo
            val release = runCatching {
                updateJson.decodeFromString<GitHubRelease>(releaseJson)
            }.getOrNull()
            val asset = release?.assets?.firstOrNull { it.name == assetName }
            if (release != null && asset != null) {
                val selected = SelectedRelease(
                    release,
                    UpdatePolicy.parseTag(release.tag_name) ?: UpdatePolicy.Semver(0, 0, 0),
                    asset,
                )
                val state = runCatching { settings.loadUpdateCheckState() }.getOrNull()
                    ?: UpdateCheckState(0L, 0L, "", 0L)
                val availability = UpdatePolicy.decideAvailability(
                    installedSha256 = updates.installedShaOrNull(),
                    lastSeenFingerprint = state.lastSeenFingerprint,
                    lastSeenVersionCode = state.lastSeenVersionCode,
                    installedVersionCode = BuildConfig.VERSION_CODE.toLong(),
                    selected = selected,
                    repo = repo,
                )
                if (availability == UpdatePolicy.Availability.AVAILABLE) {
                    val token = runCatching { settings.loadUpdateToken() }.getOrDefault("")
                    pendingUpdate = selected
                    pendingRepo = repo
                    pendingToken = token
                    setLatestReleaseUrl(release.html_url, repo)
                    return UpdateUiState.Available(
                        selected.tag,
                        asset.name,
                        asset.size,
                        repo,
                        token,
                        UpdatePolicy.assetVersionCodeHint(selected.asset),
                    )
                }
            }
        }
        runCatching { settings.clearUpdateAvailableInfo() }
        val info = _updateInfo.value
        return if (info.lastOutcome == "uptodate" && info.lastTag.isNotBlank()) {
            UpdateUiState.UpToDate(info.lastTag)
        } else {
            UpdateUiState.Idle
        }
    }

    override fun onCleared() {
        super.onCleared()
        stopPendingRetryLoop()
        updateJob?.cancel()
        updateJob = null
        checkJob?.cancel()
        checkJob = null
        health.shutdown()
    }
}

/**
 * Factory that injects the singletons from SrsApplication so the ViewModel
 * has no Android framework dependencies beyond what the Compose lifecycle
 * provides.
 */
class SrsViewModelFactory(private val app: SrsApplication) : ViewModelProvider.Factory {
    override fun <T : ViewModel> create(modelClass: Class<T>): T {
        val chunker = AudioChunker(app.chunkDir)
        @Suppress("UNCHECKED_CAST")
        return SrsViewModel(
            settings = app.settings,
            transcripts = app.transcripts,
            api = app.api,
            recorder = app.recorder,
            chunker = chunker,
            debugLog = app.debugLog,
            pending = app.pending,
            notesStore = app.notes,
            appContext = app.applicationContext,
        ) as T
    }
}
