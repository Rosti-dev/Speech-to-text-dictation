import XCTest
@testable import VoxNote

final class RetryPolicyTests: XCTestCase {
    func testDelayGrowsAndIsCapped() {
        let first = RetryPolicy.delayMs(attempt: 1)
        let second = RetryPolicy.delayMs(attempt: 2)
        let third = RetryPolicy.delayMs(attempt: 3)
        XCTAssertEqual(first, RetryPolicy.baseDelayMs)
        XCTAssertEqual(second, RetryPolicy.baseDelayMs * 2)
        XCTAssertEqual(third, RetryPolicy.baseDelayMs * 4)
        // Never above the cap, however many attempts.
        XCTAssertLessThanOrEqual(RetryPolicy.delayMs(attempt: 30), RetryPolicy.maxDelayMs)
    }

    func testRetryAfterWinsButIsCapped() {
        let delay = RetryPolicy.delayMs(attempt: 1, retryAfterSeconds: 7)
        XCTAssertEqual(delay, 7_000)
        // A hostile or broken header cannot park the foreground forever.
        let huge = RetryPolicy.delayMs(attempt: 1, retryAfterSeconds: 9_999)
        XCTAssertEqual(huge, RetryPolicy.maxDelayMs)
    }

    func testUnreachableAndTransientServerErrorsAreRetryable() {
        XCTAssertTrue(RetryPolicy.isRetryable(APIError(kind: .unreachable, message: "offline")))
        XCTAssertTrue(RetryPolicy.isRetryable(APIError(kind: .server(500), message: "boom")))
        XCTAssertTrue(RetryPolicy.isRetryable(APIError(kind: .server(429), message: "slow down")))
        XCTAssertTrue(RetryPolicy.isRetryable(APIError(kind: .server(408), message: "timeout")))
    }

    func testPermanentErrorsAreNotRetryable() {
        XCTAssertFalse(RetryPolicy.isRetryable(APIError(kind: .unauthorized, message: "no")))
        XCTAssertFalse(RetryPolicy.isRetryable(APIError(kind: .malformed, message: "junk")))
        XCTAssertFalse(RetryPolicy.isRetryable(APIError(kind: .noSpeech, message: "silence")))
        // A 404 will not fix itself.
        XCTAssertFalse(RetryPolicy.isRetryable(APIError(kind: .server(404), message: "missing")))
    }

    func testBusyIsRecognised() {
        XCTAssertTrue(RetryPolicy.isBusy(APIError(kind: .server(503), message: "pending")))
        XCTAssertFalse(RetryPolicy.isBusy(APIError(kind: .server(500), message: "boom")))
    }
}
