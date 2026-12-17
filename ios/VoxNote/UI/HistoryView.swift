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
    @State private var selectedPending: Set<String> = []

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

    private var selectedPendingItems: [PendingItem] {
        state.pendingJobs.filter { selectedPending.contains($0.requestID) }
    }

    @ViewBuilder
    private var pendingSection: some View {
        if !state.pendingJobs.isEmpty {
            if !selectedPendingItems.isEmpty {
                Section {
                    HStack {
                        Text(String(format: L10n.t("history.selected"), selectedPendingItems.count))
                            .font(.subheadline)
                        Spacer()
                        Button(L10n.t("history.clearSelection")) {
                            selectedPending.removeAll()
                        }
                        .font(.caption)
                    }
                    HStack(spacing: 8) {
                        Button(L10n.t("dictation.destination.phone")) {
                            sendSelected(selectedPendingItems, destination: "phone")
                        }
                        .buttonStyle(.bordered)
                        Button(L10n.t("dictation.destination.host")) {
                            sendSelected(selectedPendingItems, destination: "host")
                        }
                        .buttonStyle(.bordered)
                        .disabled(!state.remoteOutputAllowed)
                        Button(L10n.t("dictation.destination.notes")) {
                            sendSelected(selectedPendingItems, destination: "notes")
                        }
                        .buttonStyle(.bordered)
                    }
                    Button(role: .destructive) {
                        deleteSelected(selectedPendingItems)
                    } label: {
                        Label(L10n.t("history.delete"), systemImage: "trash")
                    }
                    .buttonStyle(.bordered)
                }
            }
            Section {
                ForEach(state.pendingJobs, id: \.requestID) { item in
                    PendingRow(
                        item: item,
                        selected: selectedPending.contains(item.requestID),
                        hostOutputAllowed: state.remoteOutputAllowed,
                        onToggleSelected: { toggleSelection(item.requestID) },
                        onSend: { destination in
                            state.retryPendingTo([item], destination: destination)
                        },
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

    private func toggleSelection(_ id: String) {
        if selectedPending.contains(id) {
            selectedPending.remove(id)
        } else {
            selectedPending.insert(id)
        }
    }

    private func sendSelected(_ items: [PendingItem], destination: String) {
        selectedPending.removeAll()
        state.retryPendingTo(items, destination: destination)
    }

    private func deleteSelected(_ items: [PendingItem]) {
        selectedPending.removeAll()
        for item in items {
            state.deletePendingJob(item)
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
    let selected: Bool
    let hostOutputAllowed: Bool
    let onToggleSelected: () -> Void
    let onSend: (String) -> Void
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

    private var destinationTitle: String {
        switch item.destination {
        case "host": return L10n.t("dictation.destination.host")
        case "notes": return L10n.t("dictation.destination.notes")
        default: return L10n.t("dictation.destination.phone")
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .top, spacing: 8) {
                Button(action: onToggleSelected) {
                    Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                }
                .buttonStyle(.borderless)
                .accessibilityLabel(String(format: L10n.t("history.selected"), 1))
                VStack(alignment: .leading, spacing: 2) {
                    Text(title)
                        .font(.body)
                    Text(formattedDate(item.createdAtMs))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            Text(item.job.error ?? L10n.t("dictation.status.saved"))
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(2)
            Text(String(format: L10n.t("history.suggested"), destinationTitle))
                .font(.caption)
                .foregroundStyle(.secondary)
            HStack {
                Menu {
                    Button(L10n.t("dictation.destination.phone")) { onSend("phone") }
                    Button(L10n.t("dictation.destination.host")) { onSend("host") }
                        .disabled(!hostOutputAllowed)
                    Button(L10n.t("dictation.destination.notes")) { onSend("notes") }
                } label: {
                    Label(
                        String(format: L10n.t("history.sendTo"), destinationTitle),
                        systemImage: "paperplane"
                    )
                }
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
