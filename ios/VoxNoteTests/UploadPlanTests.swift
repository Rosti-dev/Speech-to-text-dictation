import XCTest
@testable import VoxNote

final class UploadPlanTests: XCTestCase {
    private func job(source: JobSource?, format: String = "m4a") -> AudioJob {
        AudioJob(
            requestID: "id",
            createdAtMs: 0,
            audioName: "job_id.\(format)",
            displayName: "name",
            format: format,
            target: JobTarget(
                hostIdentity: "identity",
                host: "127.0.0.1",
                port: 9000,
                destination: "phone",
                textFilters: false,
                routeAliases: []
            ),
            state: .pending,
            response: nil,
            emittedPrefix: "",
            nextAttemptAtMs: 0,
            automaticRetry: true,
            error: nil,
            peakAmplitude: nil,
            source: source,
            meetingID: nil,
            segmentIndex: nil
        )
    }

    func testMeetingSegmentUsesThePatientClient() {
        let plan = job(source: .meeting).uploadPlan
        XCTAssertTrue(plan.longTimeout)
        XCTAssertEqual(plan.mediaType, "audio/mp4")
    }

    func testImportUsesThePatientClient() {
        let plan = job(source: .imported, format: "wav").uploadPlan
        XCTAssertTrue(plan.longTimeout)
        XCTAssertEqual(plan.mediaType, "audio/wav")
    }

    func testDictationUsesTheFastClient() {
        let plan = job(source: .recording).uploadPlan
        XCTAssertFalse(plan.longTimeout)
        XCTAssertEqual(plan.mediaType, "audio/mp4")
    }

    func testMediaTypePerContainer() {
        XCTAssertEqual(AudioJob.mediaType(for: "m4a"), "audio/mp4")
        XCTAssertEqual(AudioJob.mediaType(for: "mp4"), "audio/mp4")
        XCTAssertEqual(AudioJob.mediaType(for: "wav"), "audio/wav")
        XCTAssertEqual(AudioJob.mediaType(for: "caf"), "audio/x-caf")
        XCTAssertEqual(AudioJob.mediaType(for: "ogg"), "audio/ogg")
        XCTAssertEqual(AudioJob.mediaType(for: "mp3"), "audio/mpeg")
        XCTAssertEqual(AudioJob.mediaType(for: "flac"), "audio/flac")
        XCTAssertEqual(AudioJob.mediaType(for: "unknown"), "application/octet-stream")
    }
}
