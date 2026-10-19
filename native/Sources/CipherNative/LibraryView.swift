import AppKit
import SwiftUI

struct LibraryView: View {
    @Environment(AppModel.self) private var model

    private var songs: [Song] {
        let query = model.search.trimmingCharacters(in: .whitespaces)
        guard !query.isEmpty else { return model.songs }
        return model.songs.filter {
            $0.title.localizedCaseInsensitiveContains(query) || $0.key.sharpened.localizedCaseInsensitiveContains(query)
                || $0.key.localizedCaseInsensitiveContains(query)
        }
    }

    var body: some View {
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
                    Text("Analyze a song from YouTube or drop an audio file on this window.")
                } actions: {
                    Button("Analyze a Song…") { model.showAnalyzeSheet() }
                }
            } else if songs.isEmpty {
                ContentUnavailableView.search(text: model.search)
            }
        }
    }

    @ViewBuilder private func menu(for song: Song) -> some View {
        Button("Open Report") { model.navigate(to: .song(song.slug)) }
            .disabled(song.reportUrl == nil)
        Button("Show Samples") {
            model.navigate(to: .area(.samples))
            model.search = song.title
        }
        .disabled(song.samples == 0)
        Divider()
        Button("Show in Finder") {
            if let root = model.dataRoot { model.reveal([root.appendingPathComponent("analysis/\(song.slug)")]) }
        }
        if let report = song.reportUrl, let api = model.api {
            Button("Open in Browser") { NSWorkspace.shared.open(api.url(report)) }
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
            Text(song.keyAndTempo)
                .font(.subheadline)
                .foregroundStyle(.secondary)
        }
        .contentShape(Rectangle())
        .onHover { hovering = $0 }
        .animation(.easeOut(duration: 0.15), value: hovering)
        .accessibilityElement(children: .combine)
    }
}

// MARK: - Report

struct ReportView: View {
    @Environment(AppModel.self) private var model
    let slug: String

    var body: some View {
        if let report = model.song(slug)?.reportUrl, let api = model.api {
            let url = api.url(report + "?embed=1")
            WebView(url: url, find: model.search)
                .toolbar {
                    ToolbarItem {
                        Button("Show Samples", systemImage: "waveform") {
                            let title = model.title(forSong: slug)
                            model.navigate(to: .area(.samples))
                            model.search = title
                        }
                        .help("Show this song's samples")
                        .disabled((model.song(slug)?.samples ?? 0) == 0)
                    }
                    ToolbarItem {
                        Button("Open in Browser", systemImage: "safari") { NSWorkspace.shared.open(api.url(report)) }
                            .help("Open this report in your web browser")
                    }
                }
        } else {
            ContentUnavailableView("No Report", systemImage: "doc.questionmark",
                                   description: Text("This song has no report yet."))
        }
    }
}

// MARK: - Job

struct JobView: View {
    @Environment(AppModel.self) private var model
    let id: String
    @State private var log = ""

    var body: some View {
        if let job = model.jobs.first(where: { $0.id == id }) {
            VStack(alignment: .leading, spacing: 12) {
                HStack(alignment: .firstTextBaseline) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(model.jobTitle(job)).font(.title2.bold()).textSelection(.enabled)
                        Text(job.url).font(.callout).foregroundStyle(.secondary).lineLimit(1).textSelection(.enabled)
                    }
                    Spacer()
                    if let slug = job.slug, job.reportUrl != nil {
                        Button("Open Report") { model.navigate(to: .song(slug)) }
                            .buttonStyle(.borderedProminent)
                    }
                }
                if job.isActive {
                    ProgressView(value: min(max(job.progress ?? 0, 0), 100), total: 100) {
                        Text((job.message ?? job.stage ?? job.status).capitalizedFirst)
                    }
                } else {
                    Label(statusText(job), systemImage: job.status == "done" ? "checkmark.circle" : "exclamationmark.triangle")
                        .foregroundStyle(job.status == "done" ? Color.secondary : Color.orange)
                }
                GroupBox {
                    ScrollViewReader { proxy in
                        ScrollView {
                            Text(log.isEmpty ? " " : log)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .id("log")
                        }
                        .onChange(of: log) { proxy.scrollTo("log", anchor: .bottom) }
                    }
                } label: {
                    Text("Log")
                }
            }
            .padding(20)
            .task(id: id) {
                while !Task.isCancelled {
                    if let text = try? await model.api?.text("/api/jobs/\(id)/log?n=400") { log = text }
                    let active = model.jobs.first(where: { $0.id == id })?.isActive ?? false
                    if !active { break }
                    try? await Task.sleep(for: .seconds(1.5))
                }
            }
        } else {
            ContentUnavailableView("No Such Job", systemImage: "questionmark.circle")
        }
    }

    private func statusText(_ job: Job) -> String {
        switch job.status {
        case "done": "Finished"
        case "interrupted": "Interrupted"
        default: job.error ?? job.message ?? "Failed"
        }
    }
}
