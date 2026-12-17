import AVFoundation
import Foundation

/// Long-form meeting recorder.
///
/// The same shape as the Android client: a meeting is cut into segments, each
/// segment is a durable job with its own request id, and the segments are
/// uploaded independently with the patient client. A failure costs one
/// segment, not the meeting.
///
/// The recorder is owned by the app, not by a view, so it keeps running while
/// the app is backgrounded and the screen is locked (the `audio` background
/// mode keeps the session alive). iOS still terminates the app under memory
/// pressure, and a force quit always stops the recording.
final class MeetingRecorder: ObservableObject {
    enum Status: Equatable {
        case idle
        case recording
        case paused
        case finishing
        case failed(String)
    }

    @Published private(set) var status: Status = .idle
    @Published private(set) var elapsedSeconds: Int = 0
    @Published private(set) var level: Float = 0
    @Published private(set) var segmentCount: Int = 0
    @Published private(set) var transcript: String = ""

    let store: DurableJobStore
    private let api: APIClient
    private let recorder = AudioRecorder()
    private let token: () -> String
    private let target: () -> JobTarget
    /// Called with the transcript of a finished segment. Set after
    /// construction, because the owner is not fully initialized while the
    /// recorder is being built.
    var persist: (AudioJob, String) async -> Void = { _, _ in }
    /// Set by AppState while a dictation or voice note owns the microphone,
    /// so a meeting cannot start a second recorder on the same session.
    var externalRecordingActive: Bool = false
    private let segmentSeconds: () -> Int
    private let pauseMedia: () -> Bool

    private var currentItem: PendingItem?
    private var meetingID: String = ""
    private var segmentIndex = 0
    private var ticker: Timer?
    private var startedAt: Date?
    private var isStopping = false

    init(
        store: DurableJobStore,
        api: APIClient,
        token: @escaping () -> String,
        target: @escaping () -> JobTarget,
        segmentSeconds: @escaping () -> Int,
        pauseMedia: @escaping () -> Bool = { true }
    ) {
        self.store = store
        self.api = api
        self.token = token
        self.target = target
        self.segmentSeconds = segmentSeconds
        self.pauseMedia = pauseMedia
    }

    var isActive: Bool { status == .recording || status == .paused }

    // MARK: - Control

    @discardableResult
    func start() -> Bool {
        guard !isActive else { return false }
        guard !externalRecordingActive else {
            status = .failed("Another recording is already active")
            return false
        }
        isStopping = false
        meetingID = UUID().uuidString.lowercased()
        segmentIndex = 0
        segmentCount = 0
        transcript = ""
        elapsedSeconds = 0
        guard openSegment() else {
            status = .failed("Could not start the recording")
            return false
        }
        status = .recording
        startedAt = Date()
        startTicker()
        return true
    }

    func pause() {
        guard status == .recording else { return }
        recorder.pause()
        status = .paused
    }

    func resume() {
        guard status == .paused else { return }
        recorder.resume()
        status = .recording
    }

    func stop() {
        guard isActive else { return }
        isStopping = true
        ticker?.invalidate()
        ticker = nil
        closeSegment()
        status = .finishing
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 300_000_000)
            self.status = .idle
            self.level = 0
        }
    }

    /// Throw the meeting away. Segments that already reached the host stay in
    /// History; everything still queued is deleted.
    func discard() {
        guard isActive else { return }
        isStopping = true
        ticker?.invalidate()
        ticker = nil
        currentItem = nil
        store.discardMeeting(meetingID)
        recorder.stopQuietly()
        status = .idle
        level = 0
        elapsedSeconds = 0
        segmentCount = 0
        transcript = ""
    }

    // MARK: - Segments

    private func openSegment() -> Bool {
        let item: PendingItem
        do {
            item = try store.beginRecording(
                target: target(),
                displayName: "Meeting segment \(segmentIndex + 1)",
                source: .meeting,
                meetingID: meetingID,
                segmentIndex: segmentIndex
            )
        } catch {
            return false
        }
        do {
            recorder.pauseMedia = pauseMedia()
            try recorder.start(url: item.file)
        } catch {
            store.discardRecording(item.requestID)
            return false
        }
        currentItem = item
        segmentIndex += 1
        segmentCount = segmentIndex
        return true
    }

    private func closeSegment() {
        guard let item = currentItem else { return }
        currentItem = nil
        if recorder.isPaused { recorder.resume() }
        let url = recorder.stop()
        store.sealRecording(item.requestID)
        guard let url, FileManager.default.fileExists(atPath: url.path) else { return }
        Task { @MainActor in
            await upload(item)
        }
    }

    private func upload(_ item: PendingItem) async {
        let outcome = await store.process(
            item: item,
            api: api,
            token: token(),
            route: target(),
            persist: persist
        )
        if case .completed(let response) = outcome {
            let text = response.text.trimmingCharacters(in: .whitespacesAndNewlines)
            if !text.isEmpty {
                transcript = transcript.isEmpty ? text : transcript + "\n" + text
            }
        }
    }

    // MARK: - Ticker

    private func startTicker() {
        ticker?.invalidate()
        ticker = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            guard let self else { return }
            self.level = self.recorder.currentLevel()
            if let startedAt = self.startedAt {
                self.elapsedSeconds = Int(Date().timeIntervalSince(startedAt))
            }
            let limit = max(30, self.segmentSeconds())
            if self.elapsedSeconds >= limit && self.currentItem != nil && self.status == .recording {
                self.closeSegment()
                if !self.openSegment() {
                    self.status = .failed("The recording stopped unexpectedly")
                    self.ticker?.invalidate()
                }
            }
        }
    }
}
