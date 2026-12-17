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
    }

    enum NoteState: Equatable {
        case idle
        case recording
        case uploading
    }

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

    init(settings: SettingsStore = SettingsStore()) {
        self.settings = settings
        self.api = APIClient()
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

    // MARK: - Pairing

    func pair(pin: String, host: String, port: Int, name: String) async -> Result<Void, Error> {
        do {
            let response = try await api.pair(
                pin: pin,
                deviceName: name,
                host: host,
                port: port
            )
            settings.addProfile(
                name: name.isEmpty ? host : name,
                host: host,
                port: port,
                deviceName: name,
                token: response.token
            )
            await refreshHealth()
            return .success(())
        } catch {
            return .failure(error)
        }
    }

    func disconnect() {
        guard let profile = settings.activeProfile else { return }
        settings.clearToken(for: profile.id)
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
            let allowed = response.remoteOutputAllowed ?? true
            remoteOutputAllowed = allowed
            settings.remoteOutputGranted = allowed
            if !allowed && settings.outputDestination == "host" {
                settings.outputDestination = "phone"
                outputDestination = "phone"
            }
        } catch {
            health = .offline(error.localizedDescription)
            // Keep this profile's last remembered grant while unreachable.
            remoteOutputAllowed = settings.remoteOutputGranted
            if !remoteOutputAllowed && settings.outputDestination == "host" {
                settings.outputDestination = "phone"
                outputDestination = "phone"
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
