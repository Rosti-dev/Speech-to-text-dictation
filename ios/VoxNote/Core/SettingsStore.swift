import Foundation
import Security

/// Minimal Keychain wrapper. The bearer token must never sit in
/// `UserDefaults` (which is backed up and readable in a file dump).
enum Keychain {
    private static let service = "com.voxnote.host"

    static func set(_ value: String, for key: String) {
        let data = Data(value.utf8)
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key
        ]
        SecItemDelete(query as CFDictionary)
        var attributes = query
        attributes[kSecValueData as String] = data
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlock
        SecItemAdd(attributes as CFDictionary, nil)
    }

    static func get(_ key: String) -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne
        ]
        var result: AnyObject?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    static func delete(_ key: String) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key
        ]
        SecItemDelete(query as CFDictionary)
    }
}

/// Everything the app remembers.
///
/// Plain values live in `UserDefaults`. Tokens live in the Keychain, one per
/// host profile, so switching hosts can never send the wrong credential.
final class SettingsStore {
    private enum Key {
        static let profiles = "host_profiles"
        static let activeProfile = "active_host_profile"
        static let legacyHost = "host_url"
        static let legacyPort = "host_port"
        static let deviceName = "device_name"
        static let outputDestination = "output_destination"
        static let fillerCleanup = "filler_cleanup"
        static let transcriptionLanguage = "language_code"
        static let uiLanguage = "ui_language"
        static let meetingSegmentSeconds = "meeting_segment_seconds"
        static let recordCalls = "record_calls"
        static let retentionDays = "metadata_retention_days"
        static let pauseMediaWhileRecording = "pause_media_while_recording"
        static let remoteOutputGrantedPrefix = "remote_output_granted_"
    }

    private let defaults: UserDefaults
    private let encoder = JSONEncoder()
    private let decoder = JSONDecoder()

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        migrateLegacyHostOnce()
    }

    // MARK: - Host profiles

    var profiles: [HostProfile] {
        get {
            guard let data = defaults.data(forKey: Key.profiles),
                  let decoded = try? decoder.decode([HostProfile].self, from: data) else {
                return []
            }
            return decoded
        }
        set {
            defaults.set(try? encoder.encode(newValue), forKey: Key.profiles)
        }
    }

    var activeProfileID: String? {
        get { defaults.string(forKey: Key.activeProfile) }
        set { defaults.set(newValue, forKey: Key.activeProfile) }
    }

    var activeProfile: HostProfile? {
        guard let id = activeProfileID else { return profiles.first }
        return profiles.first { $0.id == id } ?? profiles.first
    }

    /// The identity every job of the active host is frozen against.
    var activeIdentity: String {
        activeProfile?.identity ?? "unpaired"
    }

    func token(for profileID: String) -> String {
        Keychain.get("token_\(profileID)") ?? ""
    }

    func saveToken(_ token: String, for profileID: String) {
        Keychain.set(token, for: "token_\(profileID)")
    }

    func clearToken(for profileID: String) {
        Keychain.delete("token_\(profileID)")
    }

    func activeToken() -> String {
        guard let profile = activeProfile else { return "" }
        return token(for: profile.id)
    }

    /// The pinned certificate for a profile, validated against its `hostID`.
    func hostPin(for profile: HostProfile) -> HostPin? {
        guard let hostID = profile.hostID,
              let certBase64 = profile.certBase64,
              let certDER = HostTLS.dataFromBase64(certBase64) else { return nil }
        return HostTLS.validatePin(certDER: certDER, expectedHostID: hostID)
    }

    func activeHostPin() -> HostPin? {
        guard let profile = activeProfile else { return nil }
        return hostPin(for: profile)
    }

    /// Pairing v3 requires an https host, a valid port, a token and a
    /// validated pinned certificate. Legacy token-only profiles fail closed.
    func isCompleteProfile(_ profile: HostProfile, token: String) -> Bool {
        guard HostUrl.normalizeHost(raw: profile.host) != nil else { return false }
        guard profile.port >= 1, profile.port <= 65_535 else { return false }
        guard !token.isEmpty else { return false }
        return hostPin(for: profile) != nil
    }

    func profileIsComplete(_ profile: HostProfile) -> Bool {
        isCompleteProfile(profile, token: token(for: profile.id))
    }

    var isPaired: Bool {
        guard let profile = activeProfile else { return false }
        return isCompleteProfile(profile, token: token(for: profile.id))
    }

    @discardableResult
    func addProfile(
        name: String,
        host: String,
        port: Int,
        deviceName: String,
        token: String,
        hostID: String,
        certBase64: String,
        role: String? = nil,
        scopes: [String]? = nil
    ) -> HostProfile {
        let normalizedHost = HostUrl.normalizeHost(raw: host) ?? host
        let profile = HostProfile(
            id: UUID().uuidString.lowercased(),
            name: name.isEmpty ? normalizedHost : name,
            host: normalizedHost,
            port: port,
            deviceName: deviceName,
            identity: UUID().uuidString.lowercased(),
            hostID: hostID,
            certBase64: certBase64,
            role: role,
            scopes: scopes
        )
        profiles.append(profile)
        saveToken(token, for: profile.id)
        activeProfileID = profile.id
        return profile
    }

    func removeProfile(_ id: String) {
        if let removed = profiles.first(where: { $0.id == id }) {
            defaults.removeObject(
                forKey: "\(Key.remoteOutputGrantedPrefix)\(removed.identity)"
            )
        }
        profiles.removeAll { $0.id == id }
        clearToken(for: id)
        if activeProfileID == id {
            activeProfileID = profiles.first?.id
        }
    }

    /// Remove profiles left over from the pre-pairing-v3 era (token-only,
    /// no pinned certificate, or a non-https host). Explicit, called by
    /// AppState at startup, never from `init` so unit tests stay isolated.
    func discardLegacyProfiles() {
        let current = profiles
        var kept: [HostProfile] = []
        var removed: [HostProfile] = []
        for profile in current {
            let hasToken = !token(for: profile.id).isEmpty
            let hasHttpsHost = HostUrl.normalizeHost(raw: profile.host) != nil
            if hasToken && hasHttpsHost && hostPin(for: profile) != nil {
                kept.append(profile)
            } else {
                removed.append(profile)
            }
        }
        for profile in removed {
            clearToken(for: profile.id)
            defaults.removeObject(
                forKey: "\(Key.remoteOutputGrantedPrefix)\(profile.identity)"
            )
        }
        profiles = kept
        if let active = activeProfileID, kept.contains(where: { $0.id == active }) {
            activeProfileID = active
        } else {
            activeProfileID = kept.first?.id
        }
        defaults.removeObject(forKey: Key.legacyHost)
        defaults.removeObject(forKey: Key.legacyPort)
    }

    /// Turn a single-host setup into the first profile. Reusing the identity
    /// is what keeps already saved recordings valid.
    private func migrateLegacyHostOnce() {
        guard defaults.data(forKey: Key.profiles) == nil else { return }
        let legacyHost = defaults.string(forKey: Key.legacyHost) ?? ""
        let legacyPort = defaults.integer(forKey: Key.legacyPort)
        guard !legacyHost.isEmpty, legacyPort > 0 else { return }
        let profile = HostProfile(
            id: UUID().uuidString.lowercased(),
            name: legacyHost,
            host: legacyHost,
            port: legacyPort,
            deviceName: defaults.string(forKey: Key.deviceName) ?? "",
            identity: UUID().uuidString.lowercased()
        )
        profiles = [profile]
        activeProfileID = profile.id
        defaults.removeObject(forKey: Key.legacyHost)
        defaults.removeObject(forKey: Key.legacyPort)
    }

    // MARK: - Plain settings

    var deviceName: String {
        get { defaults.string(forKey: Key.deviceName) ?? "" }
        set { defaults.set(newValue, forKey: Key.deviceName) }
    }

    /// "phone" (commit into the phone), "host" (paste on the PC) or "notes"
    /// (save as a local note; client-side only).
    var outputDestination: String {
        get {
            let value = defaults.string(forKey: Key.outputDestination) ?? "phone"
            return (value == "host" || value == "notes") ? value : "phone"
        }
        set {
            let normalized = (newValue == "host" || newValue == "notes") ? newValue : "phone"
            defaults.set(normalized, forKey: Key.outputDestination)
        }
    }

    /// Keyed by the active host profile's identity: an approval for one host
    /// must never leak to another host profile.
    private var remoteOutputGrantedKey: String {
        "\(Key.remoteOutputGrantedPrefix)\(activeProfile?.identity ?? "unpaired")"
    }

    /// The last value /health gave for this device's PC paste permission.
    /// While the host is unreachable this remembered grant decides whether
    /// the computer destination is usable.
    var remoteOutputGranted: Bool {
        get { defaults.object(forKey: remoteOutputGrantedKey) as? Bool ?? false }
        set { defaults.set(newValue, forKey: remoteOutputGrantedKey) }
    }

    /// Forget one profile's remembered PC paste grant. Only a "host"
    /// destination falls back to "phone"; "notes" and "phone" are untouched.
    func clearRemoteOutputGrant(for identity: String) {
        defaults.removeObject(forKey: "\(Key.remoteOutputGrantedPrefix)\(identity)")
        if outputDestination == "host" {
            outputDestination = "phone"
        }
    }

    /// Pause other apps' audio while recording (default on). Turning it off
    /// mixes VoxNote's recording session with other audio.
    var pauseMediaWhileRecording: Bool {
        get { defaults.object(forKey: Key.pauseMediaWhileRecording) as? Bool ?? true }
        set { defaults.set(newValue, forKey: Key.pauseMediaWhileRecording) }
    }

    /// Destination a recording started right now should use. "host" falls
    /// back to "phone" unless this device has the host's remote-typing grant.
    var effectiveOutputDestination: String {
        let raw = outputDestination
        if raw == "host" && !remoteOutputGranted { return "phone" }
        return raw
    }

    var fillerCleanup: Bool {
        get { defaults.object(forKey: Key.fillerCleanup) as? Bool ?? true }
        set { defaults.set(newValue, forKey: Key.fillerCleanup) }
    }

    /// The label stored with a transcript. It is history only; the host
    /// auto-detects the spoken language.
    var transcriptionLanguage: String {
        get { defaults.string(forKey: Key.transcriptionLanguage) ?? "auto" }
        set { defaults.set(newValue, forKey: Key.transcriptionLanguage) }
    }

    /// The language of the app UI. "system" follows the device.
    var uiLanguage: String {
        get { defaults.string(forKey: Key.uiLanguage) ?? "system" }
        set { defaults.set(newValue, forKey: Key.uiLanguage) }
    }

    var meetingSegmentSeconds: Int {
        get {
            let value = defaults.integer(forKey: Key.meetingSegmentSeconds)
            return value == 0 ? 300 : value
        }
        set { defaults.set(max(60, min(newValue, 3_600)), forKey: Key.meetingSegmentSeconds) }
    }

    var recordCalls: Bool {
        get { defaults.object(forKey: Key.recordCalls) as? Bool ?? false }
        set { defaults.set(newValue, forKey: Key.recordCalls) }
    }

    /// 0 means never prune.
    var retentionDays: Int {
        get {
            let value = defaults.integer(forKey: Key.retentionDays)
            return value == 0 && defaults.object(forKey: Key.retentionDays) == nil ? 90 : value
        }
        set { defaults.set(max(0, min(newValue, 3_650)), forKey: Key.retentionDays) }
    }

    /// The frozen route of a job started right now.
    func currentTarget(routeAliases: [String] = []) -> JobTarget {
        let profile = activeProfile
        return JobTarget(
            hostIdentity: profile?.identity ?? "unpaired",
            host: profile?.host ?? "",
            port: profile?.port ?? 0,
            destination: effectiveOutputDestination,
            textFilters: fillerCleanup,
            routeAliases: routeAliases
        )
    }
}
