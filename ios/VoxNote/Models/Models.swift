import Foundation

// MARK: - Wire models (mirror the host contract)

struct HealthResponse: Codable {
    var status: String
    var model: String
    var modelLoaded: Bool
    var modelReady: Bool?
    var addresses: [String]?
    var availableModels: [String]?
    /// SHA-256 of the host certificate SPKI in lowercase hex. The client
    /// requires it to match the pinned host identity.
    var hostId: String?
    /// Per-device answer to "may this device paste on the host PC".
    /// Pairing v3 hosts always send it; missing is treated as false
    /// (fail closed).
    var remoteOutputAllowed: Bool?

    enum CodingKeys: String, CodingKey {
        case status, model, addresses
        case hostId = "host_id"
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

// MARK: - Pairing v3 wire models

struct PairBeginRequest: Codable {
    var deviceName: String
    var platform: String
    var phoneNonce: String
    var phoneEphPub: String

    enum CodingKeys: String, CodingKey {
        case platform
        case deviceName = "device_name"
        case phoneNonce = "phone_nonce"
        case phoneEphPub = "phone_eph_pub"
    }
}

struct PairBeginResponse: Codable {
    var sessionId: String
    var claimToken: String
    var role: String
    var hostId: String
    var hostNonce: String
    var hostEphPub: String

    enum CodingKeys: String, CodingKey {
        case role
        case sessionId = "session_id"
        case claimToken = "claim_token"
        case hostId = "host_id"
        case hostNonce = "host_nonce"
        case hostEphPub = "host_eph_pub"
    }
}

struct PairCompleteSasRequest: Codable {
    var sessionId: String
    var claimToken: String

    enum CodingKeys: String, CodingKey {
        case sessionId = "session_id"
        case claimToken = "claim_token"
    }
}

struct PairCompletePollResponse: Codable {
    var status: String
    var sessionId: String?
    var role: String?
    var deviceId: String?
    var token: String?
    var name: String?
    var hostId: String?

    enum CodingKeys: String, CodingKey {
        case status, role, token, name
        case sessionId = "session_id"
        case deviceId = "device_id"
        case hostId = "host_id"
    }
}

struct PairMeResponse: Codable {
    var deviceId: String
    var name: String
    var role: String
    var scopes: [String]
    var hostId: String
    var spkiSha256: String
    var remoteOutputAllowed: Bool

    enum CodingKeys: String, CodingKey {
        case name, role, scopes
        case deviceId = "device_id"
        case hostId = "host_id"
        case spkiSha256 = "spki_sha256"
        case remoteOutputAllowed = "remote_output_allowed"
    }
}

/// Validates pairing results before anything is persisted: the approved poll
/// response and `/pair/me` must agree on the device, the role and the pinned
/// host identity.
enum PairingApproval {
    private static let identityMismatch = "Host identity did not match. Forget the host and pair again."
    private static let invalidResponse = "Invalid pairing response"

    static func validate(
        approved: PairCompletePollResponse,
        me: PairMeResponse,
        pin: HostPin,
        expectedRole: String
    ) throws -> PairMeResponse {
        guard approved.status == "approved" else {
            throw APIError(kind: .malformed, message: invalidResponse)
        }
        guard let token = approved.token, !token.isEmpty,
              let deviceId = approved.deviceId, !deviceId.isEmpty else {
            throw APIError(kind: .malformed, message: invalidResponse)
        }
        if let role = approved.role, role != expectedRole {
            throw APIError(kind: .malformed, message: invalidResponse)
        }
        if me.role != expectedRole {
            throw APIError(kind: .malformed, message: invalidResponse)
        }
        guard approved.hostId == pin.hostId else {
            throw APIError(kind: .identity, message: identityMismatch)
        }
        guard me.deviceId == deviceId else {
            throw APIError(kind: .identity, message: identityMismatch)
        }
        guard me.hostId == pin.hostId else {
            throw APIError(kind: .identity, message: identityMismatch)
        }
        guard me.spkiSha256 == pin.hostId else {
            throw APIError(kind: .identity, message: identityMismatch)
        }
        return me
    }
}

struct APIError: Error, LocalizedError {
    enum Kind: Equatable {
        case unreachable
        case unauthorized
        case server(Int)
        case malformed
        case noSpeech
        case identity
    }

    let kind: Kind
    let message: String
    var retryAfterSeconds: Double?
    var code: String?
    var statusCode: Int?

    init(
        kind: Kind,
        message: String,
        retryAfterSeconds: Double? = nil,
        code: String? = nil,
        statusCode: Int? = nil
    ) {
        self.kind = kind
        self.message = message
        self.retryAfterSeconds = retryAfterSeconds
        self.code = code
        self.statusCode = statusCode
    }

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
    /// Pinned host identity: lowercase hex SHA-256 of the host certificate
    /// SPKI (64 chars). Missing on legacy profiles, which are discarded.
    var hostID: String? = nil
    /// The pinned host certificate (DER) as standard base64.
    var certBase64: String? = nil
    /// Role granted by the host: "guest" or "owner".
    var role: String? = nil
    /// Scopes the host returned for this device.
    var scopes: [String]? = nil
}
