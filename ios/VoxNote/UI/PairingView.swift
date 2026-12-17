import Foundation
import SwiftUI

/// Connect to a host with the PIN the host shows.
struct PairingView: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.dismiss) private var dismiss

    /// True when the view is shown in a sheet as "add another host".
    var isSheet: Bool = false

    @State private var host = ""
    @State private var port = "9000"
    @State private var deviceName = ""
    @State private var pin = ""
    @State private var working = false
    @State private var errorMessage: String?

    var body: some View {
        Form {
            Section {
                Text(L10n.t("pair.intro"))
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }

            Section {
                labeledField(L10n.t("pair.host")) {
                    TextField(L10n.t("pair.host.placeholder"), text: $host)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                }
                labeledField(L10n.t("pair.port")) {
                    TextField(L10n.t("pair.port"), text: $port)
                        .keyboardType(.numberPad)
                }
                labeledField(L10n.t("pair.device")) {
                    TextField(L10n.t("pair.device.placeholder"), text: $deviceName)
                }
                labeledField(L10n.t("pair.pin")) {
                    SecureField(L10n.t("pair.pin"), text: $pin)
                        .textInputAutocapitalization(.characters)
                        .autocorrectionDisabled()
                }
            }

            Section {
                Button {
                    pair()
                } label: {
                    HStack(spacing: 8) {
                        if working {
                            ProgressView()
                        }
                        Text(working ? L10n.t("pair.working") : L10n.t("pair.action"))
                    }
                    .frame(maxWidth: .infinity)
                }
                .disabled(working || host.isEmpty || pin.isEmpty)
            }

            if let errorMessage {
                Section {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(L10n.t("pair.error.detail"))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Text(errorMessage)
                            .font(.footnote)
                            .foregroundStyle(.red)
                    }
                }
            }
        }
        .navigationTitle(L10n.t("pair.title"))
        .onAppear {
            if deviceName.isEmpty {
                deviceName = state.settings.deviceName
            }
        }
    }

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

    private func pair() {
        let trimmedHost = host.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedName = deviceName.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedPort = port.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let portNumber = Int(trimmedPort), portNumber > 0, portNumber <= 65_535 else {
            errorMessage = L10n.t("pair.error.unreachable")
            return
        }
        guard !trimmedHost.isEmpty, !pin.isEmpty else { return }

        working = true
        errorMessage = nil
        Task { @MainActor in
            let result = await state.pair(
                pin: pin,
                host: trimmedHost,
                port: portNumber,
                name: trimmedName
            )
            working = false
            switch result {
            case .success:
                pin = ""
                if !trimmedName.isEmpty {
                    state.settings.deviceName = trimmedName
                }
                if isSheet {
                    dismiss()
                }
            case .failure(let error):
                if let apiError = error as? APIError {
                    switch apiError.kind {
                    case .unauthorized:
                        errorMessage = L10n.t("pair.error.unauthorized")
                    case .unreachable:
                        errorMessage = L10n.t("pair.error.unreachable")
                    default:
                        errorMessage = apiError.message
                    }
                } else {
                    errorMessage = error.localizedDescription
                }
            }
        }
    }
}
