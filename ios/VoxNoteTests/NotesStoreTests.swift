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

    func testClearRemoteOutputGrantPreservesNotesAndFallsBackFromHost() throws {
        let name = "voxnote-settings-tests-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: name)!
        let settings = SettingsStore(defaults: defaults)
        defer { defaults.removePersistentDomain(forName: name) }

        let profile = HostProfile(
            id: "p",
            name: "P",
            host: "192.0.2.1",
            port: 9000,
            deviceName: "",
            identity: "id-grant"
        )
        defaults.set(try JSONEncoder().encode([profile]), forKey: "host_profiles")
        defaults.set("p", forKey: "active_host_profile")

        settings.outputDestination = "notes"
        settings.remoteOutputGranted = true
        XCTAssertTrue(settings.remoteOutputGranted)
        XCTAssertNotNil(defaults.object(forKey: "remote_output_granted_id-grant"))
        settings.clearRemoteOutputGrant(for: "id-grant")
        XCTAssertEqual(settings.outputDestination, "notes")
        XCTAssertFalse(settings.remoteOutputGranted)
        XCTAssertNil(defaults.object(forKey: "remote_output_granted_id-grant"))

        settings.outputDestination = "host"
        settings.remoteOutputGranted = true
        XCTAssertTrue(settings.remoteOutputGranted)
        settings.clearRemoteOutputGrant(for: "id-grant")
        XCTAssertEqual(settings.outputDestination, "phone")
        XCTAssertFalse(settings.remoteOutputGranted)
        XCTAssertNil(defaults.object(forKey: "remote_output_granted_id-grant"))
    }

    func testDiscardLegacyProfilesKeepsOnlyCompletePairingV3Profiles() throws {
        let name = "voxnote-settings-tests-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: name)!
        let settings = SettingsStore(defaults: defaults)

        let validID = "valid-\(UUID().uuidString.lowercased())"
        let httpID = "http-\(UUID().uuidString.lowercased())"
        let legacyID = "legacy-\(UUID().uuidString.lowercased())"
        let ipv6ID = "ipv6-\(UUID().uuidString.lowercased())"
        let certBase64 = "MIIBUzCB+aADAgECAhASNFZ4kKvN7xI0VniQq83vMAoGCCqGSM49BAMCMB0xGzAZBgNVBAMMEnZveG5vdGUtdGVzdC12YWxpZDAeFw0yMDAxMDEwMDAwMDBaFw0zNjAxMDEwMDAwMDBaMB0xGzAZBgNVBAMMEnZveG5vdGUtdGVzdC12YWxpZDBZMBMGByqGSM49AgEGCCqGSM49AwEHA0IABKIqGuNkGjJcxg6AfsSw3u4taZtKJ3X4/ukZifslFhHx3Y7UtDSe2aLP/0sTnAFVyHXALqdxN8FDYIjvIiV4iimjGzAZMBcGA1UdEQQQMA6CDHZveG5vdGUtaG9zdDAKBggqhkjOPQQDAgNJADBGAiEAzzew0LeTGod9uTAZAnErgPKxBnb5MN9q81h9pKQye7sCIQCHn3tRI0ulRCQDnzh1w2E/EXxddsOaNuGgx88i5ioMhw=="
        let hostID = "030d4b528688e2d1fe314114736130e9287273ff69a8a61b3c8a38542f24a426"
        defer {
            settings.clearToken(for: validID)
            settings.clearToken(for: httpID)
            settings.clearToken(for: legacyID)
            settings.clearToken(for: ipv6ID)
            defaults.removePersistentDomain(forName: name)
        }

        let valid = HostProfile(
            id: validID,
            name: "Valid",
            host: "192.168.1.50",
            port: 9000,
            deviceName: "iPhone",
            identity: "id-valid",
            hostID: hostID,
            certBase64: certBase64,
            role: "guest",
            scopes: ["transcribe"]
        )
        let http = HostProfile(
            id: httpID,
            name: "Old HTTP",
            host: "http://192.168.1.60",
            port: 9000,
            deviceName: "iPhone",
            identity: "id-http",
            hostID: hostID,
            certBase64: certBase64,
            role: "guest",
            scopes: ["transcribe"]
        )
        let legacy = HostProfile(
            id: legacyID,
            name: "Legacy",
            host: "192.168.1.70",
            port: 9000,
            deviceName: "iPhone",
            identity: "id-legacy"
        )
        let ipv6 = HostProfile(
            id: ipv6ID,
            name: "IPv6",
            host: "[::1]",
            port: 9443,
            deviceName: "iPhone",
            identity: "id-ipv6",
            hostID: hostID,
            certBase64: certBase64,
            role: "owner",
            scopes: ["transcribe", "remote_output"]
        )
        settings.profiles = [legacy, valid, http, ipv6]
        settings.activeProfileID = httpID
        settings.saveToken("token-valid", for: validID)
        settings.saveToken("token-http", for: httpID)
        // Legacy token-only profile: no pinned certificate.
        settings.saveToken("token-legacy", for: legacyID)
        settings.saveToken("token-ipv6", for: ipv6ID)
        defaults.set(true, forKey: "remote_output_granted_id-http")
        defaults.set(true, forKey: "remote_output_granted_id-legacy")
        defaults.set("http://192.168.1.70", forKey: "host_url")
        defaults.set(9000, forKey: "host_port")

        // Constructing the store must not discard anything by itself.
        XCTAssertEqual(SettingsStore(defaults: defaults).profiles.count, 4)

        settings.discardLegacyProfiles()

        XCTAssertEqual(settings.profiles.map { $0.id }, [validID, ipv6ID])
        XCTAssertEqual(settings.activeProfileID, validID)
        XCTAssertEqual(settings.token(for: validID), "token-valid")
        XCTAssertEqual(settings.token(for: ipv6ID), "token-ipv6")
        XCTAssertTrue(settings.token(for: httpID).isEmpty)
        XCTAssertTrue(settings.token(for: legacyID).isEmpty)
        XCTAssertNil(defaults.object(forKey: "remote_output_granted_id-http"))
        XCTAssertNil(defaults.object(forKey: "remote_output_granted_id-legacy"))
        XCTAssertNil(defaults.object(forKey: "host_url"))
        XCTAssertNil(defaults.object(forKey: "host_port"))
        XCTAssertTrue(settings.isPaired)
        XCTAssertTrue(settings.profileIsComplete(valid))
        XCTAssertTrue(settings.profileIsComplete(ipv6))
    }
}
