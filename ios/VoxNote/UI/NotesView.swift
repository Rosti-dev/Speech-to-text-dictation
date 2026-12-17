import Foundation
import SwiftUI

/// Local plain-text notes. Unlike History, notes are never sent to the host
/// and never leave the phone. A note has an optional headline, can be edited,
/// and a voice note can be recorded and saved as a note.
struct NotesView: View {
    @EnvironmentObject private var state: AppState

    @State private var showingAdd = false
    @State private var editingNote: NoteEntry?
    @State private var confirmClear = false

    var body: some View {
        NavigationStack {
            List {
                voiceNoteSection
                notesSection
            }
            .navigationTitle(L10n.t("notes.title"))
            .settingsToolbar()
            .toolbar {
                ToolbarItemGroup(placement: .navigationBarTrailing) {
                    Button {
                        showingAdd = true
                    } label: {
                        Label(L10n.t("notes.add"), systemImage: "square.and.pencil")
                    }
                    .accessibilityLabel(L10n.t("notes.add"))
                    if !state.notes.isEmpty {
                        ShareLink(item: state.notesMarkdown()) {
                            Label(L10n.t("notes.export"), systemImage: "square.and.arrow.up")
                        }
                        .accessibilityLabel(L10n.t("notes.export"))
                    }
                }
            }
            .sheet(isPresented: $showingAdd) {
                NavigationStack {
                    NoteEditorView(note: nil, onSave: { title, text in
                        state.addNote(text: text, title: title)
                        showingAdd = false
                    }, onCancel: { showingAdd = false })
                }
            }
            .sheet(item: $editingNote) { note in
                NavigationStack {
                    NoteEditorView(note: note, onSave: { title, text in
                        state.updateNote(id: note.id, text: text, title: title)
                        editingNote = nil
                    }, onCancel: { editingNote = nil })
                }
            }
            .confirmationDialog(
                L10n.t("notes.confirmClear.title"),
                isPresented: $confirmClear,
                titleVisibility: .visible
            ) {
                Button(L10n.t("notes.clearAll"), role: .destructive) {
                    state.clearNotes()
                }
                Button(L10n.t("history.cancel"), role: .cancel) {}
            } message: {
                Text(L10n.t("notes.confirmClear.text"))
            }
        }
    }

    @ViewBuilder
    private var voiceNoteSection: some View {
        Section {
            switch state.noteState {
            case .recording:
                HStack(spacing: 10) {
                    Label(L10n.t("notes.voice.recording"), systemImage: "waveform")
                        .foregroundStyle(.red)
                    Spacer()
                    Button(L10n.t("notes.voice.stop")) {
                        state.stopVoiceNote()
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(.red)
                    Button(L10n.t("notes.voice.cancel")) {
                        state.cancelVoiceNote()
                    }
                    .buttonStyle(.bordered)
                }
            case .uploading:
                HStack(spacing: 8) {
                    ProgressView()
                    Text(L10n.t("notes.voice.uploading"))
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
            case .idle:
                Button {
                    state.startVoiceNote()
                } label: {
                    Label(L10n.t("notes.voice.start"), systemImage: "mic.fill")
                }
                .buttonStyle(.borderedProminent)
            }
            if state.noteState == .idle, let message = state.noteStatus {
                Text(message)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder
    private var notesSection: some View {
        Section {
            if state.notes.isEmpty {
                Text(L10n.t("notes.empty"))
                    .foregroundStyle(.secondary)
            } else {
                ForEach(state.notes) { note in
                    NoteRow(
                        note: note,
                        onEdit: { editingNote = note },
                        onDelete: { state.deleteNote(id: note.id) }
                    )
                }
            }
        } header: {
            HStack {
                Text(L10n.t("notes.title"))
                Spacer()
                if !state.notes.isEmpty {
                    Button(L10n.t("notes.clearAll")) {
                        confirmClear = true
                    }
                    .font(.caption)
                }
            }
        }
    }
}

private struct NoteRow: View {
    let note: NoteEntry
    let onEdit: () -> Void
    let onDelete: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(formattedNoteDate(note.createdAtMs))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Spacer()
                if note.updatedAtMs != note.createdAtMs {
                    Text(L10n.t("notes.edited"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            if !note.title.isEmpty {
                Text(note.title)
                    .font(.headline)
            }
            Text(note.text)
                .font(.system(.body, design: .monospaced))
                .lineLimit(8)
            HStack {
                Button(action: onEdit) {
                    Label(L10n.t("notes.edit"), systemImage: "pencil")
                }
                .buttonStyle(.bordered)
                Spacer()
                Button(role: .destructive, action: onDelete) {
                    Label(L10n.t("notes.delete"), systemImage: "trash")
                }
                .buttonStyle(.bordered)
            }
        }
        .padding(.vertical, 4)
    }
}

private struct NoteEditorView: View {
    let note: NoteEntry?
    let onSave: (String, String) -> Void
    let onCancel: () -> Void

    @State private var title: String
    @State private var text: String

    init(note: NoteEntry?, onSave: @escaping (String, String) -> Void, onCancel: @escaping () -> Void) {
        self.note = note
        self.onSave = onSave
        self.onCancel = onCancel
        _title = State(initialValue: note?.title ?? "")
        _text = State(initialValue: note?.text ?? "")
    }

    var body: some View {
        Form {
            Section {
                TextField(L10n.t("notes.titlePlaceholder"), text: $title)
            }
            Section {
                TextEditor(text: $text)
                    .frame(minHeight: 180)
            }
        }
        .navigationTitle(note == nil ? L10n.t("notes.editor.new") : L10n.t("notes.editor.edit"))
        .toolbar {
            ToolbarItem(placement: .cancellationAction) {
                Button(L10n.t("notes.cancel"), action: onCancel)
            }
            ToolbarItem(placement: .confirmationAction) {
                Button(L10n.t("notes.save")) {
                    onSave(title, text)
                }
                .disabled(text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
    }
}

private func formattedNoteDate(_ milliseconds: Int64) -> String {
    let date = Date(timeIntervalSince1970: Double(milliseconds) / 1000)
    let formatter = DateFormatter()
    formatter.dateStyle = .short
    formatter.timeStyle = .short
    return formatter.string(from: date)
}
