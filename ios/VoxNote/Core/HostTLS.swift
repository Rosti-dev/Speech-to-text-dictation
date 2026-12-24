import Foundation
import CryptoKit
import Security

/// Pinned host identity: the host certificate's `host_id` (lowercase hex
/// SHA-256 of the DER SubjectPublicKeyInfo, 64 chars) and the certificate
/// DER it was computed from.
struct HostPin: Equatable {
    let hostId: String
    let certDER: Data
}

/// What we extract from an X.509 host certificate for pinning and the SAS.
struct CertInfo {
    let spkiSha256Hex: String
    let notBefore: Date
    let notAfter: Date
    let spkiDer: Data
    let certDer: Data
}

enum HostTLS {
    // MARK: - Hashing and encodings

    static func sha256Hex(_ data: Data) -> String {
        let digest = Array(SHA256.hash(data: data))
        let alphabet: [UInt8] = Array("0123456789abcdef".utf8)
        var out: [UInt8] = []
        out.reserveCapacity(digest.count * 2)
        for byte in digest {
            out.append(alphabet[Int(byte >> 4)])
            out.append(alphabet[Int(byte & 0x0F)])
        }
        return String(decoding: out, as: UTF8.self)
    }

    /// Base64url (RFC 4648, `-` `_`) without padding.
    static func base64url(_ data: Data) -> String {
        data.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }

    /// Decode canonical base64url without padding. Rejects `=`, invalid
    /// characters and non-canonical trailing bits (re-encode must match).
    static func base64urlDecodeCanonical(_ string: String) -> Data? {
        let bytes = Array(string.utf8)
        for byte in bytes {
            let ok = (byte >= 65 && byte <= 90)
                || (byte >= 97 && byte <= 122)
                || (byte >= 48 && byte <= 57)
                || byte == 45 || byte == 95
            if !ok { return nil }
        }
        if bytes.count % 4 == 1 { return nil }
        var standard = string
            .replacingOccurrences(of: "-", with: "+")
            .replacingOccurrences(of: "_", with: "/")
        let remainder = standard.utf8.count % 4
        if remainder > 0 {
            standard += String(repeating: "=", count: 4 - remainder)
        }
        guard let decoded = Data(base64Encoded: standard) else { return nil }
        guard base64url(decoded) == string else { return nil }
        return decoded
    }

    static func base64Std(_ data: Data) -> String {
        data.base64EncodedString()
    }

    static func dataFromBase64(_ string: String) -> Data? {
        Data(base64Encoded: string)
    }

    private static func isLowerHex(_ string: String, count: Int) -> Bool {
        let bytes = Array(string.utf8)
        guard bytes.count == count else { return false }
        for byte in bytes {
            let ok = (byte >= 48 && byte <= 57) || (byte >= 97 && byte <= 102)
            if !ok { return false }
        }
        return true
    }

    /// Lowercase hex of exactly 64 chars.
    static func isHex64(_ string: String) -> Bool {
        isLowerHex(string, count: 64)
    }

    /// 32 lowercase hex chars (pairing session id).
    static func isSessionId(_ string: String) -> Bool {
        isLowerHex(string, count: 32)
    }

    /// 16 random bytes for a pairing nonce.
    static func randomNonce16() -> Data {
        let key = SymmetricKey(size: .bits128)
        return key.withUnsafeBytes { buffer in
            Data(buffer)
        }
    }

    // MARK: - P-256 pairing key

    struct PairingKey {
        let privateKey: P256.KeyAgreement.PrivateKey

        init() {
            self.privateKey = P256.KeyAgreement.PrivateKey()
        }

        var spkiDer: Data {
            privateKey.publicKey.derRepresentation
        }

        var spkiBase64Url: String {
            HostTLS.base64url(spkiDer)
        }
    }

    static func isValidP256SpkiDer(_ der: Data) -> Bool {
        (try? P256.KeyAgreement.PublicKey(derRepresentation: der)) != nil
    }

    // MARK: - Minimal DER / X.509 parsing

    private struct DERNode {
        let tag: UInt8
        let tlvStart: Int
        let contentStart: Int
        let contentEnd: Int
        let tlvEnd: Int
    }

    private static func readNode(_ bytes: [UInt8], _ offset: Int, _ limit: Int) -> DERNode? {
        guard offset >= 0, offset + 2 <= limit else { return nil }
        let tag = bytes[offset]
        // High-tag-number form is not used by X.509.
        guard (tag & 0x1F) != 0x1F else { return nil }
        let lengthByte = bytes[offset + 1]
        var position = offset + 2
        var length = 0
        if lengthByte < 0x80 {
            length = Int(lengthByte)
        } else {
            let count = Int(lengthByte & 0x7F)
            guard count >= 1, count <= 4 else { return nil }
            guard position + count <= limit else { return nil }
            // DER requires minimal length encoding: no leading zero byte and
            // long form only for lengths of 128 or more.
            guard bytes[position] != 0 else { return nil }
            for _ in 0..<count {
                length = (length << 8) | Int(bytes[position])
                position += 1
            }
            guard length >= 0x80 else { return nil }
        }
        guard length >= 0, position + length <= limit else { return nil }
        return DERNode(
            tag: tag,
            tlvStart: offset,
            contentStart: position,
            contentEnd: position + length,
            tlvEnd: position + length
        )
    }

    private static func children(_ bytes: [UInt8], of node: DERNode) -> [DERNode]? {
        guard (node.tag & 0x20) != 0 else { return nil }
        var result: [DERNode] = []
        var position = node.contentStart
        while position < node.contentEnd {
            guard let child = readNode(bytes, position, node.contentEnd) else { return nil }
            result.append(child)
            position = child.tlvEnd
        }
        guard position == node.contentEnd else { return nil }
        return result
    }

    private static func parseTime(_ bytes: [UInt8], _ node: DERNode) -> Date? {
        let contentLength = node.contentEnd - node.contentStart
        let isUTC = node.tag == 0x17
        let isGeneralized = node.tag == 0x18
        guard isUTC || isGeneralized else { return nil }
        let expectedLength = isUTC ? 13 : 15
        guard contentLength == expectedLength else { return nil }
        let start = node.contentStart
        guard bytes[node.contentEnd - 1] == 0x5A else { return nil } // "Z"
        let digitEnd = node.contentEnd - 1
        for index in start..<digitEnd {
            guard bytes[index] >= 48 && bytes[index] <= 57 else { return nil }
        }
        func number(_ at: Int, _ digits: Int) -> Int {
            var value = 0
            for offset in 0..<digits {
                value = value * 10 + Int(bytes[start + at + offset] - 48)
            }
            return value
        }
        let year: Int
        let month: Int
        let day: Int
        let hour: Int
        let minute: Int
        let second: Int
        if isUTC {
            let shortYear = number(0, 2)
            year = shortYear >= 50 ? 1900 + shortYear : 2000 + shortYear
            month = number(2, 2)
            day = number(4, 2)
            hour = number(6, 2)
            minute = number(8, 2)
            second = number(10, 2)
        } else {
            year = number(0, 4)
            month = number(4, 2)
            day = number(6, 2)
            hour = number(8, 2)
            minute = number(10, 2)
            second = number(12, 2)
        }
        guard month >= 1, month <= 12,
              day >= 1, day <= 31,
              hour >= 0, hour <= 23,
              minute >= 0, minute <= 59,
              second >= 0, second <= 59 else { return nil }
        var calendar = Calendar(identifier: .gregorian)
        guard let utc = TimeZone(identifier: "UTC") else { return nil }
        calendar.timeZone = utc
        var components = DateComponents()
        components.calendar = calendar
        components.timeZone = utc
        components.year = year
        components.month = month
        components.day = day
        components.hour = hour
        components.minute = minute
        components.second = second
        guard let date = calendar.date(from: components) else { return nil }
        let back = calendar.dateComponents(
            [.year, .month, .day, .hour, .minute, .second],
            from: date
        )
        guard back.year == year, back.month == month, back.day == day,
              back.hour == hour, back.minute == minute, back.second == second else {
            return nil
        }
        return date
    }

    /// Parse an X.509 DER certificate: validity window and the raw
    /// SubjectPublicKeyInfo DER. Returns nil for anything malformed.
    static func certificateInfo(fromDER der: Data) -> CertInfo? {
        let bytes = [UInt8](der)
        guard let root = readNode(bytes, 0, bytes.count),
              root.tag == 0x30,
              root.tlvEnd == bytes.count,
              let rootChildren = children(bytes, of: root),
              rootChildren.count == 3,
              rootChildren[0].tag == 0x30,
              rootChildren[1].tag == 0x30,
              rootChildren[2].tag == 0x03 else { return nil }

        let tbs = rootChildren[0]
        guard let tbsChildren = children(bytes, of: tbs) else { return nil }
        var index = 0
        // Optional explicit [0] version.
        if index < tbsChildren.count && tbsChildren[index].tag == 0xA0 {
            index += 1
        }
        // serialNumber, signature, issuer, validity, subject, SPKI.
        guard index + 6 <= tbsChildren.count else { return nil }
        let serial = tbsChildren[index]
        let signature = tbsChildren[index + 1]
        let issuer = tbsChildren[index + 2]
        let validity = tbsChildren[index + 3]
        let subject = tbsChildren[index + 4]
        let spki = tbsChildren[index + 5]
        guard serial.tag == 0x02,
              signature.tag == 0x30,
              issuer.tag == 0x30,
              validity.tag == 0x30,
              subject.tag == 0x30,
              spki.tag == 0x30 else { return nil }

        guard let validityChildren = children(bytes, of: validity),
              validityChildren.count == 2,
              let notBefore = parseTime(bytes, validityChildren[0]),
              let notAfter = parseTime(bytes, validityChildren[1]),
              notBefore <= notAfter else { return nil }

        let spkiDer = Data(bytes[spki.tlvStart..<spki.tlvEnd])
        let certDer = Data(bytes[0..<root.tlvEnd])
        let spkiHash = sha256Hex(spkiDer)
        return CertInfo(
            spkiSha256Hex: spkiHash,
            notBefore: notBefore,
            notAfter: notAfter,
            spkiDer: spkiDer,
            certDer: certDer
        )
    }

    /// Validate a stored pin: the certificate must parse and its SPKI hash
    /// must equal the expected lowercase hex `host_id`.
    static func validatePin(certDER: Data, expectedHostID: String) -> HostPin? {
        guard isHex64(expectedHostID),
              let info = certificateInfo(fromDER: certDER),
              info.spkiSha256Hex == expectedHostID else { return nil }
        return HostPin(hostId: expectedHostID, certDER: certDER)
    }
}

// MARK: - SAS matching code

enum PairingSas {
    private static let alphabet: [UInt8] = Array("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567".utf8)

    /// RFC 4648 base32 uppercase (A-Z, 2-7), no padding.
    static func base32Upper(_ bytes: Data) -> String {
        if bytes.isEmpty { return "" }
        var out: [UInt8] = []
        out.reserveCapacity((bytes.count * 8 + 4) / 5)
        var buffer = 0
        var bits = 0
        for byte in bytes {
            buffer = (buffer << 8) | Int(byte)
            bits += 8
            while bits >= 5 {
                bits -= 5
                out.append(alphabet[(buffer >> bits) & 0x1F])
            }
            buffer &= (1 << bits) - 1
        }
        if bits > 0 {
            out.append(alphabet[(buffer << (5 - bits)) & 0x1F])
        }
        return String(decoding: out, as: UTF8.self)
    }

    /// 60-bit matching code as XXXX-XXXX-XXXX from the exact wire strings.
    static func compute(
        sessionId: String,
        role: String,
        phoneNonceB64: String,
        hostNonceB64: String,
        phoneEphPubB64: String,
        hostEphPubB64: String,
        hostSpkiB64: String
    ) -> String {
        let material = "voxnote-pair-v1\n"
            + sessionId + "\n"
            + role + "\n"
            + phoneNonceB64 + "\n"
            + hostNonceB64 + "\n"
            + phoneEphPubB64 + "\n"
            + hostEphPubB64 + "\n"
            + hostSpkiB64
        let digest = Array(SHA256.hash(data: Data(material.utf8)))
        let firstEight = Data(digest.prefix(8))
        let chars = Array(base32Upper(firstEight).prefix(12))
        guard chars.count == 12 else { return base32Upper(firstEight) }
        return String(chars[0..<4]) + "-" + String(chars[4..<8]) + "-" + String(chars[8..<12])
    }
}

// MARK: - Host URL parsing (HTTPS only)

enum HostUrl {
    struct HostEntry {
        let host: String
        let port: Int?
    }

    /// Single stored host form: IPv6 literals are bracketed (`[::1]`).
    private static func canonicalHost(_ host: String) -> String {
        if host.contains(":") {
            if host.hasPrefix("[") && host.hasSuffix("]") {
                return host
            }
            return "[" + host + "]"
        }
        return host
    }

    static func parseEntry(raw: String) -> HostEntry? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return nil }
        let candidate: String
        if trimmed.contains("://") {
            candidate = trimmed
        } else if !trimmed.hasPrefix("[") && trimmed.filter({ $0 == ":" }).count > 1 {
            // Bare IPv6 literal (unbracketed): wrap it for URLComponents.
            candidate = "https://[" + trimmed + "]"
        } else {
            candidate = "https://" + trimmed
        }
        guard let components = URLComponents(string: candidate) else { return nil }
        guard let scheme = components.scheme?.lowercased(), scheme == "https" else { return nil }
        guard components.user == nil, components.password == nil else { return nil }
        guard let parsedHost = components.host, !parsedHost.isEmpty else { return nil }
        let portInfo = explicitPort(in: trimmed)
        guard portInfo.valid else { return nil }
        return HostEntry(host: canonicalHost(parsedHost), port: portInfo.port)
    }

    /// Extract an explicitly written port from the raw authority (after an
    /// optional scheme, up to the first "/", "?" or "#"). `valid == false`
    /// means the port text is malformed; `port == nil` means none was written.
    private static func explicitPort(in raw: String) -> (valid: Bool, port: Int?) {
        let withoutScheme: String
        if let range = raw.range(of: "://") {
            withoutScheme = String(raw[range.upperBound...])
        } else {
            withoutScheme = raw
        }
        let authority = String(
            withoutScheme.prefix(while: { $0 != "/" && $0 != "?" && $0 != "#" })
        )
        if authority.hasPrefix("[") {
            guard let close = authority.firstIndex(of: "]") else { return (false, nil) }
            let after = authority[authority.index(after: close)...]
            guard after.hasPrefix(":") else { return (true, nil) }
            let portText = String(after.dropFirst())
            guard let port = parsePort(portText) else { return (false, nil) }
            return (true, port)
        }
        let colonCount = authority.filter({ $0 == ":" }).count
        if colonCount == 0 { return (true, nil) }
        if colonCount > 1 { return (true, nil) }
        guard let colon = authority.firstIndex(of: ":") else { return (true, nil) }
        let portText = String(authority[authority.index(after: colon)...])
        guard let port = parsePort(portText) else { return (false, nil) }
        return (true, port)
    }

    private static func parsePort(_ text: String) -> Int? {
        let bytes = Array(text.utf8)
        guard !bytes.isEmpty else { return nil }
        var value = 0
        for byte in bytes {
            guard byte >= 48, byte <= 57 else { return nil }
            if value > 65_535 { return nil }
            value = value * 10 + Int(byte - 48)
        }
        guard value >= 1, value <= 65_535 else { return nil }
        return value
    }

    static func normalizeHost(raw: String) -> String? {
        parseEntry(raw: raw)?.host
    }

    static func baseUrl(host: String, port: Int) -> URL? {
        guard port >= 1, port <= 65_535 else { return nil }
        let trimmed = host.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        guard trimmed.rangeOfCharacter(from: .whitespacesAndNewlines) == nil else { return nil }
        guard !trimmed.contains("://"),
              !trimmed.contains("/"),
              !trimmed.contains("?"),
              !trimmed.contains("#"),
              !trimmed.contains("@") else { return nil }
        if trimmed.contains(":") {
            let bracketed = trimmed.hasPrefix("[") && trimmed.hasSuffix("]")
            let bareIPv6 = !trimmed.hasPrefix("[") && trimmed.filter({ $0 == ":" }).count > 1
            guard bracketed || bareIPv6 else { return nil }
        }
        guard let normalized = normalizeHost(raw: trimmed), !normalized.isEmpty else { return nil }
        guard !normalized.contains("/") else { return nil }
        guard let url = URL(string: "https://\(normalized):\(port)/"),
              url.scheme?.lowercased() == "https",
              url.host != nil else { return nil }
        return url
    }
}

// MARK: - Pinned URLSession delegate

final class PinnedSessionDelegate: NSObject, URLSessionDelegate, URLSessionTaskDelegate {
    private let pin: HostPin?
    private let observe: Bool
    private let lock = NSLock()
    private var _observedCertDER: Data?
    private var _observedCertInfo: CertInfo?
    private var _rejection: String?

    init(pin: HostPin?, observe: Bool) {
        self.pin = pin
        self.observe = observe
        super.init()
    }

    var observedCertDER: Data? {
        lock.lock()
        defer { lock.unlock() }
        return _observedCertDER
    }

    var observedCertInfo: CertInfo? {
        lock.lock()
        defer { lock.unlock() }
        return _observedCertInfo
    }

    var rejection: String? {
        lock.lock()
        defer { lock.unlock() }
        return _rejection
    }

    private func recordRejection(_ message: String) {
        lock.lock()
        _rejection = message
        lock.unlock()
    }

    private func recordObserved(der: Data, info: CertInfo) {
        lock.lock()
        _observedCertDER = der
        _observedCertInfo = info
        lock.unlock()
    }

    private static func leafCertificateDER(from trust: SecTrust) -> Data? {
        if let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate],
           let leaf = chain.first {
            return SecCertificateCopyData(leaf) as Data
        }
        let count = SecTrustGetCertificateCount(trust)
        if count > 0, let leaf = SecTrustGetCertificateAtIndex(trust, 0) {
            return SecCertificateCopyData(leaf) as Data
        }
        return nil
    }

    func urlSession(
        _ session: URLSession,
        didReceive challenge: URLAuthenticationChallenge,
        completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
    ) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust else {
            completionHandler(.performDefaultHandling, nil)
            return
        }
        if pin == nil && !observe {
            recordRejection("Host is not paired. Forget the host and pair again.")
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        guard let trust = challenge.protectionSpace.serverTrust else {
            recordRejection("Host identity could not be verified. Forget the host and pair again.")
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        guard let leafDER = Self.leafCertificateDER(from: trust) else {
            recordRejection("Host presented no certificate. Forget the host and pair again.")
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        guard let info = HostTLS.certificateInfo(fromDER: leafDER) else {
            recordRejection("Host identity could not be verified. Forget the host and pair again.")
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        let now = Date()
        guard now >= info.notBefore && now <= info.notAfter else {
            recordRejection("Host certificate is expired or not yet valid. Check the phone date and time, or forget the host and pair again.")
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        if let pin = pin {
            guard info.spkiSha256Hex == pin.hostId.lowercased() else {
                recordRejection("Host identity changed. Forget the host and pair again.")
                completionHandler(.cancelAuthenticationChallenge, nil)
                return
            }
        }
        if observe {
            recordObserved(der: leafDER, info: info)
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}
