import Foundation
import SwiftUI
import UIKit

/// Saved recordings and transcripts.
struct HistoryView: View {
    @EnvironmentObject private var state: AppState

    @State private var confirmClear = false
    @State private var confirmDeleteAll = false
    @State private var pendingToDelete: PendingItem?
    @State private var entryToDelete: TranscriptEntry?
    @State private var groupToDelete: [TranscriptEntry]?

    var body: some View {
        NavigationStack {
            List {
                pendingSection
                transcriptsSection
            }
            .navigationTitle(L10n.t("history.title"))
            .settingsToolbar()
            .confirmationDialog(
                L10n.t("history.confirmClear.title"),
                isPresented: $confirmClear,
                titleVisibility: .visible
            ) {
                Button(L10n.t("history.clearAll"), role: .destructive) {
                    state.clearHistory()
                }
                Button(L10n.t("history.cancel"), role: .cancel) {}
            } message: {
                Text(L10n.t("history.confirmClear.text"))
            }
            .confirmationDialog(
                L10n.t("history.confirmDeleteAll.title"),
                isPresented: $confirmDeleteAll,
                titleVisibility: .visible
            ) {
                Button(L10n.t("history.deleteAll"), role: .destructive) {
                    state.deleteAllPendingJobs()
                }
                Button(L10n.t("history.cancel"), role: .cancel) {}
            } message: {
                Text(L10n.t("history.confirmDeleteAll.text"))
            }
            .confirmationDialog(
                L10n.t("history.delete"),
                isPresented: pendingDeleteBinding,
                titleVisibility: .visible
            ) {
                Button(L10n.t("history.delete"), role: .destructive) {
                    if let item = pendingToDelete {
                        state.deletePendingJob(item)
                    }
                    pendingToDelete = nil
                }
                Button(L10n.t("history.cancel"), role: .cancel) {
                    pendingToDelete = nil
                }
            } message: {
                Text(L10n.t("history.confirmDeleteAll.text"))
            }
            .confirmationDialog(
                L10n.t("history.delete"),
                isPresented: entryDeleteBinding,
                titleVisibility: .visible
            ) {
                Button(L10n.t("history.delete"), role: .destructive) {
                    if let entry = entryToDelete {
                        state.deleteHistoryEntry(entry.id)
                    }
                    entryToDelete = nil
                }
                Button(L10n.t("history.cancel"), role: .cancel) {
                    entryToDelete = nil
                }
            }
            .confirmationDialog(
                L10n.t("history.delete"),
                isPresented: groupDeleteBinding,
                titleVisibility: .visible
            ) {
                Button(L10n.t("history.delete"), role: .destructive) {
                    if let entries = groupToDelete {
                        entries.forEach { state.deleteHistoryEntry($0.id) }
                    }
                    groupToDelete = nil
                }
                Button(L10n.t("history.cancel"), role: .cancel) {
                    groupToDelete = nil
                }
            } message: {
                Text(String(format: L10n.t("history.meeting.segments"), groupToDelete?.count ?? 0))
            }
        }
    }

    @ViewBuilder
    private var pendingSection: some View {
        if !state.pendingJobs.isEmpty {
            Section {
                ForEach(state.pendingJobs, id: \.requestID) { item in
                    PendingRow(
                        item: item,
                        onTranscribe: { state.transcribeNow(item) },
                        onDelete: { pendingToDelete = item }
                    )
                }
            } header: {
                HStack {
                    Text(L10n.t("history.pending"))
                    Spacer()
                    Button(L10n.t("history.deleteAll")) {
                        confirmDeleteAll = true
                    }
                    .font(.caption)
                }
            }
        }
    }

    @ViewBuilder
    private var transcriptsSection: some View {
        Section {
            if state.history.isEmpty {
                Text(L10n.t("history.empty"))
                    .foregroundStyle(.secondary)
            } else {
                ForEach(HistoryGrouping.build(state.history)) { item in
                    switch item {
                    case .single(let entry):
                        TranscriptRow(
                            entry: entry,
                            onCopy: { copy(entry.text) },
                            onDelete: { entryToDelete = entry }
                        )
                    case .group(_, let entries):
                        MeetingRow(
                            entries: entries,
                            onCopy: { copy($0) },
                            onDelete: { groupToDelete = entries }
                        )
                    }
                }
            }
        } header: {
            HStack {
                Text(L10n.t("history.transcripts"))
                Spacer()
                if !state.history.isEmpty {
                    Button(L10n.t("history.clearAll")) {
                        confirmClear = true
                    }
                    .font(.caption)
                }
            }
        }
    }

    private var pendingDeleteBinding: Binding<Bool> {
        Binding(
            get: { pendingToDelete != nil },
            set: { presented in
                if !presented { pendingToDelete = nil }
            }
        )
    }

    private var entryDeleteBinding: Binding<Bool> {
        Binding(
            get: { entryToDelete != nil },
            set: { presented in
                if !presented { entryToDelete = nil }
            }
        )
    }

    private var groupDeleteBinding: Binding<Bool> {
        Binding(
            get: { groupToDelete != nil },
            set: { presented in
                if !presented { groupToDelete = nil }
            }
        )
    }

    private func copy(_ text: String) {
        UIPasteboard.general.string = text
    }
}

/// A recording that has not reached the host yet.
private struct PendingRow: View {
    let item: PendingItem
    let onTranscribe: () -> Void
    let onDelete: () -> Void

    private var title: String {
        switch item.job.source {
        case .some(.meeting):
            return L10n.t("history.meeting")
        case .some(.imported):
            // An imported file keeps its own name, which is data, not UI text.
            return item.job.displayName
        case .some(.recording), .none:
            return L10n.t("dictation.title")
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title)
                .font(.body)
            Text(formattedDate(item.createdAtMs))
                .font(.caption)
                .foregroundStyle(.secondary)
            Text(item.job.error ?? L10n.t("dictation.status.saved"))
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(2)
            HStack {
                Button(L10n.t("history.transcribeNow"), action: onTranscribe)
                    .buttonStyle(.bordered)
                Spacer()
                Button(role: .destructive, action: onDelete) {
                    Label(L10n.t("history.delete"), systemImage: "trash")
                }
                .buttonStyle(.bordered)
            }
        }
        .padding(.vertical, 4)
    }
}

/// One transcript.
private struct TranscriptRow: View {
    let entry: TranscriptEntry
    let onCopy: () -> Void
    let onDelete: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(formattedDate(entry.createdAtMs))
                .font(.caption)
                .foregroundStyle(.secondary)
            Text(entry.text)
                .font(.system(.body, design: .monospaced))
                .lineLimit(6)
            HStack {
                Button(action: onCopy) {
                    Label(L10n.t("history.copy"), systemImage: "doc.on.doc")
                }
                .buttonStyle(.bordered)
                Spacer()
                Button(role: .destructive, action: onDelete) {
                    Label(L10n.t("history.delete"), systemImage: "trash")
                }
                .buttonStyle(.bordered)
            }
        }
        .padding(.vertical, 4)
    }
}

/// The segments of one meeting, shown as a single card.
private struct MeetingRow: View {
    let entries: [TranscriptEntry]
    let onCopy: (String) -> Void
    let onDelete: () -> Void

    private var text: String {
        entries.map { $0.text }.joined(separator: "\n")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Label(L10n.t("history.meeting"), systemImage: "record.circle")
                    .font(.subheadline)
                Spacer()
                Text(String(format: L10n.t("history.meeting.segments"), entries.count))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            if let first = entries.first {
                Text(formattedDate(first.createdAtMs))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Text(text)
                .font(.system(.body, design: .monospaced))
                .lineLimit(10)
            HStack {
                Button {
                    onCopy(text)
                } label: {
                    Label(L10n.t("history.copy"), systemImage: "doc.on.doc")
                }
                .buttonStyle(.bordered)
                Spacer()
                Button(role: .destructive, action: onDelete) {
                    Label(L10n.t("history.delete"), systemImage: "trash")
                }
                .buttonStyle(.bordered)
            }
        }
        .padding(.vertical, 4)
    }
}

private func formattedDate(_ milliseconds: Int64) -> String {
    let date = Date(timeIntervalSince1970: Double(milliseconds) / 1000)
    let formatter = DateFormatter()
    formatter.dateStyle = .short
    formatter.timeStyle = .short
    return formatter.string(from: date)
}
