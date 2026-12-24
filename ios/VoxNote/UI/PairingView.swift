import Foundation
import SwiftUI

/// Pair with a host using pairing v3: HTTPS only, a matching code shown on
/// both screens, and the host operator clicking Allow. No PIN.
struct PairingView: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.dismiss) private var dismiss

    /// True when the view is shown in a sheet as "add another host".
    var isSheet: Bool = false

    @State private var host = ""
    @State private var port = "9000"
    @State private var portEdited = false
    @State private var deviceName = ""

    var body: some View {
        Form {
            Section {
                Text(L10n.t("pair.intro"))
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }

            switch state.pairingState {
            case .idle, .beginning, .failed(_, _):
                formSection
            case .codes(let code, let role):
                codeSection(code: code, role: role, waiting: false)
            case .waiting(let code, let role):
                codeSection(code: code, role: role, waiting: true)
            case .done(let deviceName, _):
                Section {
                    Text(String(format: L10n.t("pair.success"), deviceName))
                        .font(.footnote)
                        .foregroundStyle(.primary)
                }
            }

            failureSection
        }
        .navigationTitle(L10n.t("pair.title"))
        .onAppear {
            if case .done(_, _) = state.pairingState {
                state.resetPairingState()
            } else if isSheet, case .failed(_, _) = state.pairingState {
                state.resetPairingState()
            }
            if deviceName.isEmpty {
                deviceName = state.settings.deviceName
            }
        }
        .onChange(of: state.pairingState) { newState in
            if isSheet, case .done(_, _) = newState {
                dismiss()
            }
        }
    }

    // MARK: - Sections

    @ViewBuilder
    private var formSection: some View {
        Section {
            labeledField(L10n.t("pair.host")) {
                TextField(L10n.t("pair.host.placeholder"), text: $host)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .keyboardType(.URL)
            }
            labeledField(L10n.t("pair.port")) {
                TextField(L10n.t("pair.port"), text: $port)
                    .keyboardType(.numberPad)
                    .onChange(of: port) { _ in
                        portEdited = true
                    }
            }
            labeledField(L10n.t("pair.device")) {
                TextField(L10n.t("pair.device.placeholder"), text: $deviceName)
            }
        }

        Section {
            Button {
                pair()
            } label: {
                HStack(spacing: 8) {
                    if isBeginning {
                        ProgressView()
                    }
                    Text(isBeginning ? L10n.t("pair.working") : L10n.t("pair.action"))
                }
                .frame(maxWidth: .infinity)
            }
            .disabled(
                isBeginning
                    || host.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            )
        }
    }

    @ViewBuilder
    private func codeSection(code: String, role: String, waiting: Bool) -> some View {
        Section {
            Text(L10n.t("pair.code.title"))
                .font(.headline)
            Text(String(format: L10n.t("pair.role.label"), roleLabel(role)))
                .font(.subheadline)
                .foregroundStyle(.secondary)
            Text(code)
                .font(.system(.title, design: .monospaced))
                .fontWeight(.bold)
                .textSelection(.enabled)
                .padding(.vertical, 4)
            Text(L10n.t("pair.code.hint"))
                .font(.footnote)
                .foregroundStyle(.secondary)
            if waiting {
                HStack(spacing: 10) {
                    ProgressView()
                    Text(L10n.t("pair.waiting"))
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
            }
            if !waiting {
                Button {
                    state.confirmPairing()
                } label: {
                    Text(L10n.t("pair.codesMatch"))
                        .frame(maxWidth: .infinity)
                }
            }
            Button {
                state.cancelPairing()
            } label: {
                Text(L10n.t("pair.cancel"))
                    .frame(maxWidth: .infinity)
            }
        }
    }

    @ViewBuilder
    private var failureSection: some View {
        if case .failed(let message, let detail) = state.pairingState {
            Section {
                VStack(alignment: .leading, spacing: 4) {
                    Text(message)
                        .font(.footnote)
                        .foregroundStyle(.red)
                    if let detail, !detail.isEmpty {
                        Text(L10n.t("pair.error.detail"))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .padding(.top, 4)
                        Text(detail)
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                    }
                }
            }
        }
    }

    // MARK: - Helpers

    @ViewBuilder
    private func labeledField<Content: View>(
        _ title: String,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title)
                .font(.caption)
                .foregroundStyle(.secondary)
            content()
        }
    }

    private var isBeginning: Bool {
        if case .beginning = state.pairingState { return true }
        return false
    }

    private func roleLabel(_ role: String) -> String {
        role == "owner" ? L10n.t("pair.role.owner") : L10n.t("pair.role.guest")
    }

    private func pair() {
        let trimmedHost = host.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedHost.isEmpty else { return }
        let trimmedName = deviceName.trimmingCharacters(in: .whitespacesAndNewlines)
        let effectivePort: Int?
        if !portEdited, let inlinePort = HostUrl.parseEntry(raw: trimmedHost)?.port {
            effectivePort = inlinePort
        } else {
            let trimmedPort = port.trimmingCharacters(in: .whitespacesAndNewlines)
            effectivePort = Int(trimmedPort)
        }
        state.beginPairing(
            host: trimmedHost,
            port: effectivePort,
            deviceName: trimmedName
        )
    }
}
