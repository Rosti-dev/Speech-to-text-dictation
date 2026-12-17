import Foundation
import SwiftUI
import UIKit

/// A long recording that is cut into segments.
struct MeetingView: View {
    @EnvironmentObject private var state: AppState
    /// The recorder is owned by the app state. It is observed here because a
    /// published reference to a class does not relay that class's changes.
    @ObservedObject var meeting: MeetingRecorder

    @State private var confirmDiscard = false
    @State private var segmentSeconds = 300

    var body: some View {
        NavigationStack {
            VStack(alignment: .leading, spacing: 16) {
                Text(L10n.t("meeting.intro"))
                    .font(.footnote)
                    .foregroundStyle(.secondary)

                statusRow

                LevelMeter(level: meeting.level)

                controls

                transcript

                segmentLength
            }
            .padding()
            .navigationTitle(L10n.t("meeting.title"))
            .settingsToolbar()
            .onAppear {
                segmentSeconds = state.settings.meetingSegmentSeconds
            }
            .confirmationDialog(
                L10n.t("meeting.discard"),
                isPresented: $confirmDiscard,
                titleVisibility: .visible
            ) {
                Button(L10n.t("meeting.discard"), role: .destructive) {
                    meeting.discard()
                }
                Button(L10n.t("history.cancel"), role: .cancel) {}
            } message: {
                Text(L10n.t("history.confirmDeleteAll.text"))
            }
        }
    }

    private var statusRow: some View {
        HStack(alignment: .firstTextBaseline) {
            VStack(alignment: .leading, spacing: 2) {
                Text(formatElapsed(meeting.elapsedSeconds))
                    .font(.system(.title2, design: .monospaced))
                Text(statusText)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Text(String(format: L10n.t("meeting.segments"), meeting.segmentCount))
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var statusText: String {
        switch meeting.status {
        case .idle:
            return L10n.t("meeting.idle")
        case .recording:
            return L10n.t("dictation.status.recording")
        case .paused:
            return L10n.t("meeting.pause")
        case .finishing:
            return L10n.t("dictation.status.uploading")
        case .failed(let message):
            return message.isEmpty ? L10n.t("ui.status.no_audio") : message
        }
    }

    private var controls: some View {
        VStack(spacing: 10) {
            if meeting.isActive {
                Button {
                    if meeting.status == .paused {
                        meeting.resume()
                    } else {
                        meeting.pause()
                    }
                } label: {
                    Label(
                        meeting.status == .paused ? L10n.t("meeting.resume") : L10n.t("meeting.pause"),
                        systemImage: meeting.status == .paused ? "play.circle.fill" : "pause.circle.fill"
                    )
                    .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)

                Button {
                    meeting.stop()
                } label: {
                    Label(L10n.t("meeting.stop"), systemImage: "stop.circle.fill")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(.red)

                Button(role: .destructive) {
                    confirmDiscard = true
                } label: {
                    Label(L10n.t("meeting.discard"), systemImage: "trash")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
            } else {
                Button {
                    meeting.start()
                } label: {
                    Label(L10n.t("meeting.start"), systemImage: "record.circle")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(.red)
                .disabled(
                    meeting.status == .finishing ||
                    state.dictationState == .recording ||
                    state.noteState == .recording
                )
            }
        }
    }

    private var transcript: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(L10n.t("meeting.transcript"))
                .font(.subheadline)
            Text(meeting.transcript.isEmpty ? L10n.t("meeting.transcript.empty") : meeting.transcript)
                .font(.system(.body, design: .monospaced))
                .foregroundStyle(meeting.transcript.isEmpty ? Color.secondary : Color.primary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(12)
                .frame(minHeight: 100, alignment: .topLeading)
                .background(Color.secondary.opacity(0.12), in: RoundedRectangle(cornerRadius: 10))
                .textSelection(.enabled)

            Button {
                UIPasteboard.general.string = meeting.transcript
            } label: {
                Label(L10n.t("meeting.copy"), systemImage: "doc.on.doc")
            }
            .buttonStyle(.bordered)
            .disabled(meeting.transcript.isEmpty)
        }
    }

    private var segmentLength: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(L10n.t("meeting.segmentLength"))
                .font(.subheadline)
            Text(L10n.t("meeting.segmentLength.hint"))
                .font(.caption)
                .foregroundStyle(.secondary)
            Picker(L10n.t("meeting.segmentLength"), selection: segmentBinding) {
                ForEach([60, 300, 600, 1800], id: \.self) { seconds in
                    Text(String(format: L10n.t("meeting.minutes"), seconds / 60)).tag(seconds)
                }
            }
            .pickerStyle(.segmented)
        }
    }

    private var segmentBinding: Binding<Int> {
        Binding(
            get: { segmentSeconds },
            set: { newValue in
                segmentSeconds = newValue
                state.settings.meetingSegmentSeconds = newValue
            }
        )
    }

    private func formatElapsed(_ seconds: Int) -> String {
        let safe = max(0, seconds)
        if safe >= 3_600 {
            return String(format: "%d:%02d:%02d", safe / 3_600, (safe % 3_600) / 60, safe % 60)
        }
        return String(format: "%02d:%02d", safe / 60, safe % 60)
    }
}
