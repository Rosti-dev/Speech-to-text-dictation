import Foundation

/// Local plain-text notes, stored as JSONL in Application Support.
///
/// Notes are deliberately local-only: no sync, no background work. The whole
/// list lives in memory and is rewritten on edit; appends are flushed at once
/// so a crash loses at most the note being written.
final class NotesStore {
    private let directory: URL
    private let file: URL
    private let fileManager = FileManager.default
    private let lock = NSLock()
    private var nextID: Int64 = 0

    /// Newest first.
    private(set) var entries: [NoteEntry] = []

    init(directory: URL) {
        self.directory = directory
        self.file = directory.appendingPathComponent("notes.jsonl")
        try? fileManager.createDirectory(at: directory, withIntermediateDirectories: true)
        load()
    }

    static func defaultStore() -> NotesStore {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return NotesStore(directory: base.appendingPathComponent("notes", isDirectory: true))
    }

    // MARK: - Loading

    private func load() {
        lock.lock()
        defer { lock.unlock() }
        entries = []
        nextID = 0
        guard let text = try? String(contentsOf: file, encoding: .utf8) else { return }
        let decoder = JSONDecoder()
        for line in text.split(separator: "\n") {
            guard let data = line.data(using: .utf8),
                  let entry = try? decoder.decode(NoteEntry.self, from: data) else { continue }
            entries.append(entry)
            nextID = max(nextID, entry.id)
        }
        entries.reverse()
        let now = Int64(Date().timeIntervalSince1970 * 1000)
        nextID = max(nextID, now)
    }

    // MARK: - Mutations

    /// Adds a note and returns it, or nil when the body is blank.
    /// A non-nil [sourceJobID] makes crash replay idempotent: a note already
    /// created by the same upload request is returned instead of duplicated.
    @discardableResult
    func add(text: String, title: String = "", sourceJobID: String? = nil) -> NoteEntry? {
        let body = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !body.isEmpty else { return nil }
        lock.lock()
        defer { lock.unlock() }
        if let sourceJobID,
           let existing = entries.first(where: { $0.sourceJobID == sourceJobID }) {
            return existing
        }
        let now = Int64(Date().timeIntervalSince1970 * 1000)
        if nextID == 0 { nextID = now }
        nextID += 1
        let entry = NoteEntry(
            id: nextID,
            text: body,
            createdAtMs: now,
            updatedAtMs: now,
            title: title.trimmingCharacters(in: .whitespacesAndNewlines),
            sourceJobID: sourceJobID
        )
        appendLine(entry)
        entries.insert(entry, at: 0)
        return entry
    }

    /// Replaces the text and optional headline of [id]; returns false when
    /// the note does not exist or the new body is blank.
    @discardableResult
    func update(id: Int64, text: String, title: String = "") -> Bool {
        let body = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !body.isEmpty else { return false }
        let cleanTitle = title.trimmingCharacters(in: .whitespacesAndNewlines)
        lock.lock()
        defer { lock.unlock() }
        guard let index = entries.firstIndex(where: { $0.id == id }) else { return false }
        let existing = entries[index]
        if existing.text == body && existing.title == cleanTitle { return true }
        let updated = NoteEntry(
            id: existing.id,
            text: body,
            createdAtMs: existing.createdAtMs,
            updatedAtMs: Int64(Date().timeIntervalSince1970 * 1000),
            title: cleanTitle,
            sourceJobID: existing.sourceJobID
        )
        entries[index] = updated
        rewrite(entries)
        return true
    }

    func delete(id: Int64) {
        lock.lock()
        defer { lock.unlock() }
        let before = entries.count
        entries.removeAll { $0.id == id }
        if entries.count != before { rewrite(entries) }
    }

    func clearAll() {
        lock.lock()
        defer { lock.unlock() }
        entries = []
        try? Data().write(to: file, options: .atomic)
    }

    /// Markdown snapshot for sharing/exporting. Safe to call from the UI.
    func exportText(exportedAtMs: Int64 = Int64(Date().timeIntervalSince1970 * 1000)) -> String {
        lock.lock()
        let snapshot = entries
        lock.unlock()
        return buildNotesMarkdown(notes: snapshot, exportedAtMs: exportedAtMs)
    }

    // MARK: - File IO

    private func appendLine(_ entry: NoteEntry) {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.withoutEscapingSlashes]
        guard var data = try? encoder.encode(entry) else { return }
        data.append(0x0A)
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

    private func rewrite(_ newestFirst: [NoteEntry]) {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.withoutEscapingSlashes]
        var data = Data()
        for entry in newestFirst.reversed() {
            guard var line = try? encoder.encode(entry) else { continue }
            line.append(0x0A)
            data.append(line)
        }
        try? data.write(to: file, options: .atomic)
    }
}

/// Markdown for "share/export all notes". Kept pure so it can be tested
/// without touching the file system.
func buildNotesMarkdown(
    notes: [NoteEntry],
    exportedAtMs: Int64,
    zone: TimeZone = .current
) -> String {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.timeZone = zone
    formatter.dateFormat = "yyyy-MM-dd HH:mm"
    func stamp(_ ms: Int64) -> String {
        formatter.string(from: Date(timeIntervalSince1970: Double(ms) / 1000))
    }

    var out = "# VoxNote notes\n\n"
    out += "Exported: " + stamp(exportedAtMs) + "\n\n"
    if notes.isEmpty {
        out += "No notes.\n"
        return out
    }
    let sorted = notes.sorted { $0.createdAtMs < $1.createdAtMs }
    for note in sorted {
        let title = note.title.trimmingCharacters(in: .whitespacesAndNewlines)
        let heading = title.isEmpty ? stamp(note.createdAtMs) : stamp(note.createdAtMs) + " - " + title
        out += "## " + heading + "\n\n"
        out += note.text.trimmingCharacters(in: .whitespacesAndNewlines) + "\n\n"
        if note.updatedAtMs != note.createdAtMs {
            out += "_Edited: " + stamp(note.updatedAtMs) + "_\n\n"
        }
        out += "---\n\n"
    }
    return out
}
