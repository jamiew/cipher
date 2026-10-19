import AppKit
import SwiftUI

// Building blocks of the native report (ReportView.swift lays them out).

/// Round play/pause button in the accent color.
struct PlayButton: View {
    let isPlaying: Bool
    var size: CGFloat = 28
    let action: () -> Void
    @Environment(\.isEnabled) private var isEnabled

    var body: some View {
        Button(action: action) {
            Image(systemName: isPlaying ? "pause.fill" : "play.fill")
                .font(.system(size: size * 0.38, weight: .semibold))
                .foregroundStyle(.white)
                .frame(width: size, height: size)
                .background(Circle().fill(.tint))
                .opacity(isEnabled ? 1 : 0.4)
        }
        .buttonStyle(.plain)
        .help(isPlaying ? "Pause" : "Play")
        .accessibilityLabel(isPlaying ? "Pause" : "Play")
    }
}

struct ReportHeading<Trailing: View>: View {
    let title: String
    @ViewBuilder var trailing: Trailing

    var body: some View {
        HStack(alignment: .firstTextBaseline) {
            Text(title).font(.title2.bold())
            Spacer()
            trailing
        }
    }
}

extension ReportHeading where Trailing == EmptyView {
    init(_ title: String) {
        self.init(title: title) { EmptyView() }
    }
}

struct StatPanel: View {
    let label: String
    let value: String
    var detail: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label).font(.caption).foregroundStyle(.secondary)
            Text(value).font(.title3.weight(.semibold)).lineLimit(1)
            Text(detail ?? " ").font(.caption).foregroundStyle(.secondary).lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(12)
        .background(.background.secondary, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).strokeBorder(.separator, lineWidth: 0.5))
        .accessibilityElement(children: .combine)
    }
}

/// A waveform with the playhead of one player item; click or drag to seek it.
struct PlayheadWave: View {
    let peaks: [Double]
    var color: Color = .accentColor
    var sections: [WaveSection] = []
    var showBands = false
    let id: String
    let url: String?
    let duration: Double
    let player: ReportPlayer

    var body: some View {
        WaveformView(peaks: peaks, color: color, sections: sections, showBands: showBands,
                     progress: player.isLoaded(id) && duration > 0 ? player.playhead(for: id) / duration : nil,
                     onSeek: seek)
    }

    private var seek: ((Double) -> Void)? {
        guard let url else { return nil }
        let id = self.id, duration = self.duration, player = self.player
        return { fraction in player.seek(id, url: url, to: fraction * duration) }
    }
}

/// The playhead time of one player item, or its length while it isn't loaded.
struct PlayheadClock: View {
    let id: String
    let duration: Double
    let player: ReportPlayer
    var showTotal = false

    var body: some View {
        let loaded = player.isLoaded(id)
        let now = player.playhead(for: id)
        Group {
            if showTotal {
                Text("\(Report.clock(now)) / \(Report.clock(duration))")
            } else {
                Text(Report.clock(loaded ? now : duration))
            }
        }
        .font(.callout.monospacedDigit())
        .foregroundStyle(.secondary)
    }
}

/// A file the user can drag to Finder or a DAW. It's offered as a file URL rather than
/// its contents, so the copy keeps the file's real name instead of "Waveform audio.wav".
func fileDragProvider(_ path: String) -> NSItemProvider {
    let url = URL(fileURLWithPath: path)
    let provider = NSItemProvider(object: url as NSURL)
    provider.suggestedName = url.deletingPathExtension().lastPathComponent
    return provider
}

struct StemRow: View {
    let stem: Report.Stem
    let id: String
    let duration: Double
    let player: ReportPlayer
    let status: String?
    let busy: Bool
    let onReveal: () -> Void
    let onCut: (String) -> Void

    var body: some View {
        let color = Color(cipherHex: stem.color)
        HStack(spacing: 12) {
            PlayButton(isPlaying: player.isPlaying(id)) {
                if let url = stem.url { player.toggle(id, url: url) }
            }
            .disabled(stem.url == nil)
            VStack(alignment: .leading, spacing: 1) {
                Text(stem.name.capitalized).font(.headline)
                if let status {
                    Text(status).font(.caption).foregroundStyle(.secondary)
                }
            }
            .frame(width: 96, alignment: .leading)
            .onDrag { fileDragProvider(stem.path) }
            PlayheadWave(peaks: stem.peaks, color: color, id: id, url: stem.url, duration: duration, player: player)
                .frame(height: 36)
            PlayheadClock(id: id, duration: duration, player: player)
                .frame(width: 44, alignment: .trailing)
            Button("Show in Finder", systemImage: "folder", action: onReveal)
                .labelStyle(.iconOnly)
                .buttonStyle(.borderless)
                .help("Show \(stem.name).wav in Finder")
            Menu {
                Button("Cut More Samples") { onCut("more") }
                Button("Use Whole Stem as Sample") { onCut("whole") }
            } label: {
                Image(systemName: "ellipsis.circle")
            }
            .menuStyle(.borderlessButton)
            .menuIndicator(.hidden)
            .fixedSize()
            .disabled(busy)
            .help("More actions for \(stem.name)")
        }
        .padding(.vertical, 6)
        .contextMenu {
            Button("Show in Finder", action: onReveal)
            Button("Copy Path") {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(stem.path, forType: .string)
            }
        }
    }
}

struct SampleCard: View {
    let sample: Report.SampleItem
    let id: String
    let player: ReportPlayer
    let isNew: Bool
    let status: String?
    let busy: Bool
    let onSimilar: () -> Void
    let onReveal: () -> Void
    @State private var peaks: [Double] = []

    private var length: String {
        (sample.loop ? "loop · " : "") + String(format: sample.dur < 1 ? "%.2fs" : "%.1fs", sample.dur)
    }

    var body: some View {
        let color = Color(cipherHex: sample.color)
        let playing = player.isPlaying(id)
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline) {
                Text(Report.sentence(sample.label)).font(.callout.weight(.semibold)).lineLimit(1)
                Spacer(minLength: 4)
                Text(length).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
            }
            PlayheadWave(peaks: peaks, color: color, id: id, url: nil, duration: sample.dur, player: player)
                .frame(height: 28)
            HStack {
                Text(Report.clock(sample.start)).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                Spacer()
                Button(status ?? "Similar", action: onSimilar)
                    .buttonStyle(.borderless)
                    .controlSize(.small)
                    .disabled(busy)
                    .help("Cut more samples that sound like this one")
            }
        }
        .padding(10)
        .background(playing ? color.opacity(0.14) : Color.secondary.opacity(0.07),
                    in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous)
            .strokeBorder(playing ? color : isNew ? Color.accentColor : Color(nsColor: .separatorColor),
                          lineWidth: playing || isNew ? 1.5 : 0.5))
        .contentShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .onTapGesture { player.toggle(id, url: sample.url, loop: sample.loop) }
        .onDrag { fileDragProvider(sample.path) }
        .contextMenu {
            Button(playing ? "Stop" : "Play") { player.toggle(id, url: sample.url, loop: sample.loop) }
            Button("Cut Similar Samples", action: onSimilar).disabled(busy)
            Divider()
            Button("Show in Finder", action: onReveal)
            Button("Copy Path") {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(sample.path, forType: .string)
            }
        }
        .help(sample.score.map { "From \(Report.clock(sample.start)) · score \(String(format: "%.2f", $0))" }
            ?? "From \(Report.clock(sample.start))")
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(.isButton)
        .accessibilityAction { player.toggle(id, url: sample.url, loop: sample.loop) }
        .task(id: sample.path) { peaks = await SamplePeaks.load(sample.path) }
    }
}

/// Two octaves from C with the chord's notes lit, stacked up from the root.
struct PianoView: View {
    let notes: [String]

    static let pitchClasses = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
    private static let whitePitches = [0, 2, 4, 5, 7, 9, 11]
    /// Black key pitch and the white key it sits after, within an octave.
    private static let blackKeys = [(1, 0), (3, 1), (6, 3), (8, 4), (10, 5)]

    /// Semitones above the low C for each note, each one above the last.
    static func keys(for notes: [String]) -> [Int: String] {
        var lit: [Int: String] = [:]
        var last = -1
        for note in notes {
            guard let pc = pitchClasses.firstIndex(of: note) else { continue }
            var key = pc
            while key <= last { key += 12 }
            if key < 24 { lit[key] = note }
            last = key
        }
        return lit
    }

    var body: some View {
        let lit = Self.keys(for: notes)
        Canvas { ctx, size in
            let whiteWidth = size.width / 14, height = size.height
            for i in 0 ..< 14 {
                let key = (i / 7) * 12 + Self.whitePitches[i % 7]
                let rect = CGRect(x: CGFloat(i) * whiteWidth, y: 0, width: whiteWidth - 1, height: height)
                let shape = Path(roundedRect: rect, cornerRadius: 3)
                ctx.fill(shape, with: .color(lit[key] != nil ? .accentColor : .white))
                ctx.stroke(shape, with: .color(.black.opacity(0.25)), lineWidth: 0.5)
                if let name = lit[key] {
                    ctx.draw(Text(name.sharpened).font(.system(size: 9, weight: .semibold)).foregroundStyle(.white),
                             at: CGPoint(x: rect.midX, y: height - 9))
                }
            }
            let blackWidth = whiteWidth * 0.6, blackHeight = height * 0.6
            for octave in 0 ..< 2 {
                for (pitch, after) in Self.blackKeys {
                    let key = octave * 12 + pitch
                    let x = CGFloat(octave * 7 + after + 1) * whiteWidth - blackWidth / 2 - 0.5
                    let rect = CGRect(x: x, y: 0, width: blackWidth, height: blackHeight)
                    ctx.fill(Path(roundedRect: rect, cornerRadius: 2), with: .color(lit[key] != nil ? .accentColor : Color(white: 0.12)))
                    if let name = lit[key] {
                        ctx.draw(Text(name.sharpened).font(.system(size: 8, weight: .semibold)).foregroundStyle(.white),
                                 at: CGPoint(x: rect.midX, y: blackHeight - 8))
                    }
                }
            }
        }
        .frame(width: 364, height: 72)
        .accessibilityElement()
        .accessibilityLabel(notes.isEmpty ? "Keyboard" : "Keyboard showing \(notes.map(\.sharpened).joined(separator: ", "))")
    }
}

/// Lays its children out left to right and wraps them onto new lines, like words.
struct FlowLayout: Layout {
    var spacing: CGFloat = 5
    var lineSpacing: CGFloat = 4

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let maxWidth = proposal.width ?? .infinity
        var x: CGFloat = 0, y: CGFloat = 0, lineHeight: CGFloat = 0, widest: CGFloat = 0
        for view in subviews {
            let size = view.sizeThatFits(.unspecified)
            if x > 0, x + size.width > maxWidth {
                y += lineHeight + lineSpacing
                x = 0
                lineHeight = 0
            }
            widest = max(widest, x + size.width)
            x += size.width + spacing
            lineHeight = max(lineHeight, size.height)
        }
        return CGSize(width: widest, height: y + lineHeight)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        var x = bounds.minX, y = bounds.minY, lineHeight: CGFloat = 0
        for view in subviews {
            let size = view.sizeThatFits(.unspecified)
            if x > bounds.minX, x + size.width > bounds.maxX {
                y += lineHeight + lineSpacing
                x = bounds.minX
                lineHeight = 0
            }
            view.place(at: CGPoint(x: x, y: y), anchor: .topLeading, proposal: ProposedViewSize(size))
            x += size.width + spacing
            lineHeight = max(lineHeight, size.height)
        }
    }
}

struct ChordChip: View {
    let chord: Report.Chord
    let active: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Text(chord.name.sharpened)
                .font(.callout.weight(.semibold))
                .foregroundStyle(active ? Color.accentColor : Color.primary)
        }
        .buttonStyle(.plain)
        .help(chord.beats == 1 ? "Lasts 1 beat" : "Lasts \(chord.beats) beats")
    }
}

/// One lead sheet row: the time, then the lyric with its chords above the words (or spread
/// along the line when there are no word timings), or a run of chords between lines.
struct LeadSheetRow: View {
    let row: Report.Row
    let active: Bool
    let activeChordStart: Double?
    let onSeek: (Double) -> Void
    let onChord: (Report.Chord) -> Void

    private static let chordLine: CGFloat = 18

    private var chordsAbove: Bool { row.kind == "lyric" && !row.chords.isEmpty }

    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            Text(Report.clock(row.start))
                .font(.callout.monospacedDigit())
                .foregroundStyle(active ? Color.accentColor : Color.secondary)
                .frame(width: 40, alignment: .trailing)
                .padding(.top, chordsAbove ? Self.chordLine : 0)
            content
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.vertical, 5)
        .padding(.horizontal, 8)
        .background(active ? Color.accentColor.opacity(0.14) : Color.clear,
                    in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .contentShape(Rectangle())
        .onTapGesture { onSeek(row.start) }
        .accessibilityElement(children: .contain)
        .accessibilityAction(named: "Play From Here") { onSeek(row.start) }
    }

    private func chip(_ chord: Report.Chord) -> ChordChip {
        ChordChip(chord: chord, active: chord.start == activeChordStart) { onChord(chord) }
    }

    @ViewBuilder private var content: some View {
        if row.kind == "lyric", let words = row.words, !words.isEmpty {
            FlowLayout(spacing: 5, lineSpacing: 6) {
                ForEach(Array(words.enumerated()), id: \.offset) { index, word in
                    VStack(alignment: .leading, spacing: 0) {
                        if chordsAbove {
                            HStack(spacing: 6) {
                                ForEach(row.chords.filter { $0.word == index }, id: \.start) { chip($0) }
                            }
                            .frame(height: Self.chordLine, alignment: .leading)
                        }
                        Text(word.w)
                    }
                }
            }
        } else if row.kind == "lyric" {
            Text(row.text ?? "")
                .padding(.top, chordsAbove ? Self.chordLine : 0)
                .overlay(alignment: .topLeading) {
                    GeometryReader { geo in
                        ForEach(row.chords, id: \.start) { chord in
                            chip(chord).offset(x: (chord.pos ?? 0) * geo.size.width)
                        }
                    }
                    .frame(height: Self.chordLine)
                }
        } else if row.chords.isEmpty {
            Text("No chords").foregroundStyle(.secondary)
        } else {
            FlowLayout(spacing: 6) {
                ForEach(Array(row.chords.enumerated()), id: \.offset) { index, chord in
                    HStack(spacing: 6) {
                        if index > 0 { Text("→").foregroundStyle(.tertiary) }
                        chip(chord)
                    }
                }
            }
        }
    }
}

/// A titled list of files, each with Show in Finder, draggable out of the window.
struct FileGroup: View {
    let title: String
    let files: [Report.DataFile]
    let onReveal: (String) -> Void

    var body: some View {
        GroupBox {
            VStack(spacing: 0) {
                ForEach(Array(files.enumerated()), id: \.element.id) { index, file in
                    if index > 0 { Divider() }
                    HStack(spacing: 8) {
                        Image(nsImage: NSWorkspace.shared.icon(forFile: file.path))
                            .resizable()
                            .frame(width: 16, height: 16)
                        Text(file.name).lineLimit(1).truncationMode(.middle)
                        Spacer(minLength: 8)
                        Text(Report.sentence(file.what)).font(.callout).foregroundStyle(.secondary).lineLimit(1)
                        Button("Show in Finder", systemImage: "folder") { onReveal(file.path) }
                            .labelStyle(.iconOnly)
                            .buttonStyle(.borderless)
                            .help("Show \(file.name) in Finder")
                    }
                    .padding(.vertical, 6)
                    .contentShape(Rectangle())
                    .onDrag { fileDragProvider(file.path) }
                    .contextMenu {
                        Button("Open") { NSWorkspace.shared.open(URL(fileURLWithPath: file.path)) }
                        Button("Show in Finder") { onReveal(file.path) }
                        Button("Copy Path") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString(file.path, forType: .string)
                        }
                    }
                }
                if files.isEmpty {
                    Text("No files").foregroundStyle(.secondary).frame(maxWidth: .infinity, alignment: .leading).padding(.vertical, 6)
                }
            }
            .padding(.horizontal, 4)
        } label: {
            Text(title).font(.headline)
        }
    }
}

struct ChartPanel: View {
    let chart: Report.Chart
    let url: URL?

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(chart.title).font(.headline)
                if !chart.subtitle.isEmpty {
                    Text(chart.subtitle).foregroundStyle(.secondary)
                }
            }
            AsyncImage(url: url) { phase in
                if let image = phase.image {
                    image.resizable().aspectRatio(contentMode: .fit)
                } else if phase.error != nil {
                    Label("Couldn't load this chart", systemImage: "exclamationmark.triangle")
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, minHeight: 80)
                } else {
                    ProgressView().frame(maxWidth: .infinity, minHeight: 120)
                }
            }
            // the charts are drawn for a white page, so they sit on a light panel in dark mode too
            .padding(12)
            .background(Color(white: 0.99), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).strokeBorder(.separator, lineWidth: 0.5))
            .environment(\.colorScheme, .light)
        }
    }
}
