import SwiftUI

/// The app entry point.
///
/// Three tabs: Dictation, Meeting, History. Settings live behind the gear in
/// the navigation bar. The whole UI is built on one [AppState], which is
/// created once and owned by the app.
@main
struct VoxNoteApp: App {
    @StateObject private var state = AppState()

    init() {
        // The language choice is read before the first screen is drawn.
        L10n.setLanguage(UserDefaults.standard.string(forKey: "ui_language") ?? "system")
    }

    var body: some Scene {
        WindowGroup {
            RootView()
                .environmentObject(state)
                // The id changes when the language changes, which rebuilds
                // every screen so the new strings show up at once.
                .id(state.languageRevision)
                .onAppear {
                    state.prune()
                }
        }
    }
}
