import Foundation
import SwiftUI

/// The three screens of the app.
///
/// An unpaired app shows the pairing form instead, because nothing can be
/// recorded or sent before there is a host to send to.
struct RootView: View {
    @EnvironmentObject private var state: AppState

    var body: some View {
        Group {
            if state.settings.isPaired {
                tabs
            } else {
                NavigationStack {
                    PairingView()
                        .settingsToolbar()
                }
            }
        }
    }

    private var tabs: some View {
        TabView {
            DictationView()
                .tabItem {
                    Label(L10n.t("tab.dictation"), systemImage: "mic")
                }
            MeetingView(meeting: state.meeting)
                .tabItem {
                    Label(L10n.t("tab.meeting"), systemImage: "record.circle")
                }
            NotesView()
                .tabItem {
                    Label(L10n.t("tab.notes"), systemImage: "note.text")
                }
            HistoryView()
                .tabItem {
                    Label(L10n.t("tab.history"), systemImage: "clock.arrow.circlepath")
                }
        }
    }
}

/// The gear in the navigation bar plus the settings sheet it opens.
///
/// A toolbar only renders inside a navigation container, so this modifier is
/// applied to the content of each tab's own NavigationStack. The sheet state
/// lives here, which keeps the three screens free of duplicated plumbing.
struct SettingsToolbar: ViewModifier {
    @EnvironmentObject private var state: AppState
    @State private var showingSettings = false

    func body(content: Content) -> some View {
        content
            .toolbar {
                ToolbarItem(placement: .navigationBarTrailing) {
                    Button {
                        showingSettings = true
                    } label: {
                        Image(systemName: "gearshape")
                    }
                    .accessibilityLabel(L10n.t("settings.title"))
                }
            }
            .sheet(isPresented: $showingSettings) {
                NavigationStack {
                    SettingsView()
                        .environmentObject(state)
                        .toolbar {
                            ToolbarItem(placement: .navigationBarTrailing) {
                                Button(L10n.t("ui.close")) {
                                    showingSettings = false
                                }
                            }
                        }
                }
            }
    }
}

extension View {
    /// Adds the settings gear to the screen. Apply it inside a NavigationStack.
    func settingsToolbar() -> some View {
        modifier(SettingsToolbar())
    }
}

/// A small status line that says what the host is doing.
struct HealthBadge: View {
    let state: AppState.HealthState

    private var text: String {
        switch state {
        case .unknown:
            return L10n.t("ui.status.unknown")
        case .checking:
            return L10n.t("ui.status.checking")
        case .ready(_):
            return L10n.t("ui.status.ready")
        case .loading:
            return L10n.t("ui.status.loading")
        case .offline:
            return L10n.t("ui.status.offline")
        case .identityProblem(_):
            return L10n.t("ui.status.identityProblem")
        }
    }

    private var color: Color {
        switch state {
        case .ready(_):
            return .green
        case .loading, .checking:
            return .orange
        case .offline, .identityProblem(_):
            return .red
        case .unknown:
            return .secondary
        }
    }

    var body: some View {
        HStack(spacing: 6) {
            Circle()
                .fill(color)
                .frame(width: 8, height: 8)
            Text(text)
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// A level bar whose filled part grows with the microphone level.
struct LevelMeter: View {
    let level: Float

    var body: some View {
        GeometryReader { geometry in
            ZStack(alignment: .leading) {
                Capsule()
                    .fill(Color.secondary.opacity(0.2))
                Capsule()
                    .fill(Color.green)
                    .frame(width: geometry.size.width * CGFloat(filledFraction))
            }
        }
        .frame(height: 8)
    }

    private var filledFraction: Float {
        max(0, min(1, level))
    }
}
