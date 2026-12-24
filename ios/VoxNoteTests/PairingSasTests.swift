import XCTest
@testable import VoxNote

final class PairingSasTests: XCTestCase {
    // Fixture certificates generated once with cryptography (EC P-256,
    // self-signed). Their DER SPKI SHA-256 is the expected host_id.
    private let validCertBase64 = "MIIBUzCB+aADAgECAhASNFZ4kKvN7xI0VniQq83vMAoGCCqGSM49BAMCMB0xGzAZBgNVBAMMEnZveG5vdGUtdGVzdC12YWxpZDAeFw0yMDAxMDEwMDAwMDBaFw0zNjAxMDEwMDAwMDBaMB0xGzAZBgNVBAMMEnZveG5vdGUtdGVzdC12YWxpZDBZMBMGByqGSM49AgEGCCqGSM49AwEHA0IABKIqGuNkGjJcxg6AfsSw3u4taZtKJ3X4/ukZifslFhHx3Y7UtDSe2aLP/0sTnAFVyHXALqdxN8FDYIjvIiV4iimjGzAZMBcGA1UdEQQQMA6CDHZveG5vdGUtaG9zdDAKBggqhkjOPQQDAgNJADBGAiEAzzew0LeTGod9uTAZAnErgPKxBnb5MN9q81h9pKQye7sCIQCHn3tRI0ulRCQDnzh1w2E/EXxddsOaNuGgx88i5ioMhw=="
    private let validHostId = "030d4b528688e2d1fe314114736130e9287273ff69a8a61b3c8a38542f24a426"

    private let expiredCertBase64 = "MIIBVjCB/aADAgECAhAiNFZ4kKvN7xI0VniQq83vMAoGCCqGSM49BAMCMB8xHTAbBgNVBAMMFHZveG5vdGUtdGVzdC1leHBpcmVkMB4XDTIwMDEwMTAwMDAwMFoXDTIwMDIwMTAwMDAwMFowHzEdMBsGA1UEAwwUdm94bm90ZS10ZXN0LWV4cGlyZWQwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAAQz0CArKF1CQCgdVTnW3Xn/f4VCUxTy5J87W6v9Npwj6mYxIrZA6milr0il4ZYa0lATsmkubkwXq35sUlZVArAAoxswGTAXBgNVHREEEDAOggx2b3hub3RlLWhvc3QwCgYIKoZIzj0EAwIDSAAwRQIgBMut7aCQ5FZHwitEvGMsVO7ApL/Fi+J+nDJHWJXnauICIQCytTl8C7+nYdMHdfJZkGGJ2/n0iKjahkVEV8jJ/3+LZw=="
    private let expiredHostId = "c27ad89e632afb7c9d81289d0de5ddb273eed80996be58eca719862e946fc9b3"

    private let generalizedCertBase64 = "MIIBYjCCAQmgAwIBAgIQMjRWeJCrze8SNFZ4kKvN7zAKBggqhkjOPQQDAjAjMSEwHwYDVQQDDBh2b3hub3RlLXRlc3QtZ2VuZXJhbGl6ZWQwIhgPMjA1MDAxMDEwMDAwMDBaGA8yMDYwMDEwMTAwMDAwMFowIzEhMB8GA1UEAwwYdm94bm90ZS10ZXN0LWdlbmVyYWxpemVkMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEQhAhhsWzCSQBBeduPwpqyDOVjLqJ+JHjeSX2lq/i1t1kU0QRhWgVUsZ8/riqtgs+fQTBLnLJuGMQUsLIAACGLqMbMBkwFwYDVR0RBBAwDoIMdm94bm90ZS1ob3N0MAoGCCqGSM49BAMCA0cAMEQCIFJX44gVUpFqWe4FhJXW/bMVJjXBnA7onJ8j7iZ7CSPaAiApqxIc0eI8kW1PeE99x7/uxuQlRfbJjIRF/Vc8ibM16g=="
    private let generalizedHostId = "41f442bc6662f9e54398d39a0ba5a3caac9dc172d9c15ee5324c79377b7e5772"

    private let deviceId = "0123456789abcdef0123456789abcdef"

    private func certData(_ base64: String) -> Data {
        Data(base64Encoded: base64)!
    }

    // MARK: - SAS

    func testFrozenSasVector() {
        let code = PairingSas.compute(
            sessionId: "0123456789abcdef0123456789abcdef",
            role: "guest",
            phoneNonceB64: "AAECAwQFBgcICQoLDA0ODw",
            hostNonceB64: "EBESExQVFhcYGRobHB0eHw",
            phoneEphPubB64: "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEAhfmF_C2RDkoJ4-WmZ5pojpPLBUr321s32bluAKC1O0ZSn3ry5dxLS3aPKhaqHZaVvRfx1hZllLyiXxlMG5XlA",
            hostEphPubB64: "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE1lqTl3yqPRsIGFL_V6eeRl8WYFdzBLrq1QXdOkhYnPNQGF6JU3LfYiHqOhN1V-Rz_dtnVfBb1QfDxTP86ckShQ",
            hostSpkiB64: "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEUadYCDOJjqGxg8vXNQpAmQeMbvHB4Y6XDNdoMDXyXn0BEFInErC1p8_wgWhUhphKlOaDHtrEbnNg-p2DSnqBoQ"
        )
        XCTAssertEqual(code, "XCRT-JV53-K3PK")
    }

    func testBase32UpperMatchesRFC4648() {
        XCTAssertEqual(PairingSas.base32Upper(Data()), "")
        XCTAssertEqual(PairingSas.base32Upper(Data("foobar".utf8)), "MZXW6YTBOI")
        XCTAssertEqual(PairingSas.base32Upper(Data([0x00])), "AA")
        XCTAssertEqual(PairingSas.base32Upper(Data([0xff])), "74")
    }

    // MARK: - Encodings

    func testBase64UrlRoundTripAndCanonicalDecode() {
        XCTAssertEqual(HostTLS.base64url(Data([0xfb, 0xff])), "-_8")
        XCTAssertEqual(HostTLS.base64urlDecodeCanonical("-_8"), Data([0xfb, 0xff]))

        XCTAssertNil(HostTLS.base64urlDecodeCanonical("AA=="))
        XCTAssertNil(HostTLS.base64urlDecodeCanonical("AA="))
        XCTAssertNil(HostTLS.base64urlDecodeCanonical("AB"))
        XCTAssertNil(HostTLS.base64urlDecodeCanonical("A"))
        XCTAssertNil(HostTLS.base64urlDecodeCanonical("A+"))
        XCTAssertNil(HostTLS.base64urlDecodeCanonical("A/"))
        XCTAssertNil(HostTLS.base64urlDecodeCanonical("AA A"))

        let decoded = HostTLS.base64urlDecodeCanonical("AAECAwQFBgcICQoLDA0ODw")
        XCTAssertEqual(decoded?.count, 16)
        XCTAssertEqual(decoded?.first, 0)
        XCTAssertEqual(decoded?.last, 15)

        let nonce = HostTLS.randomNonce16()
        XCTAssertEqual(nonce.count, 16)
    }

    func testHexAndSessionIdValidation() {
        XCTAssertTrue(HostTLS.isHex64(validHostId))
        XCTAssertFalse(HostTLS.isHex64("not-hex"))
        XCTAssertFalse(HostTLS.isHex64(validHostId.uppercased()))
        XCTAssertTrue(HostTLS.isSessionId("0123456789abcdef0123456789abcdef"))
        XCTAssertFalse(HostTLS.isSessionId("0123456789abcdef0123456789abcde"))
    }

    // MARK: - Host URL

    func testHostUrlParseEntryCases() {
        let bare = HostUrl.parseEntry(raw: "192.168.1.50")
        XCTAssertEqual(bare?.host, "192.168.1.50")
        XCTAssertNil(bare?.port)

        let inlinePort = HostUrl.parseEntry(raw: "192.168.1.50:9443")
        XCTAssertEqual(inlinePort?.host, "192.168.1.50")
        XCTAssertEqual(inlinePort?.port, 9443)

        let fullURL = HostUrl.parseEntry(raw: "https://host:9443/path")
        XCTAssertEqual(fullURL?.host, "host")
        XCTAssertEqual(fullURL?.port, 9443)

        let noPort = HostUrl.parseEntry(raw: "https://host")
        XCTAssertEqual(noPort?.host, "host")
        XCTAssertNil(noPort?.port)

        let explicit443 = HostUrl.parseEntry(raw: "https://host:443")
        XCTAssertEqual(explicit443?.host, "host")
        XCTAssertEqual(explicit443?.port, 443)

        XCTAssertNil(HostUrl.parseEntry(raw: "http://host"))
        XCTAssertNil(HostUrl.parseEntry(raw: "https://user:pw@host"))
        XCTAssertNil(HostUrl.parseEntry(raw: ""))
        XCTAssertNil(HostUrl.parseEntry(raw: "   "))
        XCTAssertNil(HostUrl.parseEntry(raw: "https://host:0"))
        XCTAssertNil(HostUrl.parseEntry(raw: "https://host:70000"))
        XCTAssertNil(HostUrl.parseEntry(raw: "https://host:abc"))

        let ipv6 = HostUrl.parseEntry(raw: "https://[::1]:9443")
        XCTAssertEqual(ipv6?.host, "[::1]")
        XCTAssertEqual(ipv6?.port, 9443)

        let ipv6NoScheme = HostUrl.parseEntry(raw: "[::1]:9443")
        XCTAssertEqual(ipv6NoScheme?.host, "[::1]")
        XCTAssertEqual(ipv6NoScheme?.port, 9443)

        let bareIPv6 = HostUrl.parseEntry(raw: "::1")
        XCTAssertEqual(bareIPv6?.host, "[::1]")
        XCTAssertNil(bareIPv6?.port)

        XCTAssertEqual(HostUrl.normalizeHost(raw: "::1"), "[::1]")
        XCTAssertEqual(HostUrl.normalizeHost(raw: "https://[::1]"), "[::1]")
    }

    func testHostUrlBaseUrlIsHttpsOnly() {
        let url = HostUrl.baseUrl(host: "192.168.1.50", port: 9000)
        XCTAssertEqual(url?.scheme, "https")
        XCTAssertEqual(url?.port, 9000)
        XCTAssertEqual(url?.absoluteString, "https://192.168.1.50:9000/")

        let ipv6Url = HostUrl.baseUrl(host: "[::1]", port: 9443)
        XCTAssertEqual(ipv6Url?.absoluteString, "https://[::1]:9443/")

        XCTAssertNil(HostUrl.baseUrl(host: "http://192.168.1.50", port: 9000))
        XCTAssertNil(HostUrl.baseUrl(host: "192.168.1.50/evil", port: 9000))
        XCTAssertNil(HostUrl.baseUrl(host: "192.168.1.50", port: 0))
        XCTAssertNil(HostUrl.baseUrl(host: "192.168.1.50", port: 70_000))
    }

    // MARK: - Certificate parsing and pinning

    func testCertificateInfoValidCert() {
        let cert = certData(validCertBase64)
        guard let info = HostTLS.certificateInfo(fromDER: cert) else {
            return XCTFail("valid fixture certificate should parse")
        }
        XCTAssertEqual(info.spkiSha256Hex, validHostId)
        XCTAssertEqual(info.spkiDer.count, 91)
        XCTAssertEqual(info.certDer, cert)
        XCTAssertEqual(info.notBefore, Date(timeIntervalSince1970: 1_577_836_800))
        XCTAssertEqual(info.notAfter, Date(timeIntervalSince1970: 2_082_758_400))
        XCTAssertLessThan(info.notBefore, info.notAfter)
        XCTAssertTrue(HostTLS.isValidP256SpkiDer(info.spkiDer))
        XCTAssertNotNil(HostTLS.validatePin(certDER: cert, expectedHostID: validHostId))
    }

    func testCertificateInfoExpiredCert() {
        let cert = certData(expiredCertBase64)
        guard let info = HostTLS.certificateInfo(fromDER: cert) else {
            return XCTFail("expired fixture certificate should parse")
        }
        XCTAssertEqual(info.spkiSha256Hex, expiredHostId)
        XCTAssertEqual(info.notBefore, Date(timeIntervalSince1970: 1_577_836_800))
        XCTAssertEqual(info.notAfter, Date(timeIntervalSince1970: 1_580_515_200))
        XCTAssertLessThan(info.notBefore, info.notAfter)
        let now = Date()
        XCTAssertFalse(now >= info.notBefore && now <= info.notAfter)
        XCTAssertGreaterThan(now, info.notAfter)
    }

    func testCertificateInfoGeneralizedTimeCert() {
        let cert = certData(generalizedCertBase64)
        guard let info = HostTLS.certificateInfo(fromDER: cert) else {
            return XCTFail("GeneralizedTime fixture certificate should parse")
        }
        XCTAssertEqual(info.spkiSha256Hex, generalizedHostId)
        XCTAssertEqual(info.notBefore, Date(timeIntervalSince1970: 2_524_608_000))
        XCTAssertEqual(info.notAfter, Date(timeIntervalSince1970: 2_840_140_800))
        XCTAssertLessThan(info.notBefore, info.notAfter)
    }

    func testCertificateInfoRejectsMalformedInput() {
        let cert = certData(validCertBase64)
        XCTAssertNil(HostTLS.certificateInfo(fromDER: Data()))
        XCTAssertNil(HostTLS.certificateInfo(fromDER: Data([0x30, 0x00])))
        XCTAssertNil(HostTLS.certificateInfo(fromDER: Data(cert.prefix(20))))
        XCTAssertNil(HostTLS.certificateInfo(fromDER: Data([0x30, 0x82, 0x00, 0x01])))
    }

    func testValidatePinRejectsWrongHostIdAndMalformedCert() {
        let cert = certData(validCertBase64)
        XCTAssertNil(HostTLS.validatePin(certDER: cert, expectedHostID: expiredHostId))
        XCTAssertNil(HostTLS.validatePin(certDER: cert, expectedHostID: "not-hex"))
        XCTAssertNil(HostTLS.validatePin(certDER: Data([0x30, 0x00]), expectedHostID: validHostId))
        XCTAssertNil(HostTLS.validatePin(certDER: Data(), expectedHostID: validHostId))
    }

    func testPairingKeyProducesP256Spki() {
        let key = HostTLS.PairingKey()
        XCTAssertEqual(key.spkiDer.count, 91)
        XCTAssertTrue(HostTLS.isValidP256SpkiDer(key.spkiDer))
        XCTAssertEqual(key.spkiBase64Url, HostTLS.base64url(key.spkiDer))
        XCTAssertFalse(HostTLS.isValidP256SpkiDer(Data([0x30, 0x00])))
    }

    // MARK: - Pairing approval validator

    private func approvedResponse(
        hostIdOverride: String? = nil,
        role: String? = "guest",
        token: String? = "token-abc"
    ) -> PairCompletePollResponse {
        PairCompletePollResponse(
            status: "approved",
            sessionId: "0123456789abcdef0123456789abcdef",
            role: role,
            deviceId: deviceId,
            token: token,
            name: "iPhone",
            hostId: hostIdOverride ?? validHostId
        )
    }

    private func meResponse(
        deviceIdOverride: String? = nil,
        role: String = "guest",
        hostIdOverride: String? = nil,
        spkiOverride: String? = nil
    ) -> PairMeResponse {
        PairMeResponse(
            deviceId: deviceIdOverride ?? deviceId,
            name: "iPhone",
            role: role,
            scopes: ["transcribe"],
            hostId: hostIdOverride ?? validHostId,
            spkiSha256: spkiOverride ?? validHostId,
            remoteOutputAllowed: false
        )
    }

    private func errorKindName(_ error: Error) -> String {
        guard let apiError = error as? APIError else { return "other" }
        switch apiError.kind {
        case .unreachable:
            return "unreachable"
        case .unauthorized:
            return "unauthorized"
        case .server(let code):
            return "server-\(code)"
        case .malformed:
            return "malformed"
        case .noSpeech:
            return "noSpeech"
        case .identity:
            return "identity"
        }
    }

    private func assertApprovalFails(
        approved: PairCompletePollResponse,
        me: PairMeResponse,
        kind: String,
        file: StaticString = #filePath,
        line: UInt = #line
    ) {
        let pin = HostPin(hostId: validHostId, certDER: Data())
        XCTAssertThrowsError(
            try PairingApproval.validate(
                approved: approved,
                me: me,
                pin: pin,
                expectedRole: "guest"
            ),
            file: file,
            line: line
        ) { error in
            XCTAssertEqual(self.errorKindName(error), kind, file: file, line: line)
        }
    }

    func testApprovalValidationSuccess() throws {
        let pin = HostPin(hostId: validHostId, certDER: Data())
        let me = try PairingApproval.validate(
            approved: approvedResponse(),
            me: meResponse(),
            pin: pin,
            expectedRole: "guest"
        )
        XCTAssertEqual(me.deviceId, deviceId)
        XCTAssertEqual(me.role, "guest")
        XCTAssertEqual(me.hostId, validHostId)
    }

    func testApprovalRejectsWrongApprovedHostId() {
        assertApprovalFails(
            approved: approvedResponse(hostIdOverride: expiredHostId),
            me: meResponse(),
            kind: "identity"
        )
    }

    func testApprovalRejectsDeviceIdMismatch() {
        assertApprovalFails(
            approved: approvedResponse(),
            me: meResponse(deviceIdOverride: "ffffffffffffffffffffffffffffffff"),
            kind: "identity"
        )
    }

    func testApprovalRejectsMeHostIdMismatch() {
        assertApprovalFails(
            approved: approvedResponse(),
            me: meResponse(hostIdOverride: expiredHostId),
            kind: "identity"
        )
    }

    func testApprovalRejectsSpkiHashMismatch() {
        assertApprovalFails(
            approved: approvedResponse(),
            me: meResponse(spkiOverride: expiredHostId),
            kind: "identity"
        )
    }

    func testApprovalRejectsRoleMismatch() {
        assertApprovalFails(
            approved: approvedResponse(role: "owner"),
            me: meResponse(),
            kind: "malformed"
        )
        assertApprovalFails(
            approved: approvedResponse(),
            me: meResponse(role: "owner"),
            kind: "malformed"
        )
        assertApprovalFails(
            approved: approvedResponse(role: nil),
            me: meResponse(role: "owner"),
            kind: "malformed"
        )
    }

    func testApprovalRejectsMissingToken() {
        assertApprovalFails(
            approved: approvedResponse(token: nil),
            me: meResponse(),
            kind: "malformed"
        )
        assertApprovalFails(
            approved: approvedResponse(token: ""),
            me: meResponse(),
            kind: "malformed"
        )
    }
}
