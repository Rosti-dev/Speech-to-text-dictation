import Foundation

// MARK: - Wire models (mirror the host contract)

struct HealthResponse: Codable {
    var status: String
    var model: String
    var modelLoaded: Bool
    var modelReady: Bool?
    var addresses: [String]?
    var availableModels: [String]?
    /// Per-device answer to "may this device paste on the host PC". Older
    /// hosts omit it; those hosts use the host-wide default (allowed).
    var remoteOutputAllowed: Bool?

    enum CodingKeys: String, CodingKey {
        case status, model, addresses
        case modelLoaded = "model_loaded"
        case modelReady = "model_ready"
        case availableModels = "available_models"
        case remoteOutputAllowed = "remote_output_allowed"
    }

    /// The host can answer requests without failing.
    var ready: Bool { modelLoaded && (modelReady ?? true) }
}

struct ASRResponse: Codable {
    var text: String
    var language: String?
    var model: String?
    var duration: Double?
    var processingTime: Double?
    var duplicate: Bool?

    enum CodingKeys: String, CodingKey {
        case text, language, model, duration, duplicate
        case processingTime = "processing_time"
    }
}

struct PairCompleteRequest: Codable {
    var pin: String
    var deviceName: String

    enum CodingKeys: String, CodingKey {
        case pin
        case deviceName = "device_name"
    }
}

struct PairCompleteResponse: Codable {
    var deviceID: String
    var token: String
    var name: String

    enum CodingKeys: String, CodingKey {
        case token, name
        case deviceID = "device_id"
    }
}

struct APIError: Error, LocalizedError {
    enum Kind {
        case unreachable
        case unauthorized
        case server(Int)
        case malformed
        case noSpeech
    }

    let kind: Kind
    let message: String
    var retryAfterSeconds: Double?

    var errorDescription: String? { message }

    /// Whether this failure is worth another attempt is decided in one place
    /// only: [RetryPolicy.isRetryable]. A second, looser rule here used to
    /// make a 404 retry forever.
}

// MARK: - Durable job model

struct JobTarget: Codable, Equatable {
    var hostIdentity: String
    var host: String
    var port: Int
    var destination: String   // "phone", "host" or "notes" (notes is client-side)
    var textFilters: Bool
    var routeAliases: [String]

    static func == (lhs: JobTarget, rhs: JobTarget) -> Bool {
        lhs.hostIdentity == rhs.hostIdentity &&
        lhs.host == rhs.host &&
        lhs.port == rhs.port &&
        lhs.destination == rhs.destination &&
        lhs.textFilters == rhs.textFilters
    }
}

enum JobSource: String, Codable {
    case recording
    case meeting
    case imported = "import"
}

enum JobState: String, Codable {
    case recording
    case pending
    case succeeded
    case complete
    case discarded
}

struct AudioJob: Codable {
    var schemaVersion: Int = 1
    var requestID: String
    var createdAtMs: Int64
    var audioName: String
    var displayName: String
    var format: String
    var target: JobTarget
    var state: JobState
    var response: ASRResponse?
    var emittedPrefix: String
    var nextAttemptAtMs: Int64
    var automaticRetry: Bool
    var error: String?
    var peakAmplitude: Int?
    var source: JobSource?
    var meetingID: String?
    var segmentIndex: Int?

    enum CodingKeys: String, CodingKey {
        case format, target, state, response, error, source
        case schemaVersion, requestID, createdAtMs, audioName, displayName
        case emittedPrefix, nextAttemptAtMs, automaticRetry, peakAmplitude
        case meetingID, segmentIndex
    }

    /// Long uploads (a meeting segment, a picked file) get the patient client.
    /// Short dictations get the fast one so a hung host fails quickly.
    var uploadPlan: UploadPlan {
        let long = source == .imported || source == .meeting
        return UploadPlan(longTimeout: long, mediaType: Self.mediaType(for: format))
    }

    static func mediaType(for format: String) -> String {
        switch format.lowercased() {
        case "m4a", "mp4": return "audio/mp4"
        case "wav": return "audio/wav"
        case "aiff", "aif": return "audio/aiff"
        case "caf": return "audio/x-caf"
        case "ogg", "opus": return "audio/ogg"
        case "mp3": return "audio/mpeg"
        case "flac": return "audio/flac"
        default: return "application/octet-stream"
        }
    }
}

struct UploadPlan: Equatable {
    var longTimeout: Bool
    var mediaType: String
}

// MARK: - Notes

/// One local plain-text note. Notes never leave the phone and are never synced.
struct NoteEntry: Codable, Identifiable, Equatable {
    var id: Int64
    var text: String
    var createdAtMs: Int64
    var updatedAtMs: Int64
    /// Optional headline; blank for notes without one.
    var title: String
    /// Upload request id that created this note, if any. Keeps a crash replay
    /// between "note saved" and "job completed" from adding the text twice.
    var sourceJobID: String? = nil
}

// MARK: - History

struct TranscriptEntry: Codable, Identifiable, Equatable {
    var id: Int64
    var text: String
    var createdAtMs: Int64
    var language: String
    var deviceName: String
    var jobID: String?
    /// Groups the segments of one meeting.
    var groupID: String?
}

// MARK: - Host profiles

struct HostProfile: Codable, Identifiable, Equatable {
    var id: String
    var name: String
    var host: String
    var port: Int
    var deviceName: String
    /// The pairing identity this profile uses in `JobTarget`.
    var identity: String
}
