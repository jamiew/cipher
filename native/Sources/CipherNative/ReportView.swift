import AppKit
import SwiftUI

/// The parts of the report, in page order. The bar's segmented control jumps between them.
enum ReportTab: String, CaseIterable, Identifiable {
    case song, stems, samples, chords, midi, data, charts

    var id: Self { self }

    var title: String {
        switch self {
        case .song: "Song"
        case .stems: "Stems"
        case .samples: "Samples"
        case .chords: "Chords & Lyrics"
        case .midi: "MIDI"
        case .data: "Data"
        case .charts: "Charts"
        }
    }
}

/// A song's analysis as a native page, from GET /api/report/<slug>. The web report stays
/// one click away under Open in Browser.
struct ReportView: View {
    @Environment(AppModel.self) private var model
    let slug: String
    @State private var report: Report?
    @State private var failure: String?
    @State private var player = ReportPlayer()

    /// A finished re-analysis changes the song's `added` time, which reloads the page.
    private var loadKey: String { "\(slug)|\(model.song(slug)?.added ?? 0)|\(model.api != nil)" }

    var body: some View {
        content
            .task(id: loadKey) { await load() }
            .onAppear { player.attach(model) }
            .onDisappear { player.detach() }
            .onChange(of: slug) {
                player.stop()
                report = nil
                failure = nil
            }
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
                    Button("Open in Browser", systemImage: "safari") {
                        if let page = model.song(slug)?.reportUrl, let api = model.api { NSWorkspace.shared.open(api.url(page)) }
                    }
                    .help("Open this report in your web browser")
                    .disabled(model.song(slug)?.reportUrl == nil)
                }
            }
    }

    @ViewBuilder private var content: some View {
        if let report, report.slug == slug {
            ReportPage(report: report, player: player) { await load() }
        } else if let failure {
            ContentUnavailableView {
                Label("Couldn't Load the Report", systemImage: "exclamationmark.triangle")
            } description: {
                Text(failure)
            } actions: {
                Button("Try Again") { Task { await load() } }
            }
        } else {
            ProgressView("Loading report…")
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private func load() async {
        guard let api = model.api else { return }
        let path = slug.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? slug
        do {
            let fresh = try await api.get("/api/report/\(path)", as: Report.self)
            player.configure(fresh)
            report = fresh
            failure = nil
        } catch {
            if (error as? URLError)?.code == .cancelled || error is CancellationError { return }
            if report == nil { failure = error.localizedDescription } else { model.alert = error.localizedDescription }
        }
    }
}

/// POST /api/samples/more answers with the sample files it added.
private struct CutResult: Decodable { let added: [String] }

private struct ReportPage: View {
    @Environment(AppModel.self) private var model
    let report: Report
    let player: ReportPlayer
    let reload: () async -> Void

    @State private var tab = ReportTab.song
    /// Sections whose top has scrolled up under the bar; the last one is the current tab.
    @State private var passed: Set<ReportTab> = []
    @State private var lastJump = Date.distantPast
    @State private var confirmAnalyze = false
    /// Progress text per action ("stem:drums", "like:<file>", "default") while cutting samples.
    @State private var cutStatus: [String: String] = [:]
    /// Files the last cut added, outlined so they stand out.
    @State private var fresh: Set<String> = []

    private static let cuttingText = "Cutting…"
    private var cutting: Bool { cutStatus.values.contains(Self.cuttingText) }

    var body: some View {
        ScrollViewReader { proxy in
            VStack(spacing: 0) {
                ReportBar(report: report, player: player,
                          tab: Binding(get: { tab }, set: { jump(to: $0, proxy: proxy) }))
                Divider()
                ScrollView {
                    VStack(alignment: .leading, spacing: 24) {
                        VStack(alignment: .leading, spacing: 24) {
                            header
                            stats
                        }
                        ForEach(ReportTab.allCases) { section in
                            // the top padding sits inside the anchor, so a jump leaves a gap under the bar
                            sectionView(section)
                                .padding(.top, 16)
                                .id(section)
                                .onGeometryChange(for: Bool.self) { geo in
                                    geo.frame(in: .named("report")).minY <= 60
                                } action: { isPast in
                                    if isPast { passed.insert(section) } else { passed.remove(section) }
                                    followScroll()
                                }
                        }
                    }
                    .padding(.horizontal, 28)
                    .padding(.vertical, 24)
                    .frame(maxWidth: 1100, alignment: .leading)
                    .frame(maxWidth: .infinity)
                }
                .coordinateSpace(.named("report"))
            }
            .onChange(of: model.search) { old, new in
                // Find in Report filters the lyrics, so bring them into view
                if old.isEmpty, !new.isEmpty { jump(to: .chords, proxy: proxy) }
            }
        }
        .confirmationDialog("Analyze “\(report.title)” again?", isPresented: $confirmAnalyze) {
            Button("Analyze") { analyzeAgain() }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Splitting the stems and cutting samples again takes a few minutes.")
        }
    }

    // MARK: Scrolling

    private func jump(to section: ReportTab, proxy: ScrollViewProxy) {
        tab = section
        lastJump = .now
        withAnimation(.easeInOut(duration: 0.35)) { proxy.scrollTo(section, anchor: .top) }
    }

    /// The tab follows the scroll position, except right after a jump so it doesn't flicker.
    private func followScroll() {
        guard Date.now.timeIntervalSince(lastJump) > 1 else { return }
        let current = ReportTab.allCases.last { passed.contains($0) } ?? .song
        if current != tab { tab = current }
    }

    @ViewBuilder private func sectionView(_ section: ReportTab) -> some View {
        switch section {
        case .song: songSection
        case .stems: stemsSection
        case .samples: samplesSection
        case .chords: chordsSection
        case .midi: midiSection
        case .data: dataSection
        case .charts: chartsSection
        }
    }

    // MARK: Header

    private var songFolder: URL {
        model.dataRoot?.appendingPathComponent("analysis/\(report.slug)") ?? URL(fileURLWithPath: report.songDir)
    }

    private var header: some View {
        HStack(alignment: .bottom, spacing: 22) {
            Color.clear
                .frame(width: 160, height: 160)
                .overlay {
                    AsyncImage(url: report.coverUrl.flatMap { model.api?.url($0) }) { phase in
                        if let image = phase.image {
                            image.resizable().aspectRatio(contentMode: .fill)
                        } else {
                            Rectangle().fill(.quaternary)
                                .overlay(Image(systemName: "music.note").font(.largeTitle).foregroundStyle(.tertiary))
                        }
                    }
                }
                .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).strokeBorder(.separator, lineWidth: 0.5))
                .shadow(color: .black.opacity(0.15), radius: 6, y: 3)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 6) {
                Text(report.title)
                    .font(.largeTitle.bold())
                    .lineLimit(3)
                    .textSelection(.enabled)
                Text(report.summary)
                    .font(.title3)
                    .foregroundStyle(.secondary)
                HStack(spacing: 10) {
                    Button("Analyze Again…") { confirmAnalyze = true }
                        .disabled(report.source.path == nil || model.phase != .ready)
                        .help("Split the stems and cut samples again")
                    Button("Show in Finder") { model.reveal([songFolder]) }
                        .help("Show this song's folder in Finder")
                }
                .padding(.top, 8)
            }
            Spacer(minLength: 0)
        }
    }

    private var stats: some View {
        let alternatives = report.altKeys.map(\.sharpened)
        return HStack(spacing: 12) {
            StatPanel(label: "Key", value: report.key.sharpened,
                      detail: alternatives.isEmpty ? nil : "Could also be \(alternatives.joined(separator: " or "))")
            StatPanel(label: "Tempo", value: "\(Int(report.bpm.rounded())) BPM", detail: report.halfBpm.map { "or \($0) BPM" })
            StatPanel(label: "Length", value: Report.clock(report.duration))
            StatPanel(label: "Chords", value: "\(report.chordCount)",
                      detail: report.chords.count == 1 ? "1 change" : "\(report.chords.count) changes")
        }
    }

    private func analyzeAgain() {
        guard let input = report.source.path else { return }
        let profile = UserDefaults.standard.string(forKey: "profile") ?? "standard"
        Task {
            do { try await model.analyze(url: input, profile: profile) } catch { model.alert = error.localizedDescription }
        }
    }

    // MARK: Song

    private var songSection: some View {
        VStack(alignment: .leading, spacing: 14) {
            ReportHeading("Song")
            if !report.sections.isEmpty {
                ScrollView(.horizontal) {
                    HStack(spacing: 8) {
                        ForEach(Array(report.sections.enumerated()), id: \.offset) { _, section in
                            Button {
                                if let url = report.audio.url { player.seek(report.songID, url: url, to: section.start) }
                            } label: {
                                HStack(spacing: 6) {
                                    Circle().fill(Color(cipherHex: section.color)).frame(width: 8, height: 8)
                                    Text(section.label).fontWeight(.medium)
                                    Text(Report.clock(section.start)).foregroundStyle(.secondary).monospacedDigit()
                                }
                            }
                            .buttonStyle(.bordered)
                            .help("Play from \(Report.clock(section.start))")
                        }
                    }
                }
                .scrollIndicators(.never)
                .disabled(report.audio.url == nil)
            }
            HStack(alignment: .center, spacing: 14) {
                PlayButton(isPlaying: player.isPlaying(report.songID), size: 40) { toggleSong() }
                    .disabled(report.audio.url == nil)
                VStack(alignment: .leading, spacing: 4) {
                    PlayheadWave(peaks: report.audio.peaks, sections: report.waveSections, showBands: true,
                                 id: report.songID, url: report.audio.url, duration: report.duration, player: player)
                        .frame(height: 96)
                    PlayheadClock(id: report.songID, duration: report.duration, player: player, showTotal: true)
                }
            }
            if report.audio.url == nil {
                Text("The original recording isn't in Cipher's library, so it can't play here.")
                    .font(.callout).foregroundStyle(.secondary)
            }
        }
    }

    private func toggleSong() {
        if let url = report.audio.url { player.toggle(report.songID, url: url) }
    }

    // MARK: Stems

    private var stemsSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            ReportHeading("Stems")
            if report.stems.isEmpty {
                Text("No stems for this song.").foregroundStyle(.secondary)
            }
            VStack(spacing: 0) {
                ForEach(Array(report.stems.enumerated()), id: \.element.id) { index, stem in
                    if index > 0 { Divider() }
                    StemRow(stem: stem, id: report.stemID(stem),
                            duration: stem.duration > 0 ? stem.duration : report.duration,
                            player: player, status: cutStatus["stem:\(stem.name)"], busy: cutting,
                            onReveal: { reveal(stem.path) },
                            onCut: { action in cut("stem:\(stem.name)", ["action": action, "stem": stem.name]) })
                }
            }
        }
    }

    // MARK: Samples

    private var samplesSection: some View {
        VStack(alignment: .leading, spacing: 14) {
            ReportHeading(title: "Samples") {
                Text(report.samples.count == 1 ? "1 sample" : "\(report.samples.count) samples")
                    .foregroundStyle(.secondary)
            }
            if report.samples.isEmpty {
                ContentUnavailableView {
                    Label("No Samples Yet", systemImage: "waveform")
                } description: {
                    Text("Cut a set from every stem, or choose Cut More Samples from a stem's menu.")
                } actions: {
                    Button(cutStatus["default"] ?? "Cut a Set from Every Stem") { cut("default", ["action": "default"]) }
                        .disabled(cutting)
                }
            } else {
                ForEach(report.sampleGroups, id: \.stem) { group in
                    VStack(alignment: .leading, spacing: 8) {
                        Text("\(group.stem.capitalized) · \(group.items.count)")
                            .font(.headline)
                        LazyVGrid(columns: [GridItem(.adaptive(minimum: 160, maximum: 240), spacing: 10)], spacing: 10) {
                            ForEach(group.items) { sample in
                                SampleCard(sample: sample, id: report.sampleID(sample), player: player,
                                           isNew: fresh.contains(sample.file), status: cutStatus["like:\(sample.file)"],
                                           busy: cutting,
                                           onSimilar: { cut("like:\(sample.file)", ["action": "like", "file": sample.file]) },
                                           onReveal: { reveal(sample.path) })
                            }
                        }
                    }
                }
                Text("Click a card to play it; loops repeat until you click again. Drag a card to Finder or your DAW.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
        }
    }

    /// POST /api/samples/more with the same body as the web report, then reload.
    private func cut(_ key: String, _ payload: [String: String]) {
        guard let api = model.api, !cutting else { return }
        cutStatus[key] = Self.cuttingText
        Task {
            var body: [String: Any] = ["song": report.slug]
            for (name, value) in payload { body[name] = value }
            do {
                let result: CutResult = try await api.post("/api/samples/more", json: body)
                if result.added.isEmpty {
                    await flash(key, "Nothing new")
                } else {
                    fresh = Set(result.added)
                    cutStatus[key] = nil
                    await model.refresh()
                    await reload()
                }
            } catch {
                model.alert = error.localizedDescription
                await flash(key, "Failed")
            }
        }
    }

    private func flash(_ key: String, _ text: String) async {
        cutStatus[key] = text
        try? await Task.sleep(for: .seconds(2.5))
        if cutStatus[key] == text { cutStatus[key] = nil }
    }

    private func reveal(_ path: String) {
        model.reveal([URL(fileURLWithPath: path)])
    }

    // MARK: Chords & Lyrics

    private var shownRows: [(offset: Int, element: Report.Row)] {
        let rows = Array(report.rows.enumerated())
        let query = model.search.trimmingCharacters(in: .whitespaces)
        guard !query.isEmpty else { return rows }
        return rows.filter { $0.element.text?.localizedCaseInsensitiveContains(query) == true }
    }

    private var shownChord: Report.Chord? {
        guard let index = player.activeChord, report.chords.indices.contains(index) else { return nil }
        return report.chords[index]
    }

    private var chordsSection: some View {
        let chord = shownChord
        let activeRow = player.activeRow
        return VStack(alignment: .leading, spacing: 14) {
            ReportHeading("Chords & Lyrics")
            HStack(alignment: .center, spacing: 20) {
                PianoView(notes: chord?.notes ?? [])
                VStack(alignment: .leading, spacing: 2) {
                    Text(chord?.name.sharpened ?? "No chord").font(.title3.weight(.semibold))
                    Text(chord.map { $0.notes.map(\.sharpened).joined(separator: " · ") } ?? "Click a chord to see its notes")
                        .foregroundStyle(.secondary)
                }
            }
            let rows = shownRows
            if report.rows.isEmpty {
                Text("No chords detected.").foregroundStyle(.secondary)
            } else if rows.isEmpty {
                ContentUnavailableView.search(text: model.search)
            } else {
                LazyVStack(alignment: .leading, spacing: 2) {
                    ForEach(rows, id: \.offset) { index, row in
                        LeadSheetRow(row: row, active: index == activeRow, activeChordStart: chord?.start,
                                     onSeek: { seekSong($0) },
                                     onChord: { pick($0) })
                    }
                }
            }
        }
    }

    private func seekSong(_ seconds: Double) {
        if let url = report.audio.url { player.seek(report.songID, url: url, to: seconds) }
    }

    /// Show a chord on the keyboard and play the song from it.
    private func pick(_ chord: Report.Chord) {
        if let index = report.chords.firstIndex(where: { $0.start == chord.start }) { player.selectChord(index) }
        seekSong(chord.start)
    }

    // MARK: MIDI

    private var midiSection: some View {
        VStack(alignment: .leading, spacing: 14) {
            ReportHeading("MIDI")
            if report.midi.isEmpty {
                Text("No MIDI extracted.").foregroundStyle(.secondary)
            } else {
                Grid(alignment: .leading, horizontalSpacing: 24, verticalSpacing: 8) {
                    GridRow {
                        Text("Track")
                        Text("Engine")
                        Text("Notes").gridColumnAlignment(.trailing)
                        Text("File")
                    }
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    Divider().gridCellUnsizedAxes(.horizontal)
                    ForEach(report.midi) { midi in
                        GridRow {
                            HStack(spacing: 6) {
                                Circle().fill(Color(cipherHex: midi.color)).frame(width: 8, height: 8)
                                Text(midi.track.capitalized)
                            }
                            Text(midi.engine).foregroundStyle(.secondary)
                            Text(midi.notes.map { $0.formatted() } ?? "?").monospacedDigit()
                            HStack(spacing: 6) {
                                Text(midi.file)
                                    .onDrag { fileDragProvider(midi.path) }
                                    .help("Drag to your DAW")
                                Button("Show in Finder", systemImage: "folder") { reveal(midi.path) }
                                    .labelStyle(.iconOnly)
                                    .buttonStyle(.borderless)
                                    .help("Show \(midi.file) in Finder")
                            }
                        }
                        ForEach(midi.parts, id: \.self) { part in
                            GridRow {
                                Text("↳ \(part.label)").foregroundStyle(.secondary)
                                Color.clear.gridCellUnsizedAxes([.horizontal, .vertical])
                                Text(part.notes.formatted()).monospacedDigit().foregroundStyle(.secondary)
                                Color.clear.gridCellUnsizedAxes([.horizontal, .vertical])
                            }
                        }
                        if midi.minorParts > 0 {
                            GridRow {
                                Text("↳ \(midi.minorParts) more with under 20 notes")
                                    .foregroundStyle(.secondary)
                                    .gridCellColumns(4)
                            }
                        }
                    }
                }
                Text("Drag a file name into your DAW, or show it in Finder.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
        }
    }

    // MARK: Data

    private var dataSection: some View {
        VStack(alignment: .leading, spacing: 14) {
            ReportHeading("Data")
            LazyVGrid(columns: [GridItem(.adaptive(minimum: 340), spacing: 16, alignment: .top)], alignment: .leading, spacing: 16) {
                FileGroup(title: "Source and stems", files: report.files.source, onReveal: reveal)
                FileGroup(title: "Analysis files", files: report.files.analysis, onReveal: reveal)
            }
        }
    }

    // MARK: Charts

    private var chartsSection: some View {
        VStack(alignment: .leading, spacing: 20) {
            ReportHeading("Charts")
            if report.charts.isEmpty {
                Text("No charts for this song.").foregroundStyle(.secondary)
            }
            ForEach(report.charts) { chart in
                ChartPanel(chart: chart, url: chart.url.flatMap { model.api?.url($0) })
            }
        }
    }
}

/// Pinned under the toolbar: the song's mini player and the section picker.
private struct ReportBar: View {
    let report: Report
    let player: ReportPlayer
    @Binding var tab: ReportTab

    var body: some View {
        VStack(spacing: 8) {
            HStack(spacing: 12) {
                PlayButton(isPlaying: player.isPlaying(report.songID), size: 26) {
                    if let url = report.audio.url { player.toggle(report.songID, url: url) }
                }
                .disabled(report.audio.url == nil)
                VStack(alignment: .leading, spacing: 0) {
                    Text(report.title).font(.headline).lineLimit(1)
                    Text(report.summary).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                }
                .frame(minWidth: 120, maxWidth: 260, alignment: .leading)
                PlayheadWave(peaks: report.audio.peaks, sections: report.waveSections,
                             id: report.songID, url: report.audio.url, duration: report.duration, player: player)
                    .frame(height: 26)
                PlayheadClock(id: report.songID, duration: report.duration, player: player)
                    .frame(width: 44, alignment: .trailing)
            }
            Picker("Section", selection: $tab) {
                ForEach(ReportTab.allCases) { Text($0.title).tag($0) }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .frame(maxWidth: 680)
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 10)
        .background(.bar)
    }
}
