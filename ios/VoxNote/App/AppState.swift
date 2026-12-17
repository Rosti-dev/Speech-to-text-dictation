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

    @Published var dictationState: DictationState = .idle
    @Published var liveText: String = ""
    @Published var health: HealthState = .unknown
    @Published var history: [TranscriptEntry] = []
    @Published var pendingJobs: [PendingItem] = []
    @Published var statusMessage: String?
    /// Bumped whenever the UI language changes. The app view uses it as the
    /// `.id()` of the root, which rebuilds every screen so the new strings
    /// appear immediately.
    @Published var languageRevision = 0

    let settings: SettingsStore
    let api: APIClient
    let store: DurableJobStore
    let transcripts: TranscriptStore
    let meeting: MeetingRecorder

    private let recorder = AudioRecorder()
    private var currentItem: PendingItem?
    private var uploadTask: Task<Void, Never>?
    private var healthTask: Task<Void, Never>?

    init(settings: SettingsStore = SettingsStore()) {
        self.settings = settings
        self.api = APIClient()
        self.store = DurableJobStore.defaultStore()
        self.transcripts = TranscriptStore.defaultStore()
        self.meeting = MeetingRecorder(
            store: store,
            api: api,
            token: { [settings] in settings.activeToken() },
            target: { [settings] in settings.currentTarget() },
            segmentSeconds: { [settings] in settings.meetingSegmentSeconds }
        )
        // Assigned after initialization: `self` cannot be captured in a
        // closure while the stored properties are still being set up.
        meeting.persist = { [weak self] job, text in
            await self?.persistTranscript(job: job, text: text)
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
            case .completed:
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

    private func persistTranscript(job: AudioJob, text: String) async {
        transcripts.append(
            text: text,
            language: settings.transcriptionLanguage,
            deviceName: settings.deviceName,
            jobID: job.requestID,
            groupID: job.meetingID
        )
        reload()
    }

    // MARK: - Dictation

    func startDictation() {
        guard dictationState != .recording else { return }
        do {
            let item = try store.beginRecording(target: settings.currentTarget())
            try recorder.start(url: item.file)
            currentItem = item
            dictationState = .recording
            liveText = ""
        } catch {
            dictationState = .failed(error.localizedDescription)
        }
    }

    /// Change where dictation is delivered. A recording that is still open is
    /// retargeted immediately; once Stop has been pressed the job keeps the
    /// destination it had at Stop, so a parked job never changes route.
    func setOutputDestination(_ value: String) {
        settings.outputDestination = value
        if dictationState == .recording, let item = currentItem {
            store.setRecordingDestination(item.requestID, value)
        }
    }

    func stopDictation() {
        guard dictationState == .recording, let item = currentItem else { return }
        currentItem = nil
        dictationState = .uploading
        let url = recorder.stop()
        store.sealRecording(item.requestID)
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
                UIPasteboard.general.string = response.text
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
        dictationState = .idle
        liveText = ""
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
            let response = try await api.health(host: profile.host, port: profile.port)
            health = response.ready ? .ready(model: response.model) : .loading
        } catch {
            health = .offline(error.localizedDescription)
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
