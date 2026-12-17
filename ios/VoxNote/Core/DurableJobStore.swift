import Foundation

/// One saved recording: the audio file plus its sidecar.
struct PendingItem {
    let file: URL
    let job: AudioJob
    var requestID: String { job.requestID }
    var createdAtMs: Int64 { job.createdAtMs }
    var destination: String { job.target.destination }
    var sizeBytes: Int64 {
        let attributes = try? FileManager.default.attributesOfItem(atPath: file.path)
        return (attributes?[.size] as? NSNumber)?.int64Value ?? 0
    }
}

/// Durable queue of recordings whose upload failed.
///
/// Everything the app records lives here as a file plus a JSON sidecar. The
/// sidecar is written atomically (temp file, then replace), so a crash can
/// never leave a half written job that the app would try to upload. Nothing
/// is ever silently deleted: a job is either completed, parked for retry, or
/// explicitly discarded by the user.
final class DurableJobStore {
    /// One upload at a time. The Android client has the same single lock.
    private let uploadLock = NSLock()
    private var uploading = false

    private let directory: URL
    private let fileManager = FileManager.default
    private let encoder: JSONEncoder = {
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .millisecondsSince1970
        return encoder
    }()
    private let decoder: JSONDecoder = {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .millisecondsSince1970
        return decoder
    }()

    init(directory: URL) {
        self.directory = directory
        try? fileManager.createDirectory(at: directory, withIntermediateDirectories: true)
        recoverInterruptedJobs()
    }

    /// Default location inside the app container.
    static func defaultStore() -> DurableJobStore {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return DurableJobStore(directory: base.appendingPathComponent("pending", isDirectory: true))
    }

    // MARK: - Paths

    private func metadataURL(for id: String) -> URL {
        directory.appendingPathComponent("job_\(id).json")
    }

    private func audioURL(for job: AudioJob) -> URL {
        directory.appendingPathComponent(job.audioName)
    }

    private func metadataFiles() -> [URL] {
        (try? fileManager.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil))?
            .filter { $0.lastPathComponent.hasPrefix("job_") && $0.pathExtension == "json" } ?? []
    }

    // MARK: - Recovery

    /// A job that was still recording when the app died becomes a parked
    /// job: its audio is kept and uploaded on the next pass.
    ///
    /// Anything else in the folder that has no sidecar is unreachable: the
    /// uploader only ever sees jobs it can read metadata for. Those files are
    /// removed so a crash cannot grow the store forever.
    private func recoverInterruptedJobs() {
        let sidecars = metadataFiles()
        for file in sidecars {
            guard var job = try? read(file) else { continue }
            if job.state == .recording {
                job.state = .pending
                write(job)
            }
        }

        let known = Set(sidecars.map { $0.deletingPathExtension().lastPathComponent })
        let all = (try? fileManager.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)) ?? []
        for file in all {
            let name = file.lastPathComponent
            guard name.hasPrefix("job_") else { continue }
            if file.pathExtension == "json" || file.pathExtension == "tmp" { continue }
            // A `.part` is always an interrupted copy.
            if file.pathExtension == "part" {
                try? fileManager.removeItem(at: file)
                continue
            }
            if !known.contains(file.deletingPathExtension().lastPathComponent) {
                try? fileManager.removeItem(at: file)
            }
        }
    }

    // MARK: - Creating jobs

    @discardableResult
    func beginRecording(
        target: JobTarget,
        displayName: String = "Voice recording",
        source: JobSource = .recording,
        meetingID: String? = nil,
        segmentIndex: Int? = nil
    ) throws -> PendingItem {
        let id = UUID().uuidString.lowercased()
        let job = AudioJob(
            requestID: id,
            createdAtMs: Int64(Date().timeIntervalSince1970 * 1000),
            audioName: "job_\(id).m4a",
            displayName: displayName,
            format: "m4a",
            target: target,
            state: .recording,
            response: nil,
            emittedPrefix: "",
            nextAttemptAtMs: 0,
            automaticRetry: true,
            error: nil,
            peakAmplitude: nil,
            source: source,
            meetingID: meetingID,
            segmentIndex: segmentIndex
        )
        write(job)
        let file = audioURL(for: job)
        if fileManager.fileExists(atPath: file.path) {
            try fileManager.removeItem(at: file)
        }
        fileManager.createFile(atPath: file.path, contents: nil)
        return PendingItem(file: file, job: job)
    }

    /// Copy a picked file into the durable store, keeping its container.
    ///
    /// Order matters: the bytes are copied to a `.part` file and only then
    /// moved into place and given a sidecar. A crash or a failed copy can
    /// therefore leave an orphan file, but never a job whose sidecar points
    /// at audio that does not exist.
    @discardableResult
    func importAudio(from source: URL, target: JobTarget) throws -> PendingItem {
        let id = UUID().uuidString.lowercased()
        let container = source.pathExtension.isEmpty ? "m4a" : source.pathExtension.lowercased()
        let job = AudioJob(
            requestID: id,
            createdAtMs: Int64(Date().timeIntervalSince1970 * 1000),
            audioName: "job_\(id).\(container)",
            displayName: source.lastPathComponent,
            format: container,
            target: target,
            state: .pending,
            response: nil,
            emittedPrefix: "",
            nextAttemptAtMs: 0,
            automaticRetry: true,
            error: nil,
            peakAmplitude: nil,
            source: .imported,
            meetingID: nil,
            segmentIndex: nil
        )
        let destination = audioURL(for: job)
        let temporary = destination.appendingPathExtension("part")
        try? fileManager.removeItem(at: temporary)
        do {
            try fileManager.copyItem(at: source, to: temporary)
            try fileManager.moveItem(at: temporary, to: destination)
        } catch {
            try? fileManager.removeItem(at: temporary)
            throw error
        }
        write(job)
        return PendingItem(file: destination, job: job)
    }

    // MARK: - Reading

    func get(_ id: String) -> PendingItem? {
        let file = metadataURL(for: id)
        guard fileManager.fileExists(atPath: file.path),
              let job = try? read(file) else { return nil }
        return PendingItem(file: audioURL(for: job), job: job)
    }

    /// Jobs that are waiting for an upload. Recording, completed and
    /// discarded jobs are not listed.
    func list() -> [PendingItem] {
        metadataFiles().compactMap { file in
            guard let job = try? read(file) else { return nil }
            switch job.state {
            case .complete, .discarded, .recording:
                return nil
            case .pending, .succeeded:
                return PendingItem(file: audioURL(for: job), job: job)
            }
        }.sorted { $0.createdAtMs < $1.createdAtMs }
    }

    // MARK: - State changes

    /// Called after the recorder stopped: make sure the bytes are on disk.
    func sealRecording(_ id: String) {
        guard let item = get(id), item.file.pathExtension.isEmpty == false else { return }
        let handle = try? FileHandle(forWritingTo: item.file)
        try? handle?.synchronize()
        try? handle?.close()
    }

    /// Retarget a recording that is still being captured. The destination
    /// picker can be changed while the user is still dictating, and the final
    /// upload must honour the value at Stop. Returns false once the job has
    /// left the recording state, which keeps parked and uploaded jobs frozen
    /// to the destination they were sent with.
    @discardableResult
    func setRecordingDestination(_ id: String, _ destination: String) -> Bool {
        guard var job = currentJob(id), job.state == .recording else { return false }
        let normalized = Self.normalizeDestination(destination)
        if job.target.destination == normalized { return true }
        job.target.destination = normalized
        write(job)
        return true
    }

    /// Change the destination of a parked recording (for example from Notes
    /// to Phone or PC). Refused once the job is recording, complete, discarded
    /// or already holds a host response awaiting local persistence.
    @discardableResult
    func retarget(_ id: String, _ destination: String) -> Bool {
        // Serialize with uploads/deletes: a destination change must not race
        // an in-flight process() writing its stale job copy.
        guard acquireUploadLock() else { return false }
        defer { releaseUploadLock() }
        guard var job = currentJob(id) else { return false }
        guard job.state != .recording, job.state != .complete, job.state != .discarded else {
            return false
        }
        let normalized = Self.normalizeDestination(destination)
        // Same destination is always allowed, including a job left in
        // .succeeded with a stored response by a crash; process() can finish it.
        if job.target.destination == normalized { return true }
        guard job.response == nil else { return false }
        job.target.destination = normalized
        job.automaticRetry = true
        job.nextAttemptAtMs = 0
        job.error = nil
        write(job)
        return true
    }

    static func normalizeDestination(_ value: String) -> String {
        switch value {
        case "host", "notes": return value
        default: return "phone"
        }
    }

    func park(_ id: String, message: String? = nil) {
        guard var job = currentJob(id), job.state != .complete, job.state != .discarded else { return }
        job.state = .pending
        job.error = message ?? job.error
        write(job)
    }

    func notePeakAmplitude(_ id: String, peak: Int) {
        guard var job = currentJob(id), job.state != .complete, job.state != .discarded else { return }
        if job.peakAmplitude == peak { return }
        job.peakAmplitude = peak
        write(job)
    }

    /// The user cancelled an unsubmitted recording.
    @discardableResult
    func discardRecording(_ id: String) -> Bool {
        guard var job = currentJob(id), job.state == .recording else { return false }
        job.state = .discarded
        job.automaticRetry = false
        job.response = nil
        job.emittedPrefix = ""
        job.error = nil
        job.nextAttemptAtMs = 0
        write(job)
        return true
    }

    /// Throw away every segment of one meeting that has not been sent yet.
    @discardableResult
    func discardMeeting(_ meetingID: String) -> Int {
        var discarded = 0
        for file in metadataFiles() {
            guard var job = try? read(file) else { continue }
            guard job.meetingID == meetingID else { continue }
            guard job.state != .complete, job.state != .discarded else { continue }
            job.state = .discarded
            job.automaticRetry = false
            job.response = nil
            job.emittedPrefix = ""
            job.error = nil
            job.nextAttemptAtMs = 0
            write(job)
            try? fileManager.removeItem(at: audioURL(for: job))
            discarded += 1
        }
        return discarded
    }

    /// The user deleted a saved recording.
    func delete(_ item: PendingItem) -> Bool {
        guard acquireUploadLock() else { return false }
        defer { releaseUploadLock() }
        try? fileManager.removeItem(at: item.file)
        try? fileManager.removeItem(at: metadataURL(for: item.requestID))
        return true
    }

    func deleteAll() -> Int {
        guard acquireUploadLock() else { return 0 }
        defer { releaseUploadLock() }
        let items = list()
        for item in items {
            try? fileManager.removeItem(at: item.file)
            try? fileManager.removeItem(at: metadataURL(for: item.requestID))
        }
        return items.count
    }

    /// Remove finished job metadata older than the cutoff. Pending audio is
    /// never touched.
    @discardableResult
    func pruneCompleted(cutoffMs: Int64) -> Int {
        var removed = 0
        let now = Date().timeIntervalSince1970 * 1000
        for file in metadataFiles() {
            let attributes = try? fileManager.attributesOfItem(atPath: file.path)
            let modified = (attributes?[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
            guard modified * 1000 <= cutoffMs else { continue }
            guard let job = try? read(file) else { continue }
            switch job.state {
            case .complete:
                try? fileManager.removeItem(at: file)
                removed += 1
            case .discarded:
                try? fileManager.removeItem(at: audioURL(for: job))
                try? fileManager.removeItem(at: file)
                removed += 1
            default:
                continue
            }
        }
        _ = now
        return removed
    }

    // MARK: - Uploading

    /// Send one job to the host and record the result locally.
    ///
    /// The same request id is reused on every attempt, so the host can
    /// recognise a duplicate and answer with the first result instead of
    /// transcribing twice.
    func process(
        item: PendingItem,
        api: APIClient,
        token: String,
        route: JobTarget,
        manual: Bool = false,
        persist: @escaping (AudioJob, String) async -> Void,
        onRetry: @escaping (Int, String) async -> Void = { _, _ in }
    ) async -> TranscriptionOutcome {
        guard acquireUploadLock() else { return .busy }
        defer { releaseUploadLock() }

        guard var job = currentJob(item.requestID) else {
            return fileManager.fileExists(atPath: item.file.path)
                ? .retained(message: "Recording metadata is missing - audio retained")
                : .alreadyCompleted
        }
        if job.state == .complete || job.state == .discarded { return .alreadyCompleted }

        if job.response == nil {
            let now = Int64(Date().timeIntervalSince1970 * 1000)
            if job.nextAttemptAtMs > now || (!manual && !job.automaticRetry) {
                return .retained(message: job.error ?? "Saved for retry")
            }
            // Never send a credential to a host this job does not belong to.
            guard !token.isEmpty,
                  job.target.hostIdentity != "unpaired",
                  route.hostIdentity == job.target.hostIdentity else {
                return .retained(message: "Pairing changed or missing - audio retained for the original host")
            }
            let host = (route.host == job.target.host || job.target.routeAliases.contains(route.host))
                ? route.host : job.target.host
            guard !host.isEmpty else {
                return .retained(message: "Original host is not configured - audio retained")
            }
            let audio = audioURL(for: job)
            guard fileManager.fileExists(atPath: audio.path),
                  ((try? fileManager.attributesOfItem(atPath: audio.path))?[.size] as? NSNumber)?.int64Value ?? 0 > 0 else {
                job.state = .pending
                job.automaticRetry = false
                job.error = "Audio is missing or empty - retained for review"
                write(job)
                return .retained(message: job.error ?? "Audio is missing or empty - retained for review")
            }

            job.state = .pending
            write(job)

            var response: ASRResponse?
            for attempt in 1...RetryPolicy.maxAttempts {
                do {
                    response = try await api.transcribe(
                        audio: audio,
                        plan: job.uploadPlan,
                        token: token,
                        host: host,
                        port: job.target.port,
                        destination: job.target.destination,
                        textFilters: job.target.textFilters,
                        requestID: job.requestID
                    )
                    break
                } catch let error as APIError {
                    let pause = RetryPolicy.delayMs(
                        attempt: attempt,
                        retryAfterSeconds: error.retryAfterSeconds
                    )
                    job.automaticRetry = RetryPolicy.isRetryable(error)
                    job.nextAttemptAtMs = Int64(Date().timeIntervalSince1970 * 1000) + pause
                    job.error = error.message
                    write(job)
                    guard RetryPolicy.isRetryable(error),
                          attempt < RetryPolicy.maxAttempts,
                          pause <= RetryPolicy.maxForegroundWaitMs else {
                        return .retained(message: error.message)
                    }
                    await onRetry(attempt, error.message)
                    try? await Task.sleep(nanoseconds: UInt64(pause) * 1_000_000)
                } catch {
                    job.automaticRetry = true
                    job.error = error.localizedDescription
                    write(job)
                    return .retained(message: error.localizedDescription)
                }
            }

            guard let response else {
                return .retained(message: "Audio retained")
            }
            job.state = .succeeded
            job.response = response
            job.error = nil
            write(job)
        }

        guard let response = job.response else { return .retained(message: "Audio retained") }
        let text = response.text.trimmingCharacters(in: .whitespacesAndNewlines)
        if !text.isEmpty {
            await persist(job, text)
        }
        job.state = .complete
        job.response = nil
        job.emittedPrefix = ""
        write(job)
        // The bytes are released only after the local acknowledgement.
        try? fileManager.removeItem(at: audioURL(for: job))
        return text.isEmpty ? .noSpeech : .completed(response)
    }

    // MARK: - Sidecar IO

    private func currentJob(_ id: String) -> AudioJob? {
        guard let job = try? read(metadataURL(for: id)) else { return nil }
        return job
    }

    private func read(_ file: URL) throws -> AudioJob {
        let data = try Data(contentsOf: file)
        return try decoder.decode(AudioJob.self, from: data)
    }

    /// Write the sidecar atomically: a crash leaves either the old file or
    /// the new one, never a truncated one.
    private func write(_ job: AudioJob) {
        let destination = metadataURL(for: job.requestID)
        let temporary = directory.appendingPathComponent(".\(job.requestID).\(UUID().uuidString).tmp")
        guard let data = try? encoder.encode(job) else { return }
        do {
            try data.write(to: temporary, options: .atomic)
            if fileManager.fileExists(atPath: destination.path) {
                _ = try fileManager.replaceItemAt(destination, withItemAt: temporary)
            } else {
                try fileManager.moveItem(at: temporary, to: destination)
            }
        } catch {
            try? fileManager.removeItem(at: temporary)
        }
    }

    // MARK: - Upload lock

    private func acquireUploadLock() -> Bool {
        uploadLock.lock()
        defer { uploadLock.unlock() }
        if uploading { return false }
        uploading = true
        return true
    }

    private func releaseUploadLock() {
        uploadLock.lock()
        uploading = false
        uploadLock.unlock()
    }
}
