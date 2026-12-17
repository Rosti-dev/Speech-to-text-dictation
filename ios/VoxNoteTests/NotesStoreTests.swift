import XCTest
@testable import VoxNote

final class NotesStoreTests: XCTestCase {
    private var directory: URL!

    override func setUpWithError() throws {
        try super.setUpWithError()
        directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("voxnote-notes-tests-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: directory)
        directory = nil
        try super.tearDownWithError()
    }

    func testNotesPersistAcrossAReload() throws {
        let first = NotesStore(directory: directory)
        first.add(text: "first note")
        first.add(text: "second note")
        XCTAssertEqual(first.entries.map { $0.text }, ["second note", "first note"])

        let second = NotesStore(directory: directory)
        XCTAssertEqual(second.entries.map { $0.text }, ["second note", "first note"])
    }

    func testUpdateKeepsTheIdAndUpdatesTheText() throws {
        let store = NotesStore(directory: directory)
        let note = try XCTUnwrap(store.add(text: "draft"))
        XCTAssertTrue(store.update(id: note.id, text: "  final  ", title: "Headline"))
        let updated = try XCTUnwrap(store.entries.first)
        XCTAssertEqual(updated.id, note.id)
        XCTAssertEqual(updated.text, "final")
        XCTAssertEqual(updated.title, "Headline")
        XCTAssertGreaterThanOrEqual(updated.updatedAtMs, note.createdAtMs)
    }

    func testDeleteAndClearOnlyRemoveWhatTheyShould() throws {
        let store = NotesStore(directory: directory)
        let first = try XCTUnwrap(store.add(text: "a"))
        store.add(text: "b")
        store.delete(id: first.id)
        XCTAssertEqual(store.entries.map { $0.text }, ["b"])
        store.clearAll()
        XCTAssertTrue(store.entries.isEmpty)
    }

    func testBlankNotesAreRejected() throws {
        let store = NotesStore(directory: directory)
        XCTAssertNil(store.add(text: "  \n "))
        let note = try XCTUnwrap(store.add(text: "body"))
        XCTAssertFalse(store.update(id: note.id, text: "   "))
    }

    func testSourceJobIDMakesCrashReplayIdempotent() throws {
        let store = NotesStore(directory: directory)
        let first = try XCTUnwrap(store.add(text: "hello", sourceJobID: "job-1"))
        let replay = try XCTUnwrap(store.add(text: "hello", sourceJobID: "job-1"))
        XCTAssertEqual(first.id, replay.id)
        XCTAssertEqual(store.entries.count, 1)
        // A different job with the same text is still a separate note.
        XCTAssertNotNil(store.add(text: "hello", sourceJobID: "job-2"))
        XCTAssertEqual(store.entries.count, 2)
    }

    func testExportIsOldestFirstAndMarksEdits() {
        let notes = [
            NoteEntry(id: 2, text: "newer", createdAtMs: 2_000, updatedAtMs: 2_000, title: "Second"),
            NoteEntry(id: 1, text: "older", createdAtMs: 1_000, updatedAtMs: 3_000, title: "")
        ]
        let text = buildNotesMarkdown(notes: notes, exportedAtMs: 10_000, zone: TimeZone(identifier: "UTC")!)
        XCTAssertLessThan(text.range(of: "older")!.lowerBound, text.range(of: "newer")!.lowerBound)
        XCTAssertTrue(text.contains("_Edited:"))
        XCTAssertTrue(text.contains("- Second"))
        XCTAssertTrue(text.contains("Exported:"))
    }

    func testEmptyExportStillHasAHeader() {
        let text = buildNotesMarkdown(notes: [], exportedAtMs: 0, zone: TimeZone(identifier: "UTC")!)
        XCTAssertTrue(text.hasPrefix("# VoxNote notes"))
        XCTAssertTrue(text.contains("No notes."))
    }
}

final class SettingsStoreTests: XCTestCase {
    private func store() -> (SettingsStore, UserDefaults) {
        let name = "voxnote-settings-tests-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: name)!
        return (SettingsStore(defaults: defaults), defaults)
    }

    func testOutputDestinationSupportsNotesAndHostFallsBackWithoutGrant() {
        let (settings, _) = store()
        settings.outputDestination = "notes"
        XCTAssertEqual(settings.outputDestination, "notes")
        XCTAssertEqual(settings.effectiveOutputDestination, "notes")

        settings.outputDestination = "host"
        settings.remoteOutputGranted = false
        XCTAssertEqual(settings.effectiveOutputDestination, "phone")

        settings.remoteOutputGranted = true
        XCTAssertEqual(settings.effectiveOutputDestination, "host")
        XCTAssertEqual(settings.currentTarget().destination, "host")
    }

    func testPauseMediaDefaultsOnAndCanBeTurnedOff() {
        let (settings, _) = store()
        XCTAssertTrue(settings.pauseMediaWhileRecording)
        settings.pauseMediaWhileRecording = false
        XCTAssertFalse(settings.pauseMediaWhileRecording)
    }

    func testRemoteOutputGrantIsPerHostProfile() throws {
        let name = "voxnote-settings-tests-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: name)!
        let a = HostProfile(id: "a", name: "A", host: "192.0.2.1", port: 9000, deviceName: "", identity: "id-a")
        let b = HostProfile(id: "b", name: "B", host: "192.0.2.2", port: 9000, deviceName: "", identity: "id-b")
        defaults.set(try JSONEncoder().encode([a, b]), forKey: "host_profiles")
        defaults.set("a", forKey: "active_host_profile")
        let settings = SettingsStore(defaults: defaults)
        settings.remoteOutputGranted = true
        XCTAssertTrue(settings.remoteOutputGranted)
        defaults.set("b", forKey: "active_host_profile")
        XCTAssertFalse(settings.remoteOutputGranted)
        settings.outputDestination = "host"
        XCTAssertEqual(settings.effectiveOutputDestination, "phone")
    }
}
