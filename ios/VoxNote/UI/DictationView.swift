import Foundation
import SwiftUI
import UIKit
import UniformTypeIdentifiers

/// One short dictation: record, send, copy.
struct DictationView: View {
    @EnvironmentObject private var state: AppState
    @State private var importing = false

    private var isRecording: Bool {
        state.dictationState == .recording
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 16) {
                HealthBadge(state: state.health)

                Text(L10n.t("dictation.empty"))
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)

                transcript

                recordButton

                destinationPicker

                statusLine
            }
            .padding()
            .navigationTitle(L10n.t("dictation.title"))
            .settingsToolbar()
            .fileImporter(
                isPresented: $importing,
                allowedContentTypes: [.audio, .movie],
                allowsMultipleSelection: false
            ) { result in
                switch result {
                case .success(let urls):
                    if let url = urls.first {
                        state.transcribeFile(url: url)
                    }
                case .failure(let error):
                    state.statusMessage = error.localizedDescription
                }
            }
        }
    }

    private var transcript: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(state.liveText)
                .font(.system(.body, design: .monospaced))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(12)
                .frame(minHeight: 140, alignment: .topLeading)
                .background(Color.secondary.opacity(0.12), in: RoundedRectangle(cornerRadius: 10))
                .textSelection(.enabled)

            Button {
                copyLiveText()
            } label: {
                Label(L10n.t("dictation.copy"), systemImage: "doc.on.doc")
            }
            .buttonStyle(.bordered)
            .disabled(state.liveText.isEmpty)
        }
    }

    private var recordButton: some View {
        VStack(spacing: 8) {
            Button {
                if isRecording {
                    state.stopDictation()
                } else {
                    state.statusMessage = nil
                    state.startDictation()
                }
            } label: {
                Label(
                    isRecording ? L10n.t("dictation.stop") : L10n.t("dictation.start"),
                    systemImage: isRecording ? "stop.circle.fill" : "mic.circle.fill"
                )
                .font(.title2.weight(.semibold))
                .frame(maxWidth: .infinity)
                .padding(.vertical, 20)
            }
            .buttonStyle(.borderedProminent)
            .tint(isRecording ? Color.red : Color.accentColor)
            .disabled(state.dictationState == .uploading)

            if isRecording {
                Button(role: .destructive) {
                    state.cancelDictation()
                } label: {
                    Label(L10n.t("dictation.cancel"), systemImage: "xmark.circle")
                }
                .buttonStyle(.bordered)
            }

            Button {
                importing = true
            } label: {
                Label(L10n.t("dictation.import"), systemImage: "doc.badge.plus")
            }
            .buttonStyle(.bordered)
            .disabled(state.dictationState == .recording || state.dictationState == .uploading)
        }
    }

    private var destinationPicker: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(L10n.t("dictation.destination"))
                .font(.subheadline)
            Picker(L10n.t("dictation.destination"), selection: destinationBinding) {
                Text(L10n.t("dictation.destination.phone")).tag("phone")
                if state.remoteOutputAllowed {
                    Text(L10n.t("dictation.destination.host")).tag("host")
                }
                Text(L10n.t("dictation.destination.notes")).tag("notes")
            }
            .pickerStyle(.segmented)
            if !state.remoteOutputAllowed {
                Text(L10n.t("dictation.hostNotAllowed"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var destinationBinding: Binding<String> {
        Binding(
            get: { state.outputDestination },
            set: { newValue in
                state.setOutputDestination(newValue)
            }
        )
    }

    @ViewBuilder
    private var statusLine: some View {
        switch state.dictationState {
        case .idle:
            if let message = state.statusMessage {
                Text(message)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        case .recording:
            Label(L10n.t("dictation.status.recording"), systemImage: "waveform")
                .font(.footnote)
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .leading)
        case .uploading:
            HStack(spacing: 8) {
                ProgressView()
                Text(L10n.t("dictation.status.uploading"))
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        case .failed(let message):
            Text(message)
                .font(.footnote)
                .foregroundStyle(.red)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func copyLiveText() {
        UIPasteboard.general.string = state.liveText
        state.statusMessage = L10n.t("dictation.copied")
    }
}
