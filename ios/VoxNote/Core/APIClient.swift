import Foundation

/// Result of the bootstrap `/pair/begin` call plus the pinned certificate.
struct PairBeginObserved {
    let response: PairBeginResponse
    let pin: HostPin
    let hostSpkiB64: String
}

/// The one place that talks to the host.
///
/// Pairing v3: every connection is HTTPS and pins the host certificate by
/// SPKI SHA-256. There is no cleartext fallback. A fast timeout profile is
/// used for health and short dictations, a patient one for meeting segments
/// and imported files, which can legally take minutes.
final class APIClient {
    enum Header {
        static let requestID = "X-SpeechRecognitionSystem-Request-Id"
        static let outputDestination = "X-SpeechRecognitionSystem-Output-Destination"
        static let textFilters = "X-SpeechRecognitionSystem-Text-Filters"
    }

    private enum TimeoutProfile {
        case fast
        case normal
        case patient
        case pairing
    }

    private static let onlyHttpsMessage =
        "Only https:// host addresses are allowed. Forget the host and pair again."
    private static let notPairedMessage =
        "Host is not paired. Forget the host and pair again."

    private let pinProvider: () -> HostPin?
    private let decoder = JSONDecoder()
    private let encoder = JSONEncoder()

    init(pinProvider: @escaping () -> HostPin?) {
        self.pinProvider = pinProvider
    }

    // MARK: - Configuration and transport

    private func configuration(_ profile: TimeoutProfile) -> URLSessionConfiguration {
        switch profile {
        case .fast:
            let configuration = URLSessionConfiguration.ephemeral
            configuration.timeoutIntervalForRequest = 5
            configuration.timeoutIntervalForResource = 5
            configuration.waitsForConnectivity = false
            return configuration
        case .normal:
            let configuration = URLSessionConfiguration.default
            configuration.timeoutIntervalForRequest = 120
            configuration.timeoutIntervalForResource = 600
            configuration.waitsForConnectivity = false
            return configuration
        case .patient:
            let configuration = URLSessionConfiguration.default
            configuration.timeoutIntervalForRequest = 600
            configuration.timeoutIntervalForResource = 3_600
            configuration.waitsForConnectivity = false
            return configuration
        case .pairing:
            let configuration = URLSessionConfiguration.ephemeral
            configuration.timeoutIntervalForRequest = 10
            configuration.timeoutIntervalForResource = 10
            configuration.waitsForConnectivity = false
            return configuration
        }
    }

    private func url(_ path: String, host: String, port: Int) throws -> URL {
        guard let base = HostUrl.baseUrl(host: host, port: port),
              var components = URLComponents(url: base, resolvingAgainstBaseURL: false) else {
            throw APIError(kind: .malformed, message: Self.onlyHttpsMessage)
        }
        components.path = path
        guard let url = components.url else {
            throw APIError(kind: .malformed, message: Self.onlyHttpsMessage)
        }
        return url
    }

    /// One request on a fresh session that pins the host certificate.
    private func sendPinned(
        _ request: URLRequest,
        pin: HostPin,
        kind: TimeoutProfile
    ) async throws -> (Data, URLResponse) {
        let delegate = PinnedSessionDelegate(pin: pin, observe: false)
        let session = URLSession(
            configuration: configuration(kind),
            delegate: delegate,
            delegateQueue: nil
        )
        defer { session.finishTasksAndInvalidate() }
        do {
            return try await session.data(for: request)
        } catch let error as URLError {
            if error.code == .cancelled && Task.isCancelled {
                throw CancellationError()
            }
            if let rejection = delegate.rejection {
                throw APIError(kind: .identity, message: rejection)
            }
            throw APIError(kind: .unreachable, message: error.localizedDescription)
        } catch {
            if Task.isCancelled {
                throw CancellationError()
            }
            if let rejection = delegate.rejection {
                throw APIError(kind: .identity, message: rejection)
            }
            throw APIError(kind: .unreachable, message: error.localizedDescription)
        }
    }

    /// Bootstrap request for `/pair/begin`: accepts the self-signed host
    /// certificate while recording it, and sends no credentials.
    private func sendObserving(
        _ request: URLRequest
    ) async throws -> (Data, URLResponse, PinnedSessionDelegate) {
        let delegate = PinnedSessionDelegate(pin: nil, observe: true)
        let session = URLSession(
            configuration: configuration(.pairing),
            delegate: delegate,
            delegateQueue: nil
        )
        defer { session.finishTasksAndInvalidate() }
        do {
            let (data, response) = try await session.data(for: request)
            return (data, response, delegate)
        } catch let error as URLError {
            if error.code == .cancelled && Task.isCancelled {
                throw CancellationError()
            }
            if let rejection = delegate.rejection {
                throw APIError(kind: .identity, message: rejection)
            }
            throw APIError(kind: .unreachable, message: error.localizedDescription)
        } catch {
            if Task.isCancelled {
                throw CancellationError()
            }
            if let rejection = delegate.rejection {
                throw APIError(kind: .identity, message: rejection)
            }
            throw APIError(kind: .unreachable, message: error.localizedDescription)
        }
    }

    // MARK: - Health

    func health(host: String, port: Int, token: String = "") async throws -> HealthResponse {
        guard let pin = pinProvider() else {
            throw APIError(kind: .identity, message: Self.notPairedMessage)
        }
        var request = URLRequest(url: try url("/health", host: host, port: port))
        // A paired device token lets the host return this device's own
        // remote_output_allowed answer instead of the host-wide default.
        if !token.isEmpty {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        let (data, response) = try await sendPinned(request, pin: pin, kind: .fast)
        try validate(response: response, data: data)
        let decoded = try decoder.decode(HealthResponse.self, from: data)
        guard let hostId = decoded.hostId, hostId == pin.hostId else {
            throw APIError(
                kind: .identity,
                message: "Host identity changed. Forget the host and pair again."
            )
        }
        return decoded
    }

    // MARK: - Pairing (v3 method 3: matching code + host Allow)

    func pairBegin(
        host: String,
        port: Int,
        deviceName: String,
        nonceB64: String,
        ephPubB64: String
    ) async throws -> PairBeginObserved {
        var request = URLRequest(url: try url("/pair/begin", host: host, port: port))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try encoder.encode(
            PairBeginRequest(
                deviceName: deviceName,
                platform: "ios",
                phoneNonce: nonceB64,
                phoneEphPub: ephPubB64
            )
        )
        let (data, response, delegate) = try await sendObserving(request)
        try validate(response: response, data: data)
        let decoded = try decoder.decode(PairBeginResponse.self, from: data)
        guard let certDER = delegate.observedCertDER,
              let info = delegate.observedCertInfo else {
            throw APIError(
                kind: .identity,
                message: "Could not verify the host certificate. Pair again."
            )
        }
        let now = Date()
        guard now >= info.notBefore && now <= info.notAfter else {
            throw APIError(
                kind: .identity,
                message: "Host certificate is expired or not yet valid. Check the phone date and time, or forget the host and pair again."
            )
        }
        let pin = HostPin(hostId: info.spkiSha256Hex, certDER: certDER)
        guard decoded.hostId == pin.hostId else {
            throw APIError(
                kind: .identity,
                message: "Host identity mismatch. Start pairing again."
            )
        }
        let hostSpkiB64 = HostTLS.base64url(info.spkiDer)
        return PairBeginObserved(response: decoded, pin: pin, hostSpkiB64: hostSpkiB64)
    }

    func pairCompleteSas(
        host: String,
        port: Int,
        pin: HostPin,
        sessionId: String,
        claimToken: String
    ) async throws -> PairCompletePollResponse {
        var request = URLRequest(url: try url("/pair/complete", host: host, port: port))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try encoder.encode(
            PairCompleteSasRequest(sessionId: sessionId, claimToken: claimToken)
        )
        let (data, response) = try await sendPinned(request, pin: pin, kind: .pairing)
        try validate(response: response, data: data)
        return try decoder.decode(PairCompletePollResponse.self, from: data)
    }

    func pairMe(
        token: String,
        host: String,
        port: Int,
        pin: HostPin
    ) async throws -> PairMeResponse {
        var request = URLRequest(url: try url("/pair/me", host: host, port: port))
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        let (data, response) = try await sendPinned(request, pin: pin, kind: .pairing)
        try validate(response: response, data: data)
        return try decoder.decode(PairMeResponse.self, from: data)
    }

    // MARK: - Transcription

    /// Upload one audio file.
    ///
    /// - Parameters:
    ///   - destination: "phone" (commit into the phone) or "host" (paste on the PC).
    ///   - textFilters: ask the host to strip filler sounds.
    ///   - requestID: the idempotency key. Reuse it on every retry.
    func transcribe(
        audio: URL,
        plan: UploadPlan,
        token: String,
        host: String,
        port: Int,
        destination: String,
        textFilters: Bool,
        requestID: String
    ) async throws -> ASRResponse {
        guard let pin = pinProvider() else {
            throw APIError(kind: .identity, message: Self.notPairedMessage)
        }
        let boundary = "VoxNote-\(UUID().uuidString)"
        var request = URLRequest(url: try url("/asr", host: host, port: port))
        request.httpMethod = "POST"
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue(Header.requestID, forHTTPHeaderField: requestID)
        if destination == "host" {
            request.setValue("host", forHTTPHeaderField: Header.outputDestination)
        }
        if textFilters {
            request.setValue("on", forHTTPHeaderField: Header.textFilters)
        }
        request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")

        let fileName = audio.lastPathComponent
        var body = Data()
        body.append("--\(boundary)\r\n".data(using: .utf8)!)
        body.append("Content-Disposition: form-data; name=\"file\"; filename=\"\(fileName)\"\r\n".data(using: .utf8)!)
        body.append("Content-Type: \(plan.mediaType)\r\n\r\n".data(using: .utf8)!)
        body.append(try Data(contentsOf: audio))
        body.append("\r\n--\(boundary)--\r\n".data(using: .utf8)!)
        request.httpBody = body

        let profile: TimeoutProfile = plan.longTimeout ? .patient : .normal
        let (data, response) = try await sendPinned(request, pin: pin, kind: profile)
        try validate(response: response, data: data)

        // HTTP 200 is not a transcript. The host must return a text field; an
        // empty string is a valid "no speech" answer.
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let text = object["text"] as? String else {
            throw APIError(kind: .malformed, message: "The host did not return a transcript")
        }
        var decoded = try decoder.decode(ASRResponse.self, from: data)
        decoded.text = text
        return decoded
    }

    // MARK: - Errors

    private func validate(response: URLResponse, data: Data) throws {
        guard let http = response as? HTTPURLResponse else {
            throw APIError(kind: .malformed, message: "The host did not answer")
        }
        if http.statusCode == 200 { return }
        let status = http.statusCode
        let retryAfter = (http.value(forHTTPHeaderField: "Retry-After")).flatMap(Double.init)
        let code = Self.detailCode(from: data)
        let detail = Self.detailMessage(from: data)
        if status == 401 || status == 403 {
            throw APIError(
                kind: .unauthorized,
                message: detail ?? "The host rejected the credentials",
                code: code,
                statusCode: status
            )
        }
        if status == 503, detail?.lowercased().contains("pending") == true {
            throw APIError(
                kind: .server(status),
                message: detail ?? "The host is still processing",
                retryAfterSeconds: retryAfter,
                code: code,
                statusCode: status
            )
        }
        throw APIError(
            kind: .server(status),
            message: detail ?? "Host error \(status)",
            retryAfterSeconds: retryAfter,
            code: code,
            statusCode: status
        )
    }

    /// The host sends `{"detail": {"code": ..., "message": ...}}` or a plain
    /// string. Both are reduced to one readable line.
    static func detailMessage(from data: Data) -> String? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        if let detail = object["detail"] as? String { return detail }
        if let detail = object["detail"] as? [String: Any] {
            if let message = detail["message"] as? String { return message }
            if let code = detail["code"] as? String { return code }
        }
        if let message = object["message"] as? String { return message }
        if let code = object["code"] as? String { return code }
        return nil
    }

    /// The machine-readable error code (`detail.code`, or a top-level `code`).
    static func detailCode(from data: Data) -> String? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        if let detail = object["detail"] as? [String: Any],
           let code = detail["code"] as? String {
            return code
        }
        if let code = object["code"] as? String { return code }
        return nil
    }
}
