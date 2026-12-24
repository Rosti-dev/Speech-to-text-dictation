import Foundation
import SwiftUI
import UIKit

/// The app's single source of truth for everything the screens show.
///
/// The dictation recorder and the meeting recorder are separate on purpose:
/// a dictation is one short utterance that lands in the focused field, a
/// meeting is a long recording that is cut into segments and kept in
/// History. Both share the durable queue and the API client.
@MainActor
final class AppState: ObservableObject {
    enum DictationState: Equatable {
        case idle
        case recording
        case uploading
        case failed(String)
    }

    enum HealthState: Equatable {
        case unknown
        case checking
        case ready(model: String)
        case loading
        case offline(String)
        case identityProblem(String)
    }

    enum NoteState: Equatable {
        case idle
        case recording
        case uploading
    }

    enum PairingState: Equatable {
        case idle
        case beginning
        case codes(code: String, role: String)
        case waiting(code: String, role: String)
        case done(deviceName: String, role: String)
        case failed(message: String, detail: String?)
    }

    private struct PendingPairing {
        let host: String
        let port: Int
        let deviceName: String
        let pin: HostPin
        let sessionId: String
        let claimToken: String
        let role: String
        let code: String
        let startedAt: Date
    }

    @Published var pairingState: PairingState = .idle
    @Published var dictationState: DictationState = .idle
    @Published var noteState: NoteState = .idle
    @Published var noteStatus: String?
    @Published var liveText: String = ""
    @Published var health: HealthState = .unknown
    @Published var history: [TranscriptEntry] = []
    @Published var notes: [NoteEntry] = []
    @Published var pendingJobs: [PendingItem] = []
    @Published var statusMessage: String?
    /// Destination for the next dictation: "phone", "host" or "notes".
    @Published var outputDestination: String = "phone"
    /// Whether the host allows this device to paste on the PC right now
    /// (live /health answer, or the last remembered grant while offline).
    @Published var remoteOutputAllowed: Bool = false
    /// Bumped whenever the UI language changes. The app view uses it as the
    /// `.id()` of the root, which rebuilds every screen so the new strings
    /// appear immediately.
    @Published var languageRevision = 0

    let settings: SettingsStore
    let api: APIClient
    let store: DurableJobStore
    let transcripts: TranscriptStore
    let notesStore: NotesStore
    let meeting: MeetingRecorder

    private let recorder = AudioRecorder()
    private var currentItem: PendingItem?
    private var currentNoteItem: PendingItem?
    private var uploadTask: Task<Void, Never>?
    private var healthTask: Task<Void, Never>?
    private var pendingPairing: PendingPairing?
    private var pairingTask: Task<Void, Never>?

    init(settings: SettingsStore = SettingsStore()) {
        // Drop pre-pairing-v3 profiles (no pinned certificate or http host)
        // before reading any profile-scoped preference.
        settings.discardLegacyProfiles()
        self.settings = settings
        self.api = APIClient(pinProvider: { [settings] in settings.activeHostPin() })
        self.store = DurableJobStore.defaultStore()
        self.transcripts = TranscriptStore.defaultStore()
        self.notesStore = NotesStore.defaultStore()
        self.meeting = MeetingRecorder(
            store: store,
            api: api,
            token: { [settings] in settings.activeToken() },
            target: { [settings] in settings.currentTarget() },
            segmentSeconds: { [settings] in settings.meetingSegmentSeconds },
            pauseMedia: { [settings] in settings.pauseMediaWhileRecording }
        )
        // Assigned after initialization: `self` cannot be captured in a
        // closure while the stored properties are still being set up.
        meeting.persist = { [weak self] job, text in
            await self?.persistTranscript(job: job, text: text)
        }
        outputDestination = settings.outputDestination
        remoteOutputAllowed = settings.remoteOutputGranted
        if outputDestination == "host" && !remoteOutputAllowed {
            outputDestination = "phone"
            settings.outputDestination = "phone"
        }
        reload()
        // Make sure the helper and the stored preference agree, whatever
        // order the app and the settings store were created in.
        L10n.setLanguage(settings.uiLanguage)
        startHealthLoop()
    }

    // MARK: - History and queue

    func reload() {
        history = transcripts.entries
        notes = notesStore.entries
        pendingJobs = store.list()
    }

    func deleteHistoryEntry(_ id: Int64) {
        transcripts.delete(id)
        reload()
    }

    func clearHistory() {
        transcripts.clearAll()
        reload()
    }

    func deletePendingJob(_ item: PendingItem) {
        store.delete(item)
        reload()
    }

    func deleteAllPendingJobs() {
        store.deleteAll()
        reload()
    }

    /// Send one saved recording now. The user asked for it, so the retry
    /// limits are ignored, but a server that says "wait" is still honoured.
    func transcribeNow(_ item: PendingItem) {
        uploadTask = Task { @MainActor in
            let outcome = await store.process(
                item: item,
                api: api,
                token: settings.activeToken(),
                route: settings.currentTarget(),
                manual: true,
                persist: { [weak self] job, text in
                    await self?.persistTranscript(job: job, text: text)
                }
            )
            switch outcome {
            case .completed(_):
                statusMessage = L10n.t("ui.status.transcribed")
            case .noSpeech:
                statusMessage = L10n.t("ui.status.no_speech")
            case .retained(let message):
                statusMessage = message
            case .busy:
                statusMessage = L10n.t("ui.status.busy")
            case .alreadyCompleted:
                break
            }
            reload()
        }
    }

    /// Single routing point for finished transcripts:
    /// destination "notes" -> local Notes, meeting segments -> grouped History,
    /// everything else -> normal History. Call notes are Android-only.
    private func persistTranscript(job: AudioJob, text: String) async {
        if job.target.destination == "notes" {
            notesStore.add(text: text, sourceJobID: job.requestID)
            reload()
            return
        }
        transcripts.append(
            text: text,
            language: settings.transcriptionLanguage,
            deviceName: settings.deviceName,
            jobID: job.requestID,
            groupID: job.meetingID
        )
        reload()
    }

    // MARK: - Notes

    @discardableResult
    func addNote(text: String, title: String = "") -> NoteEntry? {
        let note = notesStore.add(text: text, title: title)
        reload()
        return note
    }

    func updateNote(id: Int64, text: String, title: String = "") {
        _ = notesStore.update(id: id, text: text, title: title)
        reload()
    }

    func deleteNote(id: Int64) {
        notesStore.delete(id: id)
        reload()
    }

    func clearNotes() {
        notesStore.clearAll()
        reload()
    }

    func notesMarkdown() -> String {
        notesStore.exportText()
    }

    func startVoiceNote() {
        guard noteState == .idle else { return }
        if dictationState == .recording || dictationState == .uploading || meeting.isActive {
            noteStatus = L10n.t("ui.status.busy")
            return
        }
        var created: PendingItem?
        do {
            recorder.pauseMedia = settings.pauseMediaWhileRecording
            var target = settings.currentTarget()
            target.destination = "notes"
            let item = try store.beginRecording(target: target, displayName: "Voice note")
            created = item
            try recorder.start(url: item.file)
            currentNoteItem = item
            noteState = .recording
            meeting.externalRecordingActive = true
            noteStatus = nil
        } catch {
            if let created { store.discardRecording(created.requestID) }
            meeting.externalRecordingActive = false
            noteState = .idle
            noteStatus = error.localizedDescription
        }
    }

    func stopVoiceNote() {
        guard noteState == .recording, let item = currentNoteItem else { return }
        currentNoteItem = nil
        noteState = .uploading
        meeting.externalRecordingActive = false
        let url = recorder.stop()
        store.sealRecording(item.requestID)
        guard let url, FileManager.default.fileExists(atPath: url.path) else {
            noteState = .idle
            noteStatus = L10n.t("ui.status.no_audio")
            return
        }
        uploadTask = Task { @MainActor in
            let outcome = await store.process(
                item: item,
                api: api,
                token: settings.activeToken(),
                route: settings.currentTarget(),
                persist: { [weak self] job, text in
                    await self?.persistTranscript(job: job, text: text)
                }
            )
            switch outcome {
            case .completed(_):
                noteStatus = L10n.t("notes.voice.saved")
            case .noSpeech:
                noteStatus = L10n.t("ui.status.no_speech")
            case .retained(let message):
                noteStatus = message
            case .busy:
                noteStatus = L10n.t("ui.status.busy")
            case .alreadyCompleted:
                break
            }
            noteState = .idle
            reload()
        }
    }

    func cancelVoiceNote() {
        guard let item = currentNoteItem else { return }
        currentNoteItem = nil
        recorder.stopQuietly()
        store.discardRecording(item.requestID)
        meeting.externalRecordingActive = false
        noteState = .idle
    }

    // MARK: - Dictation

    func startDictation() {
        guard dictationState != .recording else { return }
        if noteState != .idle || meeting.isActive {
            statusMessage = L10n.t("ui.status.busy")
            return
        }
        var created: PendingItem?
        do {
            recorder.pauseMedia = settings.pauseMediaWhileRecording
            let item = try store.beginRecording(target: settings.currentTarget())
            created = item
            try recorder.start(url: item.file)
            currentItem = item
            dictationState = .recording
            meeting.externalRecordingActive = true
            liveText = ""
        } catch {
            if let created { store.discardRecording(created.requestID) }
            meeting.externalRecordingActive = false
            dictationState = .failed(error.localizedDescription)
        }
    }

    /// Change where dictation is delivered. A recording that is still open is
    /// retargeted immediately; once Stop has been pressed the job keeps the
    /// destination it had at Stop, so a parked job never changes route.
    func setOutputDestination(_ value: String) {
        let normalized = DurableJobStore.normalizeDestination(value)
        if normalized == "host" && !remoteOutputAllowed {
            statusMessage = L10n.t("dictation.hostNotAllowed")
            return
        }
        outputDestination = normalized
        settings.outputDestination = normalized
        if dictationState == .recording, let item = currentItem {
            store.setRecordingDestination(item.requestID, normalized)
        }
    }

    func stopDictation() {
        guard dictationState == .recording, let item = currentItem else { return }
        currentItem = nil
        dictationState = .uploading
        meeting.externalRecordingActive = false
        let url = recorder.stop()
        store.sealRecording(item.requestID)
        let finalDestination = store.get(item.requestID)?.job.target.destination ?? item.job.target.destination
        guard let url, FileManager.default.fileExists(atPath: url.path) else {
            dictationState = .failed(L10n.t("ui.status.no_audio"))
            return
        }
        uploadTask = Task { @MainActor in
            let outcome = await store.process(
                item: item,
                api: api,
                token: settings.activeToken(),
                route: settings.currentTarget(),
                persist: { [weak self] job, text in
                    await self?.persistTranscript(job: job, text: text)
                }
            )
            switch outcome {
            case .completed(let response):
                liveText = response.text
                dictationState = .idle
                if finalDestination == "notes" {
                    statusMessage = L10n.t("dictation.status.savedNotes")
                } else {
                    UIPasteboard.general.string = response.text
                }
            case .noSpeech:
                dictationState = .idle
                statusMessage = L10n.t("ui.status.no_speech")
            case .retained(let message):
                dictationState = .idle
                statusMessage = message
            case .busy:
                dictationState = .idle
                statusMessage = L10n.t("ui.status.busy")
            case .alreadyCompleted:
                dictationState = .idle
            }
            reload()
        }
    }

    func cancelDictation() {
        guard let item = currentItem else { return }
        currentItem = nil
        recorder.stopQuietly()
        store.discardRecording(item.requestID)
        meeting.externalRecordingActive = false
        dictationState = .idle
        liveText = ""
    }

    /// Retarget one or more parked recordings and send them now. PC delivery
    /// is refused unless this device has the remote-typing grant; "notes"
    /// saves the transcript locally in Notes.
    func retryPendingTo(_ items: [PendingItem], destination: String) {
        guard !items.isEmpty else { return }
        let normalized = DurableJobStore.normalizeDestination(destination)
        if normalized == "host" && !remoteOutputAllowed {
            statusMessage = L10n.t("dictation.hostNotAllowed")
            return
        }
        uploadTask = Task { @MainActor in
            var saved = 0
            var lastMessage: String?
            for item in items {
                guard store.retarget(item.requestID, normalized) else {
                    lastMessage = L10n.t("history.retargetFailed")
                    continue
                }
                guard let updated = store.get(item.requestID) else { continue }
                let outcome = await store.process(
                    item: updated,
                    api: api,
                    token: settings.activeToken(),
                    route: settings.currentTarget(),
                    manual: true,
                    persist: { [weak self] job, text in
                        await self?.persistTranscript(job: job, text: text)
                    }
                )
                switch outcome {
                case .completed(_):
                    saved += 1
                case .alreadyCompleted:
                    saved += 1
                case .noSpeech:
                    lastMessage = L10n.t("ui.status.no_speech")
                case .retained(let message):
                    lastMessage = message
                case .busy:
                    lastMessage = L10n.t("ui.status.busy")
                }
            }
            if items.count == 1 {
                if saved > 0 {
                    switch normalized {
                    case "notes": statusMessage = L10n.t("dictation.status.savedNotes")
                    case "host": statusMessage = L10n.t("history.sentToHost")
                    default: statusMessage = L10n.t("ui.status.transcribed")
                    }
                } else {
                    statusMessage = lastMessage ?? L10n.t("history.retargetFailed")
                }
            } else {
                var summary = String(format: L10n.t("history.savedCount"), saved, items.count)
                if let lastMessage { summary += " (\(lastMessage))" }
                statusMessage = summary
            }
            reload()
        }
    }

    /// Transcribe a file the user picked (audio or a video container).
    ///
    /// The picked URL is copied into the durable store before anything is
    /// uploaded, so the provider's file is never held open and the source is
    /// never modified. Imports use the patient client: a long file legally
    /// takes minutes.
    func transcribeFile(url: URL) {
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        do {
            let item = try store.importAudio(from: url, target: settings.currentTarget())
            transcribeNow(item)
        } catch {
            statusMessage = error.localizedDescription
        }
    }

    // MARK: - Pairing (v3 method 3: matching code + host Allow)

    /// Start a pairing session: POST /pair/begin on the observing bootstrap
    /// connection, then derive the SAS code locally from the observed host
    /// certificate and the handshake values.
    func beginPairing(host: String, port: Int?, deviceName: String) {
        let rawHost = host.trimmingCharacters(in: .whitespacesAndNewlines)
        if rawHost.lowercased().hasPrefix("http://") {
            pairingState = .failed(message: L10n.t("pair.error.http"), detail: nil)
            return
        }
        guard let entry = HostUrl.parseEntry(raw: rawHost) else {
            pairingState = .failed(message: L10n.t("pair.error.host"), detail: nil)
            return
        }
        let effectivePort: Int
        if let port = port, port >= 1, port <= 65_535 {
            effectivePort = port
        } else if let inlinePort = entry.port, inlinePort >= 1, inlinePort <= 65_535 {
            effectivePort = inlinePort
        } else {
            effectivePort = 9000
        }
        let trimmedName = deviceName.trimmingCharacters(in: .whitespacesAndNewlines)
        let name = String((trimmedName.isEmpty ? "iPhone" : trimmedName).prefix(64))
        let hostValue = entry.host

        pairingTask?.cancel()
        pairingTask = nil
        pendingPairing = nil
        pairingState = .beginning
        pairingTask = Task { @MainActor in
            do {
                let key = HostTLS.PairingKey()
                let nonce = HostTLS.base64url(HostTLS.randomNonce16())
                let observed = try await api.pairBegin(
                    host: hostValue,
                    port: effectivePort,
                    deviceName: name,
                    nonceB64: nonce,
                    ephPubB64: key.spkiBase64Url
                )
                try Task.checkCancellation()
                let r = observed.response
                guard HostTLS.isSessionId(r.sessionId),
                      let claimBytes = HostTLS.base64urlDecodeCanonical(r.claimToken),
                      claimBytes.count == 32,
                      r.role == "guest" || r.role == "owner",
                      let hostNonceBytes = HostTLS.base64urlDecodeCanonical(r.hostNonce),
                      hostNonceBytes.count == 16,
                      let hostEphBytes = HostTLS.base64urlDecodeCanonical(r.hostEphPub),
                      HostTLS.isValidP256SpkiDer(hostEphBytes),
                      HostTLS.isHex64(r.hostId) else {
                    pendingPairing = nil
                    pairingState = .failed(message: L10n.t("pair.error.invalid"), detail: nil)
                    return
                }
                let code = PairingSas.compute(
                    sessionId: r.sessionId,
                    role: r.role,
                    phoneNonceB64: nonce,
                    hostNonceB64: r.hostNonce,
                    phoneEphPubB64: key.spkiBase64Url,
                    hostEphPubB64: r.hostEphPub,
                    hostSpkiB64: observed.hostSpkiB64
                )
                pendingPairing = PendingPairing(
                    host: hostValue,
                    port: effectivePort,
                    deviceName: name,
                    pin: observed.pin,
                    sessionId: r.sessionId,
                    claimToken: r.claimToken,
                    role: r.role,
                    code: code,
                    startedAt: Date()
                )
                pairingState = .codes(code: code, role: r.role)
            } catch is CancellationError {
                return
            } catch {
                if Task.isCancelled { return }
                let failure = mapPairingBeginError(error)
                pendingPairing = nil
                pairingState = .failed(message: failure.0, detail: failure.1)
            }
        }
    }

    /// The user tapped "Codes match": poll /pair/complete until the host
    /// operator clicks Allow, then confirm via /pair/me before persisting.
    func confirmPairing() {
        guard case .codes(let code, let role) = pairingState,
              let p = pendingPairing else { return }
        pairingState = .waiting(code: code, role: role)
        pairingTask?.cancel()
        pairingTask = nil
        pairingTask = Task { @MainActor in
            let deadline = p.startedAt.addingTimeInterval(135)
            var approved: PairCompletePollResponse?
            var lastPollIssue: String?
            while approved == nil {
                if Task.isCancelled { return }
                if Date() >= deadline {
                    pendingPairing = nil
                    pairingState = .failed(
                        message: L10n.t("pair.error.expired"),
                        detail: lastPollIssue
                    )
                    return
                }
                do {
                    let poll = try await api.pairCompleteSas(
                        host: p.host,
                        port: p.port,
                        pin: p.pin,
                        sessionId: p.sessionId,
                        claimToken: p.claimToken
                    )
                    try Task.checkCancellation()
                    switch poll.status {
                    case "pending":
                        break
                    case "approved":
                        guard poll.hostId == p.pin.hostId,
                              let token = poll.token, !token.isEmpty,
                              let deviceId = poll.deviceId, !deviceId.isEmpty,
                              poll.role == nil || poll.role == p.role else {
                            pendingPairing = nil
                            pairingState = .failed(
                                message: L10n.t("pair.error.invalid"),
                                detail: nil
                            )
                            return
                        }
                        approved = poll
                    default:
                        pendingPairing = nil
                        pairingState = .failed(
                            message: L10n.t("pair.error.invalid"),
                            detail: nil
                        )
                        return
                    }
                } catch is CancellationError {
                    return
                } catch let error as APIError {
                    if error.kind == .unreachable {
                        lastPollIssue = error.message
                    } else if let status = error.statusCode, (500...599).contains(status) {
                        lastPollIssue = error.message
                    } else {
                        let failure = mapPairingPollError(error)
                        pendingPairing = nil
                        pairingState = .failed(message: failure.0, detail: failure.1)
                        return
                    }
                } catch {
                    if Task.isCancelled { return }
                    let failure = pairingFailure(
                        L10n.t("pair.error.generic"),
                        error.localizedDescription
                    )
                    pendingPairing = nil
                    pairingState = .failed(message: failure.0, detail: failure.1)
                    return
                }
                if approved == nil {
                    try? await Task.sleep(nanoseconds: 1_000_000_000)
                    if Task.isCancelled { return }
                }
            }
            guard let approvedResp = approved, let token = approvedResp.token else { return }

            var me: PairMeResponse?
            var lastMeIssue: String?
            while me == nil {
                if Task.isCancelled { return }
                if Date() >= deadline {
                    pendingPairing = nil
                    pairingState = .failed(
                        message: L10n.t("pair.error.expired"),
                        detail: lastMeIssue ?? lastPollIssue
                    )
                    return
                }
                do {
                    let candidate = try await api.pairMe(
                        token: token,
                        host: p.host,
                        port: p.port,
                        pin: p.pin
                    )
                    try Task.checkCancellation()
                    if candidate.role != p.role {
                        pendingPairing = nil
                        pairingState = .failed(
                            message: L10n.t("pair.error.invalid"),
                            detail: nil
                        )
                        return
                    }
                    let validated = try PairingApproval.validate(
                        approved: approvedResp,
                        me: candidate,
                        pin: p.pin,
                        expectedRole: p.role
                    )
                    me = validated
                } catch is CancellationError {
                    return
                } catch let error as APIError {
                    if error.kind == .unreachable {
                        lastMeIssue = error.message
                    } else if let status = error.statusCode, (500...599).contains(status) {
                        lastMeIssue = error.message
                    } else {
                        let failure = mapPairingMeError(error)
                        pendingPairing = nil
                        pairingState = .failed(message: failure.0, detail: failure.1)
                        return
                    }
                } catch {
                    if Task.isCancelled { return }
                    let failure = pairingFailure(
                        L10n.t("pair.error.generic"),
                        error.localizedDescription
                    )
                    pendingPairing = nil
                    pairingState = .failed(message: failure.0, detail: failure.1)
                    return
                }
                if me == nil {
                    try? await Task.sleep(nanoseconds: 1_000_000_000)
                    if Task.isCancelled { return }
                }
            }
            guard let meResp = me else { return }

            let resolvedName = meResp.name.isEmpty ? p.deviceName : meResp.name
            settings.addProfile(
                name: resolvedName,
                host: p.host,
                port: p.port,
                deviceName: p.deviceName,
                token: token,
                hostID: p.pin.hostId,
                certBase64: p.pin.certDER.base64EncodedString(),
                role: meResp.role,
                scopes: meResp.scopes
            )
            settings.deviceName = p.deviceName
            pendingPairing = nil
            pairingTask = nil
            pairingState = .done(deviceName: resolvedName, role: meResp.role)
            await refreshHealth()
        }
    }

    func cancelPairing() {
        resetPairingState()
    }

    func resetPairingState() {
        pairingTask?.cancel()
        pairingTask = nil
        pendingPairing = nil
        pairingState = .idle
    }

    func disconnect() {
        pairingTask?.cancel()
        pairingTask = nil
        pendingPairing = nil
        pairingState = .idle
        guard let profile = settings.activeProfile else { return }
        settings.clearRemoteOutputGrant(for: profile.identity)
        settings.removeProfile(profile.id)
        remoteOutputAllowed = false
        outputDestination = settings.outputDestination
        Task { @MainActor in
            await refreshHealth()
        }
    }

    // MARK: - Pairing error mapping

    private func pairingFailure(_ message: String, _ detail: String?) -> (String, String?) {
        guard let detail, !detail.isEmpty, detail != message else {
            return (message, nil)
        }
        return (message, detail)
    }

    private func identityPairingFailure(_ error: APIError) -> (String, String?) {
        let lower = error.message.lowercased()
        let isCertificate = lower.contains("expired") || lower.contains("not yet valid")
        let message = isCertificate
            ? L10n.t("pair.error.certInvalid")
            : L10n.t("pair.error.hostChanged")
        return pairingFailure(message, error.localizedDescription)
    }

    private func mapPairingBeginError(_ error: Error) -> (String, String?) {
        guard let apiError = error as? APIError else {
            return pairingFailure(L10n.t("pair.error.generic"), error.localizedDescription)
        }
        if apiError.kind == .identity {
            return identityPairingFailure(apiError)
        }
        if apiError.kind == .unreachable {
            return pairingFailure(L10n.t("pair.error.reach"), apiError.message)
        }
        if let code = apiError.code {
            switch code {
            case "pair_expired":
                return pairingFailure(L10n.t("pair.error.expired"), apiError.message)
            case "pair_no_session":
                return pairingFailure(L10n.t("pair.error.noSession"), apiError.message)
            case "pair_session_claimed":
                return pairingFailure(L10n.t("pair.error.claimed"), apiError.message)
            case "pair_invalid_claim":
                return pairingFailure(L10n.t("pair.error.invalid"), apiError.message)
            default:
                break
            }
        }
        if let status = apiError.statusCode {
            if status == 410 {
                return pairingFailure(L10n.t("pair.error.expired"), apiError.message)
            }
            if status == 429 {
                return pairingFailure(L10n.t("pair.error.rate"), apiError.message)
            }
            if status == 403 || status == 409 {
                return pairingFailure(L10n.t("pair.error.invalid"), apiError.message)
            }
            return pairingFailure(
                String(format: L10n.t("pair.error.httpStatus"), status),
                apiError.message
            )
        }
        if apiError.kind == .malformed {
            return pairingFailure(L10n.t("pair.error.invalid"), apiError.message)
        }
        return pairingFailure(L10n.t("pair.error.generic"), apiError.message)
    }

    private func mapPairingPollError(_ apiError: APIError) -> (String, String?) {
        if apiError.kind == .identity {
            return identityPairingFailure(apiError)
        }
        if let code = apiError.code {
            switch code {
            case "pair_expired":
                return pairingFailure(L10n.t("pair.error.expired"), apiError.message)
            case "pair_denied":
                return pairingFailure(L10n.t("pair.error.denied"), apiError.message)
            case "pair_cancelled":
                return pairingFailure(L10n.t("pair.error.cancelled"), apiError.message)
            case "pair_invalid_claim":
                return pairingFailure(L10n.t("pair.error.invalid"), apiError.message)
            case "pair_no_session":
                return pairingFailure(L10n.t("pair.error.noSession"), apiError.message)
            case "pair_session_claimed":
                return pairingFailure(L10n.t("pair.error.claimed"), apiError.message)
            default:
                break
            }
        }
        if let status = apiError.statusCode {
            if status == 410 {
                return pairingFailure(L10n.t("pair.error.expired"), apiError.message)
            }
            if status == 429 {
                return pairingFailure(L10n.t("pair.error.rate"), apiError.message)
            }
            if status == 403 || status == 409 {
                return pairingFailure(L10n.t("pair.error.invalid"), apiError.message)
            }
            return pairingFailure(
                String(format: L10n.t("pair.error.httpStatus"), status),
                apiError.message
            )
        }
        if apiError.kind == .malformed {
            return pairingFailure(L10n.t("pair.error.invalid"), apiError.message)
        }
        return pairingFailure(L10n.t("pair.error.generic"), apiError.message)
    }

    private func mapPairingMeError(_ apiError: APIError) -> (String, String?) {
        if apiError.kind == .identity {
            return identityPairingFailure(apiError)
        }
        if let status = apiError.statusCode {
            if status == 401 || status == 403 {
                return pairingFailure(L10n.t("pair.error.me"), apiError.message)
            }
            return pairingFailure(
                String(format: L10n.t("pair.error.httpStatus"), status),
                apiError.message
            )
        }
        return pairingFailure(L10n.t("pair.error.me"), apiError.message)
    }

    // MARK: - Health

    private func startHealthLoop() {
        healthTask?.cancel()
        healthTask = Task { @MainActor in
            while !Task.isCancelled {
                await refreshHealth()
                try? await Task.sleep(nanoseconds: 10_000_000_000)
            }
        }
    }

    func refreshHealth() async {
        guard let profile = settings.activeProfile else {
            health = .unknown
            remoteOutputAllowed = false
            return
        }
        health = .checking
        do {
            let response = try await api.health(
                host: profile.host,
                port: profile.port,
                token: settings.token(for: profile.id)
            )
            health = response.ready ? .ready(model: response.model) : .loading
            let allowed = response.remoteOutputAllowed == true
            remoteOutputAllowed = allowed
            settings.remoteOutputGranted = allowed
            if !allowed && settings.outputDestination == "host" {
                settings.outputDestination = "phone"
                outputDestination = "phone"
            }
        } catch {
            if let apiError = error as? APIError,
               apiError.kind == .identity || apiError.kind == .unauthorized {
                settings.clearRemoteOutputGrant(for: profile.identity)
                remoteOutputAllowed = false
                outputDestination = settings.outputDestination
                health = .identityProblem(apiError.message)
            } else {
                health = .offline(error.localizedDescription)
                // Keep this profile's last remembered grant while unreachable.
                remoteOutputAllowed = settings.remoteOutputGranted
                if !remoteOutputAllowed && settings.outputDestination == "host" {
                    settings.outputDestination = "phone"
                    outputDestination = "phone"
                }
            }
        }
    }

    // MARK: - Housekeeping

    /// Switch the language of the app. The change takes effect at once.
    func setUiLanguage(_ tag: String) {
        settings.uiLanguage = tag
        L10n.setLanguage(tag)
        languageRevision += 1
    }

    /// Drop finished metadata and receipts older than the retention window.
    /// Transcripts and pending audio are never touched.
    func prune() {
        let days = settings.retentionDays
        guard days > 0 else { return }
        let cutoff = Int64(Date().timeIntervalSince1970 * 1000) - Int64(days) * 86_400_000
        store.pruneCompleted(cutoffMs: cutoff)
        transcripts.pruneReceipts(cutoffMs: cutoff)
        reload()
    }
}
