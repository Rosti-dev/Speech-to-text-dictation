import XCTest
@testable import VoxNote

final class DurableJobStoreTests: XCTestCase {
    private var directory: URL!
    private var store: DurableJobStore!

    override func setUpWithError() throws {
        try super.setUpWithError()
        directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("voxnote-tests-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        store = DurableJobStore(directory: directory)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: directory)
        store = nil
        directory = nil
        try super.tearDownWithError()
    }

    private var target: JobTarget {
        JobTarget(
            hostIdentity: "identity-a",
            host: "127.0.0.1",
            port: 9000,
            destination: "phone",
            textFilters: false,
            routeAliases: []
        )
    }

    func testBeginRecordingWritesASidecarAndAnAudioFile() throws {
        let item = try store.beginRecording(target: target)
        XCTAssertTrue(FileManager.default.fileExists(atPath: item.file.path))
        XCTAssertEqual(item.sizeBytes, 0)
        let sidecar = directory.appendingPathComponent("job_\(item.requestID).json")
        XCTAssertTrue(FileManager.default.fileExists(atPath: sidecar.path))

        let reloaded = store.get(item.requestID)
        XCTAssertEqual(reloaded?.job.requestID, item.requestID)
        XCTAssertEqual(reloaded?.job.state, .recording)
        XCTAssertEqual(reloaded?.job.target.hostIdentity, "identity-a")
    }

    func testListHidesAJobThatIsStillRecording() throws {
        _ = try store.beginRecording(target: target)
        XCTAssertTrue(store.list().isEmpty)
    }

    func testParkMakesTheJobVisibleAgain() throws {
        let item = try store.beginRecording(target: target)
        store.park(item.requestID)
        XCTAssertEqual(store.list().count, 1)
        XCTAssertEqual(store.list().first?.requestID, item.requestID)
    }

    func testDiscardRecordingTombstonesTheJob() throws {
        let item = try store.beginRecording(target: target)
        XCTAssertTrue(store.discardRecording(item.requestID))
        XCTAssertTrue(store.list().isEmpty)
        XCTAssertEqual(store.get(item.requestID)?.job.state, .discarded)
        // A second discard is refused: the job is no longer recording.
        XCTAssertFalse(store.discardRecording(item.requestID))
    }

    func testDiscardMeetingRemovesOnlyThatMeetingsUnsentSegments() throws {
        let first = try store.beginRecording(
            target: target, displayName: "Meeting segment 1",
            source: .meeting, meetingID: "m1", segmentIndex: 0
        )
        let second = try store.beginRecording(
            target: target, displayName: "Meeting segment 2",
            source: .meeting, meetingID: "m1", segmentIndex: 1
        )
        let other = try store.beginRecording(
            target: target, displayName: "Meeting segment 1",
            source: .meeting, meetingID: "m2", segmentIndex: 0
        )
        store.park(first.requestID)
        store.park(second.requestID)
        store.park(other.requestID)

        XCTAssertEqual(store.discardMeeting("m1"), 2)
        XCTAssertEqual(store.get(second.requestID)?.job.state, .discarded)
        XCTAssertEqual(store.get(first.requestID)?.job.state, .discarded)
        // The other meeting is untouched.
        XCTAssertEqual(store.get(other.requestID)?.job.state, .pending)
        XCTAssertTrue(store.list().contains { $0.requestID == other.requestID })
    }

    func testPruningNeverTouchesAPendingJob() {
        let cutoff = Int64(Date().timeIntervalSince1970 * 1000) - 90 * 86_400_000
        let item = try? store.beginRecording(target: target)
        guard let item else { return XCTFail("could not create the job") }
        store.park(item.requestID)

        // Age the sidecar far beyond the window.
        let sidecar = directory.appendingPathComponent("job_\(item.requestID).json")
        try? FileManager.default.setAttributes(
            [.modificationDate: Date(timeIntervalSince1970: 0)],
            ofItemAtPath: sidecar.path
        )
        XCTAssertEqual(store.pruneCompleted(cutoffMs: cutoff), 0)
        XCTAssertNotNil(store.get(item.requestID))
    }

    func testTheRequestIdAndTheMeetingIdSurviveAReload() throws {
        let item = try store.beginRecording(
            target: target, displayName: "Meeting segment 1",
            source: .meeting, meetingID: "m7", segmentIndex: 0
        )
        let reloaded = DurableJobStore(directory: directory)
        let job = reloaded.get(item.requestID)?.job
        XCTAssertEqual(job?.requestID, item.requestID)
        XCTAssertEqual(job?.meetingID, "m7")
        XCTAssertEqual(job?.segmentIndex, 0)
        XCTAssertEqual(job?.source, .meeting)
        XCTAssertEqual(job?.target, target)
    }

    // MARK: - Destination changes

    func testParkedJobCanBeRetargetedToNotesAndHostButNotWhileRecording() throws {
        let item = try store.beginRecording(target: target)
        XCTAssertFalse(store.retarget(item.requestID, "notes"),
                       "a recording still capturing must use setRecordingDestination")
        XCTAssertTrue(store.setRecordingDestination(item.requestID, "notes"))
        XCTAssertEqual(store.get(item.requestID)?.job.target.destination, "notes")
        store.park(item.requestID)
        XCTAssertTrue(store.retarget(item.requestID, "phone"))
        XCTAssertEqual(store.get(item.requestID)?.job.target.destination, "phone")
        XCTAssertTrue(store.retarget(item.requestID, "host"))
        XCTAssertEqual(store.get(item.requestID)?.job.target.destination, "host")
        XCTAssertTrue(store.retarget(item.requestID, "bogus"))
        XCTAssertEqual(store.get(item.requestID)?.job.target.destination, "phone")
    }

    func testSucceededJobWithStoredResponseCanKeepItsDestinationForRetry() throws {
        let item = try store.beginRecording(target: target)
        store.park(item.requestID)
        let sidecar = directory.appendingPathComponent("job_\(item.requestID).json")
        var job = try JSONDecoder().decode(AudioJob.self, from: Data(contentsOf: sidecar))
        job.state = .succeeded
        job.response = ASRResponse(
            text: "hello", language: nil, model: nil, duration: nil,
            processingTime: nil, duplicate: nil
        )
        try JSONEncoder().encode(job).write(to: sidecar)

        XCTAssertTrue(store.retarget(item.requestID, "phone"))
        XCTAssertEqual(store.get(item.requestID)?.job.state, .succeeded)
        XCTAssertFalse(store.retarget(item.requestID, "notes"),
                       "a stored host response must keep its original destination")
    }

    // MARK: - Import

    func testImportCopiesTheFileAndProducesAnUploadableJob() throws {
        let source = directory.appendingPathComponent("picked.wav")
        try Data([1, 2, 3, 4, 5]).write(to: source)

        let item = try store.importAudio(from: source, target: target)

        XCTAssertEqual(item.job.source, .imported)
        XCTAssertEqual(item.job.format, "wav")
        XCTAssertEqual(item.job.displayName, "picked.wav")
        XCTAssertTrue(FileManager.default.fileExists(atPath: item.file.path))
        XCTAssertEqual(store.get(item.requestID)?.job.state, .pending)
        // The picked file itself is left alone.
        XCTAssertTrue(FileManager.default.fileExists(atPath: source.path))
        XCTAssertEqual(store.list().count, 1)
        // An import always uses the patient client.
        XCTAssertTrue(item.job.uploadPlan.longTimeout)
        XCTAssertEqual(item.job.uploadPlan.mediaType, "audio/wav")
    }

    func testAFailedImportLeavesNoJobAndNoPartialFile() throws {
        let missing = directory.appendingPathComponent("not-there.wav")
        XCTAssertThrowsError(try store.importAudio(from: missing, target: target))

        XCTAssertTrue(store.list().isEmpty)
        let leftovers = (try? FileManager.default.contentsOfDirectory(atPath: directory.path)) ?? []
        XCTAssertFalse(leftovers.contains { $0.hasPrefix("job_") },
                       "a failed import must not leave a sidecar or a .part file")
    }

    func testOrphanAudioWithoutASidecarIsRemovedOnReload() throws {
        let orphan = directory.appendingPathComponent("job_orphan.m4a")
        try Data([1, 2, 3]).write(to: orphan)
        let part = directory.appendingPathComponent("job_partial.m4a.part")
        try Data([1]).write(to: part)

        _ = DurableJobStore(directory: directory)

        XCTAssertFalse(FileManager.default.fileExists(atPath: orphan.path),
                       "audio with no sidecar can never be uploaded and must not accumulate")
        XCTAssertFalse(FileManager.default.fileExists(atPath: part.path),
                       "an interrupted copy must be cleaned up")
    }
}
