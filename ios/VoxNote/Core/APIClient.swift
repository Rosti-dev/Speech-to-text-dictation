import Foundation

/// The one place that talks to the host.
///
/// Two clients with different timeouts, mirroring the Android client:
/// a fast one for health and for short dictations, and a patient one for
/// meeting segments and imported files, which can legally take minutes.
final class APIClient {
    enum Header {
        static let requestID = "X-SpeechRecognitionSystem-Request-Id"
        static let outputDestination = "X-SpeechRecognitionSystem-Output-Destination"
        static let textFilters = "X-SpeechRecognitionSystem-Text-Filters"
    }

    private let session: URLSession
    private let fast: URLSession
    private let patient: URLSession
    private let decoder = JSONDecoder()

    init(session: URLSession? = nil) {
        if let session {
            self.session = session
        } else {
            let configuration = URLSessionConfiguration.default
            configuration.timeoutIntervalForRequest = 120
            configuration.timeoutIntervalForResource = 600
            configuration.waitsForConnectivity = false
            self.session = URLSession(configuration: configuration)
        }

        let fastConfiguration = URLSessionConfiguration.ephemeral
        fastConfiguration.timeoutIntervalForRequest = 5
        fastConfiguration.timeoutIntervalForResource = 5
        fastConfiguration.waitsForConnectivity = false
        fast = URLSession(configuration: fastConfiguration)

        let patientConfiguration = URLSessionConfiguration.default
        patientConfiguration.timeoutIntervalForRequest = 600
        patientConfiguration.timeoutIntervalForResource = 3_600
        patientConfiguration.waitsForConnectivity = false
        patient = URLSession(configuration: patientConfiguration)
    }

    private func baseURL(host: String, port: Int) -> URL {
        var components = URLComponents()
        components.scheme = "http"
        components.host = host
        components.port = port
        components.path = "/"
        return components.url!
    }

    private func url(_ path: String, host: String, port: Int) -> URL {
        var components = URLComponents(url: baseURL(host: host, port: port), resolvingAgainstBaseURL: false)!
        components.path = path
        return components.url!
    }

    // MARK: - Health

    func health(host: String, port: Int, token: String = "") async throws -> HealthResponse {
        var request = URLRequest(url: url("/health", host: host, port: port))
        // A paired device token lets the host return this device's own
        // remote_output_allowed answer instead of the host-wide default.
        if !token.isEmpty {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        let (data, response) = try await fast.data(for: request)
        try validate(response: response, data: data)
        return try decoder.decode(HealthResponse.self, from: data)
    }

    // MARK: - Pairing

    func pair(pin: String, deviceName: String, host: String, port: Int) async throws -> PairCompleteResponse {
        var request = URLRequest(url: url("/pair/complete", host: host, port: port))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(
            PairCompleteRequest(pin: pin.uppercased(), deviceName: deviceName)
        )
        let (data, response) = try await fast.data(for: request)
        try validate(response: response, data: data)
        return try decoder.decode(PairCompleteResponse.self, from: data)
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
        let boundary = "VoxNote-\(UUID().uuidString)"
        var request = URLRequest(url: url("/asr", host: host, port: port))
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

        let client = plan.longTimeout ? patient : session
        let (data, response) = try await client.data(for: request)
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
        if http.statusCode == 401 || http.statusCode == 403 {
            throw APIError(kind: .unauthorized, message: "The host rejected the credentials")
        }
        let retryAfter = (http.value(forHTTPHeaderField: "Retry-After")).flatMap(Double.init)
        let detail = Self.detailMessage(from: data)
        if http.statusCode == 503, detail?.lowercased().contains("pending") == true {
            throw APIError(kind: .server, message: detail ?? "The host is still processing", retryAfterSeconds: retryAfter)
        }
        throw APIError(kind: .server, message: detail ?? "Host error \(http.statusCode)", retryAfterSeconds: retryAfter)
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
        return nil
    }
}
