import Foundation

/// The dictation history.
///
/// Stored as an append-only JSONL file so that one new transcript is a
/// single small append instead of a rewrite of the whole history. A receipt
/// file records the job ids that were already written, so a retry after a
/// crash cannot produce the same transcript twice.
final class TranscriptStore {
    private let file: URL
    private let receipts: URL
    private let fileManager = FileManager.default
    private let lock = NSLock()

    private var entriesCache: [TranscriptEntry] = []
    private var jobIDs: Set<String> = []
    private var receiptIDs: Set<String> = []
    private var nextID: Int64 = 0

    /// Newest first.
    private(set) var entries: [TranscriptEntry] = []

    init(directory: URL) {
        let base = directory
        try? fileManager.createDirectory(at: base, withIntermediateDirectories: true)
        file = base.appendingPathComponent("history.jsonl")
        receipts = base.appendingPathComponent("history_job_receipts.jsonl")
        load()
    }

    static func defaultStore() -> TranscriptStore {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return TranscriptStore(directory: base.appendingPathComponent("history", isDirectory: true))
    }

    // MARK: - Loading

    private func load() {
        lock.lock()
        defer { lock.unlock() }
        entriesCache = []
        jobIDs = []
        receiptIDs = []
        nextID = 0

        if let text = try? String(contentsOf: file, encoding: .utf8) {
            for line in text.split(separator: "\n") {
                guard let data = line.data(using: .utf8),
                      let entry = try? JSONDecoder().decode(TranscriptEntry.self, from: data) else { continue }
                entriesCache.append(entry)
                if let jobID = entry.jobID { jobIDs.insert(jobID) }
                nextID = max(nextID, entry.id)
            }
        }
        // The file is oldest first; the UI wants newest first.
        entriesCache.reverse()
        entries = entriesCache

        if let text = try? String(contentsOf: receipts, encoding: .utf8) {
            for line in text.split(separator: "\n") {
                guard let id = parseReceipt(line) else { continue }
                receiptIDs.insert(id)
                jobIDs.insert(id)
            }
        }
    }

    // MARK: - Writing

    /// Append one transcript. Appending the same job id twice is a no-op.
    func append(text: String, language: String, deviceName: String, jobID: String?, groupID: String? = nil) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }

        lock.lock()
        defer { lock.unlock() }

        if let jobID, jobIDs.contains(jobID) {
            ensureReceipt(jobID)
            return
        }

        let now = Int64(Date().timeIntervalSince1970 * 1000)
        if nextID == 0 { nextID = now }
        nextID += 1
        let entry = TranscriptEntry(
            id: nextID,
            text: trimmed,
            createdAtMs: now,
            language: language,
            deviceName: deviceName,
            jobID: jobID,
            groupID: groupID
        )
        appendLine(entry)
        entries.insert(entry, at: 0)
        if let jobID {
            jobIDs.insert(jobID)
            ensureReceipt(jobID)
        }
    }

    func delete(_ id: Int64) {
        lock.lock()
        defer { lock.unlock() }
        guard let entry = entries.first(where: { $0.id == id }) else { return }
        if let jobID = entry.jobID { ensureReceipt(jobID) }
        entries.removeAll { $0.id == id }
        rewrite(entries)
    }

    func clearAll() {
        lock.lock()
        defer { lock.unlock() }
        for id in jobIDs { ensureReceipt(id) }
        entries = []
        try? Data().write(to: file)
    }

    /// Remove receipts older than the cutoff. A receipt is kept while a
    /// History entry still references its job, so clearing History can never
    /// cause a duplicate transcript.
    @discardableResult
    func pruneReceipts(cutoffMs: Int64) -> Int {
        lock.lock()
        defer { lock.unlock() }
        guard fileManager.fileExists(atPath: receipts.path) else { return 0 }
        let referenced = Set(entries.compactMap { $0.jobID })
        var kept: [String] = []
        if let text = try? String(contentsOf: receipts, encoding: .utf8) {
            for line in text.split(separator: "\n") {
                guard let id = parseReceipt(line) else { continue }
                if referenced.contains(id) || id.createdAtMs >= cutoffMs { kept.append(id) }
            }
        }
        writeReceipts(kept)
        receiptIDs = Set(kept)
        return kept.count
    }

    // MARK: - Helpers

    private func appendLine(_ entry: TranscriptEntry) {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.withoutEscapingSlashes]
        guard var data = try? encoder.encode(entry) else { return }
        data.append(0x0A)   // newline

        // The file must exist before a write handle can be opened, otherwise
        // the very first transcript would be lost.
        if !fileManager.fileExists(atPath: file.path) {
            fileManager.createFile(atPath: file.path, contents: nil)
        }
        guard let handle = try? FileHandle(forWritingTo: file) else { return }
        defer { try? handle.close() }

        if let existing = try? Data(contentsOf: file), !existing.isEmpty, existing.last != 0x0A {
            handle.seekToEndOfFile()
            handle.write(Data([0x0A]))
        }
        handle.seekToEndOfFile()
        handle.write(data)
        try? handle.synchronize()
    }

    private func rewrite(_ list: [TranscriptEntry]) {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.withoutEscapingSlashes]
        var data = Data()
        // The file is oldest first.
        for entry in list.reversed() {
            guard var line = try? encoder.encode(entry) else { continue }
            line.append(0x0A)
            data.append(line)
        }
        try? data.write(to: file, options: .atomic)
    }

    private func ensureReceipt(_ jobID: String) {
        guard !receiptIDs.contains(jobID) else { return }
        receiptIDs.insert(jobID)
        if let handle = try? FileHandle(forWritingTo: receipts) {
            defer { try? handle.close() }
            handle.seekToEndOfFile()
            handle.write(Data("\(jobID)\n".utf8))
            try? handle.synchronize()
        } else {
            try? Data("\(jobID)\n".utf8).write(to: receipts)
        }
    }

    private func writeReceipts(_ kept: [String]) {
        var data = Data()
        for id in kept { data.append(Data("\(id)\n".utf8)) }
        try? data.write(to: receipts, options: .atomic)
    }

    /// A receipt is a job id and the time it was written.
    private func parseReceipt(_ line: String) -> Receipt? {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        if let data = trimmed.data(using: .utf8),
           let decoded = try? JSONDecoder().decode(Receipt.self, from: data) {
            return decoded
        }
        // Legacy receipts are plain job ids with no timestamp.
        return Receipt(id: trimmed, createdAtMs: 0)
    }

    private struct Receipt: Codable {
        var id: String
        var createdAtMs: Int64
    }
}

/// Group the history for display: entries that share a meeting id become one
/// card, in chronological order.
enum HistoryGrouping {
    enum Item: Identifiable {
        case single(TranscriptEntry)
        case group(id: String, entries: [TranscriptEntry])

        var id: String {
            switch self {
            case .single(let entry): return "entry_\(entry.id)"
            case .group(let id, _): return "group_\(id)"
            }
        }
    }

    static func build(_ entries: [TranscriptEntry]) -> [Item] {
        var result: [Item] = []
        var handled: Set<String> = []
        for entry in entries {
            guard let groupID = entry.groupID else {
                result.append(.single(entry))
                continue
            }
            guard handled.insert(groupID).inserted else { continue }
            let parts = entries.filter { $0.groupID == groupID }.sorted { $0.id < $1.id }
            result.append(.group(id: groupID, entries: parts))
        }
        return result
    }
}
