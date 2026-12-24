import Foundation

/// Retry rules for a failed upload.
///
/// Mirrors the Android client's `AsrRetryPolicy`: a short, bounded set of
/// foreground attempts with a growing pause, honouring the host's
/// `Retry-After` header when it sends one. Nothing here ever retries an
/// authentication failure, because retrying cannot fix a wrong token.
enum RetryPolicy {
    static let maxAttempts = 3
    static let baseDelayMs: Int64 = 1_000
    static let maxDelayMs: Int64 = 30_000
    /// A pause longer than this is left to the durable queue instead of
    /// blocking the foreground.
    static let maxForegroundWaitMs: Int64 = 15_000

    /// The pause before attempt number `attempt` (1 based).
    static func delayMs(attempt: Int, retryAfterSeconds: Double? = nil) -> Int64 {
        if let retryAfter = retryAfterSeconds, retryAfter > 0 {
            return Int64(min(retryAfter * 1_000, Double(maxDelayMs)))
        }
        let exponential = baseDelayMs * Int64(1 << max(0, min(attempt - 1, 5)))
        return min(exponential, maxDelayMs)
    }

    /// True when the failure is worth another attempt.
    static func isRetryable(_ error: APIError) -> Bool {
        switch error.kind {
        case .unreachable:
            return true
        case .server(let code):
            // 408 (timeout), 429 (too many requests) and 5xx are transient.
            return code == 408 || code == 429 || (500...599).contains(code)
        case .unauthorized, .malformed, .noSpeech, .identity:
            return false
        }
    }

    /// The message the host sends for a busy/pending answer.
    static func isBusy(_ error: APIError) -> Bool {
        if case .server(let code) = error.kind, code == 503 { return true }
        return false
    }
}

/// A transcript that came back empty is a confirmed "no speech", not a
/// failure. It completes the job and is never retried.
enum TranscriptionOutcome {
    case completed(ASRResponse)
    case noSpeech
    case retained(message: String)
    case busy
    case alreadyCompleted
}
