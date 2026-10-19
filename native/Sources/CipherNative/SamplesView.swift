import AppKit
import SwiftUI

/// A table row with plain, always-present values so every column can sort.
struct SampleRow: Identifiable {
    let sample: Sample
    let song: String
    let stem: String
    let kind: String
    let length: Double
    let bpm: Double
    let key: String

    var id: String { sample.id }

    init(_ sample: Sample, song: String) {
        self.sample = sample
        self.song = song
        stem = sample.stem?.capitalized ?? ""
        kind = sample.kind
        length = sample.durSec ?? 0
        bpm = sample.bpm ?? 0
        key = sample.key?.sharpened ?? ""
    }

    func matches(_ query: String) -> Bool {
        [song, stem, kind, key, sample.file].contains { $0.localizedCaseInsensitiveContains(query) }
    }
}

extension AppModel {
    /// The sample rows the table shows for the current search, unsorted.
    var shownSampleRows: [SampleRow] {
        let query = search.trimmingCharacters(in: .whitespaces)
        let titles = Dictionary(songs.map { ($0.slug, $0.title) }, uniquingKeysWith: { first, _ in first })
        let all = samples.map { SampleRow($0, song: titles[$0.songSlug] ?? $0.songSlug) }
        return query.isEmpty ? all : all.filter { $0.matches(query) }
    }
}

struct SamplesView: View {
    @Environment(AppModel.self) private var model
    @State private var sortOrder = [KeyPathComparator(\SampleRow.song)]

    private var rows: [SampleRow] {
        model.shownSampleRows.sorted(using: sortOrder)
    }

    var body: some View {
        @Bindable var model = model
        let rows = rows
        Table(of: SampleRow.self, selection: $model.sampleSelection, sortOrder: $sortOrder) {
            TableColumn("") { row in
                Image(systemName: model.playingID == row.id ? "speaker.wave.2.fill" : "play.fill")
                    .foregroundStyle(model.playingID == row.id ? Color.primary : Color.secondary.opacity(0.5))
                    .onTapGesture { model.togglePlay(id: row.id, audioUrl: row.sample.audioUrl) }
                    .accessibilityLabel(model.playingID == row.id ? "Stop" : "Play")
            }
            .width(18)
            TableColumn("Song", value: \.song)
                .width(min: 160, ideal: 280)
            TableColumn("Stem", value: \.stem)
                .width(min: 60, ideal: 80)
            TableColumn("Kind", value: \.kind)
                .width(min: 60, ideal: 80)
            TableColumn("Length", value: \.length) { row in
                Text("\(row.length, format: .number.precision(.fractionLength(2))) s")
            }
            .width(min: 60, ideal: 70)
            .alignment(.trailing)
            TableColumn("BPM", value: \.bpm) { row in
                Text(row.bpm > 0 ? row.bpm.formatted(.number.precision(.fractionLength(0))) : "–")
            }
            .width(min: 40, ideal: 50)
            .alignment(.trailing)
            TableColumn("Key", value: \.key)
                .width(min: 70, ideal: 90)
        } rows: {
            ForEach(rows) { row in
                TableRow(row)
                    .itemProvider { model.fileURL(for: row.sample.songSlug, file: row.sample.file).flatMap(NSItemProvider.init(contentsOf:)) }
            }
        }
        .monospacedDigit()
        .contextMenu(forSelectionType: SampleRow.ID.self) { ids in
            menu(for: model.samples.filter { ids.contains($0.id) })
        } primaryAction: { ids in
            if let sample = model.samples.first(where: { ids.contains($0.id) }) {
                model.togglePlay(id: sample.id, audioUrl: sample.audioUrl)
            }
        }
        .onKeyPress(.space) {
            model.playSelection()
            return .handled
        }
        .overlay {
            if model.samples.isEmpty {
                ContentUnavailableView("No Samples", systemImage: "waveform",
                                       description: Text("Samples appear here once a song has been analyzed."))
            } else if rows.isEmpty {
                ContentUnavailableView.search(text: model.search)
            }
        }
        .toolbar {
            ToolbarItem {
                Button(model.playingID == nil ? "Play" : "Stop",
                       systemImage: model.playingID == nil ? "play.fill" : "stop.fill") { model.playSelection() }
                    .help("Play the selected sample (Space)")
                    .disabled(model.playingID == nil && model.sampleSelection.isEmpty)
            }
        }
        .onDisappear { model.stopPlaying() }
    }

    @ViewBuilder private func menu(for samples: [Sample]) -> some View {
        let files = samples.compactMap { model.fileURL(for: $0.songSlug, file: $0.file) }
        if let first = samples.first {
            Button(model.playingID == first.id ? "Stop" : "Play") { model.togglePlay(id: first.id, audioUrl: first.audioUrl) }
            Button("More Like This") { Task { await model.moreLike(first) } }
                .disabled(samples.count != 1 || model.cuttingMore)
            Divider()
            Button("Show in Finder") { model.reveal(files) }
            Button("Copy Path") { model.copyPaths(files) }
            Divider()
            Button("Open Song Report") { model.navigate(to: .song(first.songSlug)) }
                .disabled(model.song(first.songSlug)?.reportUrl == nil)
        }
    }
}
