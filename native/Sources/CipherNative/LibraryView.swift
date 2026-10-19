import AppKit
import SwiftUI

extension Song {
    /// "C major · 161 BPM · 2:30", like the web library's cards.
    var details: String {
        let seconds = max(0, Int(duration.rounded()))
        return "\(keyAndTempo) · \(seconds / 60):\(String(format: "%02d", seconds % 60))"
    }

    func matches(_ query: String) -> Bool {
        title.localizedCaseInsensitiveContains(query) || key.sharpened.localizedCaseInsensitiveContains(query)
            || key.localizedCaseInsensitiveContains(query)
    }
}

extension AppModel {
    /// The songs the library shows for the current search.
    var shownSongs: [Song] {
        let query = search.trimmingCharacters(in: .whitespaces)
        return query.isEmpty ? songs : songs.filter { $0.matches(query) }
    }
}

struct LibraryView: View {
    @Environment(AppModel.self) private var model
    @State private var reanalyze: Song?

    var body: some View {
        let songs = model.shownSongs
        ScrollView {
            LazyVGrid(columns: [GridItem(.adaptive(minimum: 150, maximum: 210), spacing: 20, alignment: .top)],
                      alignment: .leading, spacing: 24) {
                ForEach(songs) { song in
                    Button { model.navigate(to: .song(song.slug)) } label: {
                        SongCard(song: song, cover: song.coverUrl.flatMap { model.api?.url($0) })
                    }
                    .buttonStyle(.plain)
                    .disabled(song.reportUrl == nil)
                    .contextMenu { menu(for: song) }
                }
            }
            .padding(20)
        }
        .overlay {
            if model.songs.isEmpty {
                ContentUnavailableView {
                    Label("No Songs Yet", systemImage: "music.note")
                } description: {
                    Text("Paste a YouTube link or choose an audio file. Cipher splits it into stems and cuts samples. You can also drop audio files on this window.")
                } actions: {
                    Button("Analyze a Song…") { model.showAnalyzeSheet() }
                    Button("Choose Audio File…") { model.showAnalyzeSheet(withFile: true) }
                }
            } else if songs.isEmpty {
                ContentUnavailableView.search(text: model.search)
            }
        }
        .confirmationDialog("Analyze “\(reanalyze?.title ?? "")” again?",
                            isPresented: Binding(get: { reanalyze != nil }, set: { if !$0 { reanalyze = nil } }),
                            presenting: reanalyze) { song in
            Button("Analyze") { analyzeAgain(song) }
            Button("Cancel", role: .cancel) {}
        } message: { _ in
            Text("This splits the stems again and replaces its samples.")
        }
    }

    @ViewBuilder private func menu(for song: Song) -> some View {
        Button("Open") { model.navigate(to: .song(song.slug)) }
            .disabled(song.reportUrl == nil)
        Button("Show Samples") {
            model.navigate(to: .area(.samples))
            model.search = song.title
        }
        .disabled(song.samples == 0)
        Divider()
        Button("Analyze Again…") { reanalyze = song }
            .disabled(song.input == nil || model.phase != .ready)
        Divider()
        Button("Show in Finder") {
            if let root = model.dataRoot { model.reveal([root.appendingPathComponent("analysis/\(song.slug)")]) }
        }
        if let link = song.sourceUrl {
            Button("Copy Source Link") {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(link, forType: .string)
            }
        }
        if let report = song.reportUrl, let api = model.api {
            Button("Open in Browser") { NSWorkspace.shared.open(api.url(report)) }
        }
    }

    /// Runs the song's audio file again (no new download), like the web library's button.
    private func analyzeAgain(_ song: Song) {
        guard let input = song.input else { return }
        let profile = UserDefaults.standard.string(forKey: "profile") ?? "standard"
        Task {
            do { try await model.analyze(url: input, profile: profile) } catch { model.alert = error.localizedDescription }
        }
    }
}

struct SongCard: View {
    let song: Song
    let cover: URL?
    @State private var hovering = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Color.clear
                .aspectRatio(1, contentMode: .fit)
                .overlay {
                    AsyncImage(url: cover) { phase in
                        if let image = phase.image {
                            image.resizable().aspectRatio(contentMode: .fill)
                        } else {
                            Rectangle().fill(.quaternary)
                                .overlay(Image(systemName: "music.note").font(.largeTitle).foregroundStyle(.tertiary))
                        }
                    }
                }
                .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).strokeBorder(.separator, lineWidth: 0.5))
                .shadow(color: .black.opacity(hovering ? 0.25 : 0.12), radius: hovering ? 6 : 3, y: 2)
            Text(song.title)
                .font(.headline)
                .lineLimit(2)
                .multilineTextAlignment(.leading)
            Text(song.details)
                .font(.subheadline)
                .foregroundStyle(.secondary)
        }
        .contentShape(Rectangle())
        .onHover { hovering = $0 }
        .animation(.easeOut(duration: 0.15), value: hovering)
        .accessibilityElement(children: .combine)
    }
}
