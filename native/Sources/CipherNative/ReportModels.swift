import Foundation
import SwiftUI

/// GET /api/report/<slug>: everything the native report shows for one song. URLs are
/// server paths; paths are files on this Mac.
struct Report: Decodable {
    struct Source: Decodable {
        let path: String?
        let name: String
        let url: String?
    }

    struct Audio: Decodable {
        let url: String?
        let peaks: [Double]
    }

    struct SongSection: Decodable, Hashable {
        let label: String
        let start: Double
        let end: Double
        let color: String
    }

    struct Stem: Decodable, Identifiable {
        let name: String
        let url: String?
        let path: String
        let color: String
        let peaks: [Double]
        let duration: Double

        var id: String { name }
    }

    struct SampleItem: Decodable, Identifiable {
        let file: String
        let label: String
        let stem: String
        let mode: String
        /// Loops and phrases repeat until clicked again, like the web report.
        let loop: Bool
        let start: Double
        let dur: Double
        let bars: Double?
        let score: Double?
        let color: String
        let url: String
        let path: String

        var id: String { file }
    }

    struct Chord: Decodable, Hashable {
        let name: String
        let start: Double
        let end: Double
        let notes: [String]
        let beats: Int
        /// Lyric rows with word timings: the word the chord sits over.
        let word: Int?
        /// Lyric rows without word timings: how far along the line it starts (0...0.95).
        let pos: Double?
    }

    struct Word: Decodable, Hashable {
        let w: String
        let start: Double
        let end: Double
    }

    /// A lead sheet row: a lyric line with the chords played under it, or a run of
    /// chords between lines ("instr").
    struct Row: Decodable {
        let kind: String
        let start: Double
        let end: Double
        let text: String?
        let words: [Word]?
        let chords: [Chord]
    }

    struct MidiPart: Decodable, Hashable {
        let label: String
        let notes: Int
    }

    struct MidiFile: Decodable, Identifiable {
        let file: String
        let track: String
        let engine: String
        let color: String
        let url: String?
        let path: String
        let notes: Int?
        let parts: [MidiPart]
        let minorParts: Int

        var id: String { file }
    }

    struct Chart: Decodable, Identifiable {
        let title: String
        let subtitle: String
        let url: String?

        var id: String { title }
    }

    struct DataFile: Decodable, Identifiable {
        let name: String
        let what: String
        let url: String?
        let path: String

        var id: String { path }
    }

    struct Files: Decodable {
        let source: [DataFile]
        let analysis: [DataFile]
    }

    let slug: String
    let title: String
    let key: String
    let altKeys: [String]
    let bpm: Double
    /// Set when the tempo reads fast enough that it may be double time.
    let halfBpm: Int?
    let duration: Double
    let profile: String?
    let coverUrl: String?
    let songDir: String
    let source: Source
    let audio: Audio
    let sections: [SongSection]
    let stems: [Stem]
    let samples: [SampleItem]
    let chords: [Chord]
    let chordCount: Int
    let rows: [Row]
    let midi: [MidiFile]
    let charts: [Chart]
    let files: Files
}

extension Report {
    /// "4:11"
    static func clock(_ seconds: Double) -> String {
        let s = max(0, Int(seconds.isFinite ? seconds : 0))
        return "\(s / 60):\(String(format: "%02d", s % 60))"
    }

    /// "drum loop" reads as "Drum loop" in a label.
    static func sentence(_ text: String) -> String {
        text.prefix(1).uppercased() + text.dropFirst()
    }

    /// "G minor · 89 BPM · 4:11"
    var summary: String { "\(key.sharpened) · \(Int(bpm.rounded())) BPM · \(Self.clock(duration))" }

    /// The id the shared player knows the full song by.
    var songID: String { "report:\(slug)" }

    func stemID(_ stem: Stem) -> String { "stem:\(slug)/\(stem.name)" }

    /// Same id the Samples list uses, so both show the same sample as playing.
    func sampleID(_ sample: SampleItem) -> String { "\(slug)/\(sample.file)" }

    var waveSections: [WaveSection] {
        guard duration > 0 else { return [] }
        return sections.map { WaveSection(start: $0.start / duration, end: $0.end / duration, color: Color(cipherHex: $0.color)) }
    }

    /// Samples in one group per stem, in the server's order (drums first, loops leading).
    var sampleGroups: [(stem: String, items: [SampleItem])] {
        var groups: [(stem: String, items: [SampleItem])] = []
        for sample in samples {
            if let i = groups.firstIndex(where: { $0.stem == sample.stem }) {
                groups[i].items.append(sample)
            } else {
                groups.append((sample.stem, [sample]))
            }
        }
        return groups
    }
}
