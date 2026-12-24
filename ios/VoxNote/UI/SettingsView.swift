import Foundation
import SwiftUI

/// Hosts, language, retention and the dictation options.
struct SettingsView: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.dismiss) private var dismiss

    @State private var addingHost = false
    @State private var confirmDisconnect = false
    @State private var confirmRemove = false
    @State private var removing: HostProfile?

    // SettingsStore is deliberately not observable, so every control keeps a
    // local mirror and writes the choice back to the store.
    @State private var profiles: [HostProfile] = []
    @State private var activeID: String?
    @State private var paired = false
    @State private var uiLanguage = "system"
    @State private var retentionDays = 90
    @State private var fillerCleanup = true
    @State private var pauseMedia = true

    var body: some View {
        Form {
            hostsSection
            identityProblemSection
            languageSection
            retentionSection
            destinationSection
            recordingSection
            disconnectSection
            versionSection
        }
        .navigationTitle(L10n.t("settings.title"))
        .onAppear(perform: load)
        .onChange(of: addingHost) { presented in
            if !presented { load() }
        }
        .sheet(
            isPresented: $addingHost,
            onDismiss: {
                if case .done(_, _) = state.pairingState {
                    state.resetPairingState()
                }
            }
        ) {
            NavigationStack {
                PairingView(isSheet: true)
                    .environmentObject(state)
                    .toolbar {
                        ToolbarItem(placement: .navigationBarTrailing) {
                            Button(L10n.t("ui.close")) {
                                addingHost = false
                            }
                        }
                    }
            }
        }
        .confirmationDialog(
            L10n.t("settings.hosts.remove"),
            isPresented: $confirmRemove,
            titleVisibility: .visible
        ) {
            Button(L10n.t("settings.hosts.remove"), role: .destructive) {
                if let profile = removing {
                    state.settings.removeProfile(profile.id)
                }
                removing = nil
                load()
                Task { @MainActor in
                    await state.refreshHealth()
                }
            }
            Button(L10n.t("history.cancel"), role: .cancel) {
                removing = nil
            }
        }
        .confirmationDialog(
            L10n.t("settings.disconnect"),
            isPresented: $confirmDisconnect,
            titleVisibility: .visible
        ) {
            Button(L10n.t("settings.disconnect"), role: .destructive) {
                state.disconnect()
                paired = false
                dismiss()
                Task { @MainActor in
                    await state.refreshHealth()
                }
            }
            Button(L10n.t("history.cancel"), role: .cancel) {}
        }
    }

    // MARK: - Sections

    @ViewBuilder
    private var hostsSection: some View {
        Section {
            ForEach(profiles) { profile in
                hostRow(profile)
            }
            Button(L10n.t("settings.hosts.add")) {
                addingHost = true
            }
        } header: {
            Text(L10n.t("settings.hosts"))
        } footer: {
            Text(L10n.t("settings.hosts.hint"))
        }
    }

    @ViewBuilder
    private var identityProblemSection: some View {
        if case .identityProblem(let message) = state.health {
            Section {
                VStack(alignment: .leading, spacing: 4) {
                    Text(L10n.t("settings.host.identityProblem"))
                        .font(.footnote)
                        .foregroundStyle(.red)
                    Text(message)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
    }

    private func hostRow(_ profile: HostProfile) -> some View {
        HStack(spacing: 12) {
            Button {
                select(profile)
            } label: {
                VStack(alignment: .leading, spacing: 2) {
                    Text(profile.name)
                        .foregroundStyle(.primary)
                    Text(String(format: "%@:%d", profile.host, profile.port))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            Text(hostStatus(profile))
                .font(.caption)
                .foregroundStyle(activeID == profile.id ? Color.accentColor : Color.secondary)

            Button(role: .destructive) {
                removing = profile
                confirmRemove = true
            } label: {
                Image(systemName: "trash")
            }
            .buttonStyle(.borderless)
            .accessibilityLabel(L10n.t("settings.hosts.remove"))
        }
    }

    @ViewBuilder
    private var languageSection: some View {
        Section {
            Picker(L10n.t("settings.language"), selection: languageBinding) {
                Text(L10n.t("settings.language.system")).tag("system")
                ForEach(L10n.supported, id: \.self) { tag in
                    Text(L10n.displayName(for: tag)).tag(tag)
                }
            }
        } footer: {
            Text(L10n.t("settings.language.hint"))
        }
    }

    @ViewBuilder
    private var retentionSection: some View {
        Section {
            Picker(L10n.t("settings.retention"), selection: retentionBinding) {
                Text(L10n.t("settings.retention.never")).tag(0)
                ForEach([30, 90, 180, 365], id: \.self) { days in
                    Text(String(format: L10n.t("settings.retention.days"), days)).tag(days)
                }
            }
        } footer: {
            Text(L10n.t("settings.retention.hint"))
        }
    }

    @ViewBuilder
    private var destinationSection: some View {
        Section {
            Picker(L10n.t("settings.destination"), selection: destinationBinding) {
                Text(L10n.t("dictation.destination.phone")).tag("phone")
                if state.remoteOutputAllowed {
                    Text(L10n.t("dictation.destination.host")).tag("host")
                }
                Text(L10n.t("dictation.destination.notes")).tag("notes")
            }
            if !state.remoteOutputAllowed {
                Text(L10n.t("dictation.hostNotAllowed"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Toggle(L10n.t("settings.filler"), isOn: fillerBinding)
        } footer: {
            Text(L10n.t("settings.filler.hint"))
        }
    }

    @ViewBuilder
    private var recordingSection: some View {
        Section {
            Toggle(L10n.t("settings.pauseMedia"), isOn: pauseMediaBinding)
        } header: {
            Text(L10n.t("settings.recording"))
        } footer: {
            Text(L10n.t("settings.pauseMedia.hint"))
        }
    }

    @ViewBuilder
    private var disconnectSection: some View {
        Section {
            Button(role: .destructive) {
                confirmDisconnect = true
            } label: {
                Text(L10n.t("settings.disconnect"))
            }
            .disabled(!paired)
        }
    }

    @ViewBuilder
    private var versionSection: some View {
        Section {
            HStack {
                Text(L10n.t("settings.version"))
                Spacer()
                Text(appVersion())
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    // MARK: - Bindings

    private var languageBinding: Binding<String> {
        Binding(
            get: { uiLanguage },
            set: { newValue in
                uiLanguage = newValue
                state.setUiLanguage(newValue)
            }
        )
    }

    private var retentionBinding: Binding<Int> {
        Binding(
            get: { retentionDays },
            set: { newValue in
                retentionDays = newValue
                state.settings.retentionDays = newValue
            }
        )
    }

    private var destinationBinding: Binding<String> {
        Binding(
            get: { state.outputDestination },
            set: { newValue in
                state.setOutputDestination(newValue)
            }
        )
    }

    private var fillerBinding: Binding<Bool> {
        Binding(
            get: { fillerCleanup },
            set: { newValue in
                fillerCleanup = newValue
                state.settings.fillerCleanup = newValue
            }
        )
    }

    private var pauseMediaBinding: Binding<Bool> {
        Binding(
            get: { pauseMedia },
            set: { newValue in
                pauseMedia = newValue
                state.settings.pauseMediaWhileRecording = newValue
            }
        )
    }

    // MARK: - Actions

    private func load() {
        profiles = state.settings.profiles
        activeID = state.settings.activeProfileID ?? profiles.first?.id
        paired = state.settings.isPaired
        uiLanguage = state.settings.uiLanguage
        retentionDays = state.settings.retentionDays
        fillerCleanup = state.settings.fillerCleanup
        pauseMedia = state.settings.pauseMediaWhileRecording
    }

    private func select(_ profile: HostProfile) {
        state.settings.activeProfileID = profile.id
        activeID = profile.id
        paired = state.settings.isPaired
        Task { @MainActor in
            await state.refreshHealth()
        }
    }

    private func hostStatus(_ profile: HostProfile) -> String {
        let complete = state.settings.profileIsComplete(profile)
        let base: String
        if activeID == profile.id && complete {
            base = L10n.t("settings.hosts.active")
        } else {
            base = complete ? L10n.t("settings.hosts.paired") : L10n.t("settings.hosts.notPaired")
        }
        guard let role = profile.role else { return base }
        let roleName = role == "owner" ? L10n.t("pair.role.owner") : L10n.t("pair.role.guest")
        return String(format: L10n.t("settings.host.role"), base, roleName)
    }

    private func appVersion() -> String {
        let info = Bundle.main.infoDictionary
        let version = info?["CFBundleShortVersionString"] as? String ?? ""
        let build = info?["CFBundleVersion"] as? String ?? ""
        switch (version.isEmpty, build.isEmpty) {
        case (false, false):
            return String(format: "%@ (%@)", version, build)
        case (false, true):
            return version
        case (true, false):
            return build
        default:
            return ""
        }
    }
}
