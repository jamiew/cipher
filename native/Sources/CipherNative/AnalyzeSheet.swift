import SwiftUI
import UniformTypeIdentifiers

struct AnalyzeSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let startWithFile: Bool

    @State private var url = ""
    @State private var file: URL?
    @State private var importing = false
    @State private var busy = false
    @State private var error: String?
    @AppStorage("profile") private var profile = "standard"

    private var canAnalyze: Bool {
        !busy && (file != nil || !url.trimmingCharacters(in: .whitespaces).isEmpty)
    }

    private var profileHelp: String {
        switch profile {
        case "quick": "Stems, key, tempo, chords and samples. Skips lyrics and MIDI."
        case "full": "Everything in Standard, plus MuScriptor transcription. Slowest."
        default: "Stems, key, tempo, chords, lyrics, MIDI and samples."
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            Form {
                Section {
                    TextField("YouTube URL", text: $url, prompt: Text("https://www.youtube.com/watch?v=…"))
                        .disabled(file != nil)
                        .onSubmit(analyze)
                    LabeledContent("Audio File") {
                        HStack {
                            if let file {
                                Label(file.lastPathComponent, systemImage: "waveform")
                                    .lineLimit(1)
                                    .truncationMode(.middle)
                                Button("Clear", systemImage: "xmark.circle.fill") { self.file = nil }
                                    .labelStyle(.iconOnly)
                                    .buttonStyle(.borderless)
                            }
                            Button("Choose…") { importing = true }
                        }
                    }
                } header: {
                    Text("Analyze a Song")
                } footer: {
                    Text("Paste a YouTube link or pick an audio file. You can also drop audio files on the window.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Section {
                    Picker("Profile", selection: $profile) {
                        Text("Quick").tag("quick")
                        Text("Standard").tag("standard")
                        Text("Full").tag("full")
                    }
                    .pickerStyle(.segmented)
                    Text(profileHelp)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            .formStyle(.grouped)
            .scrollDisabled(true)

            HStack {
                if let error {
                    Label(error, systemImage: "exclamationmark.triangle")
                        .foregroundStyle(.red)
                        .font(.callout)
                        .lineLimit(2)
                } else if busy {
                    ProgressView().controlSize(.small)
                }
                Spacer()
                Button("Cancel", role: .cancel) { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("Analyze", action: analyze)
                    .keyboardShortcut(.defaultAction)
                    .disabled(!canAnalyze)
            }
            .padding([.horizontal, .bottom], 20)
        }
        .frame(width: 480)
        .fileImporter(isPresented: $importing, allowedContentTypes: Self.audioTypes) { result in
            if case let .success(picked) = result {
                file = picked
                url = ""
            }
        }
        .onAppear { if startWithFile { importing = true } }
    }

    private func analyze() {
        guard canAnalyze else { return }
        busy = true
        error = nil
        Task {
            do {
                if let file {
                    try await model.analyze(file: file, profile: profile)
                } else {
                    try await model.analyze(url: url, profile: profile)
                }
                dismiss()
            } catch {
                self.error = error.localizedDescription
                busy = false
            }
        }
    }

    /// The file types /upload takes; ".mov" and other movies would be refused there.
    private static let audioTypes: [UTType] = AppModel.audioExtensions.sorted().compactMap { UTType(filenameExtension: $0) }
}
