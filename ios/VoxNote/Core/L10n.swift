import Foundation

/// Runtime localization.
///
/// SwiftUI's implicit `Text("key")` lookup follows the device language and
/// cannot be switched inside the app. The user asked for an in-app language
/// selector, so every string goes through here and is resolved against the
/// bundle of the chosen language. Changing the language therefore takes
/// effect immediately, with no restart.
enum L10n {
    /// "system" follows the device language.
    private static var chosen: String = "system"

    private static var bundles: [String: Bundle] = [:]

    /// The languages the app ships.
    static let supported = ["en", "de", "ru", "uk"]

    static func setLanguage(_ tag: String) {
        chosen = supported.contains(tag) ? tag : "system"
    }

    static var currentLanguage: String { chosen }

    /// The language the app currently shows.
    static var effectiveLanguage: String {
        if chosen != "system" { return chosen }
        let preferred = Locale.preferredLanguages.first ?? "en"
        let tag = preferred.split(separator: "-").first.map(String.init) ?? "en"
        return supported.contains(tag) ? tag : "en"
    }

    /// Look up [key] in the active language, falling back to English and
    /// then to the key itself so a missing string is visible, not blank.
    static func t(_ key: String) -> String {
        if let bundle = bundle(for: effectiveLanguage),
           let value = bundle.localizedString(forKey: key, value: nil, table: nil),
           !value.isEmpty, value != key {
            return value
        }
        if let fallback = bundle(for: "en"),
           let value = fallback.localizedString(forKey: key, value: nil, table: nil),
           !value.isEmpty, value != key {
            return value
        }
        return key
    }

    private static func bundle(for language: String) -> Bundle? {
        if let cached = bundles[language] { return cached }
        guard let path = Bundle.main.path(forResource: language, ofType: "lproj"),
              let bundle = Bundle(path: path) else { return nil }
        bundles[language] = bundle
        return bundle
    }

    /// The name of a language, shown in that language.
    static func displayName(for language: String) -> String {
        switch language {
        case "en": return "English"
        case "de": return "Deutsch"
        case "ru": return "Русский"
        case "uk": return "Українська"
        default: return "System"
        }
    }
}
