import AVFoundation
import SwiftUI

extension Color {
    /// "#e35d6a" from the server's palettes. Anything unreadable comes out gray.
    init(cipherHex hex: String) {
        let digits = hex.trimmingCharacters(in: CharacterSet(charactersIn: "#"))
        let full = digits.count == 3 ? digits.map { "\($0)\($0)" }.joined() : digits
        guard full.count == 6, let value = UInt32(full, radix: 16) else {
            self = .gray
            return
        }
        self.init(red: Double((value >> 16) & 0xff) / 255, green: Double((value >> 8) & 0xff) / 255,
                  blue: Double(value & 0xff) / 255)
    }
}

/// A colored stretch of a waveform, as fractions of its width.
struct WaveSection: Hashable {
    let start: Double
    let end: Double
    let color: Color
}

/// Bars drawn from normalized peaks (0...1). Bars after the playhead are dimmed. With
/// `sections`, each bar takes the color of the section it falls in and the sections get a
/// faint band with a colored top edge. With `onSeek`, clicking or dragging reports the
/// position as a fraction of the width.
struct WaveformView: View {
    var peaks: [Double]
    var color: Color = .accentColor
    var sections: [WaveSection] = []
    var showBands = false
    /// 0...1 through the audio, or nil when it isn't loaded.
    var progress: Double?
    var barWidth: CGFloat = 2
    var spacing: CGFloat = 1
    var onSeek: ((Double) -> Void)?

    var body: some View {
        if let onSeek {
            GeometryReader { geo in
                canvas
                    .contentShape(Rectangle())
                    .gesture(DragGesture(minimumDistance: 0).onChanged { value in
                        guard geo.size.width > 0 else { return }
                        onSeek(min(max(value.location.x / geo.size.width, 0), 1))
                    })
            }
            .accessibilityElement()
            .accessibilityLabel("Waveform")
            .accessibilityValue(progress.map { "\(Int(($0 * 100).rounded())) percent" } ?? "")
            .accessibilityAdjustableAction { direction in
                let now = progress ?? 0
                onSeek(min(max(now + (direction == .increment ? 0.05 : -0.05), 0), 1))
            }
        } else {
            canvas.accessibilityHidden(true)
        }
    }

    private var canvas: some View {
        Canvas { ctx, size in
            draw(in: &ctx, size: size)
        }
    }

    private func sectionIndex(at fraction: Double) -> Int? {
        sections.firstIndex { fraction >= $0.start && fraction < $0.end }
    }

    private func draw(in ctx: inout GraphicsContext, size: CGSize) {
        let width = size.width, height = size.height
        guard width > 0, height > 0 else { return }
        let top: CGFloat = showBands ? 4 : 0
        if showBands {
            for section in sections {
                let x0 = section.start * width, x1 = section.end * width
                ctx.fill(Path(CGRect(x: x0, y: 0, width: x1 - x0, height: height)), with: .color(section.color.opacity(0.07)))
                ctx.fill(Path(CGRect(x: x0, y: 0, width: max(0, x1 - x0 - 1), height: 2)), with: .color(section.color.opacity(0.85)))
            }
        }
        let played = progress ?? 0
        let usable = height - top
        guard !peaks.isEmpty else {
            ctx.fill(Path(CGRect(x: 0, y: top + usable / 2 - 0.5, width: width, height: 1)), with: .color(color.opacity(0.35)))
            return
        }
        let step = barWidth + spacing
        let bars = max(1, Int(width / step))
        // one path per color and played state keeps the fill count small
        var paths: [Int: Path] = [:]
        for bar in 0 ..< bars {
            let lo = bar * peaks.count / bars
            let hi = max(lo + 1, (bar + 1) * peaks.count / bars)
            var peak = 0.0
            for i in lo ..< min(hi, peaks.count) { peak = max(peak, peaks[i]) }
            let barHeight = max(1, CGFloat(peak) * usable)
            let fraction = (Double(bar) + 0.5) / Double(bars)
            let colorIndex = sectionIndex(at: fraction) ?? -1
            let key = (colorIndex + 1) * 2 + (progress != nil && fraction <= played ? 1 : 0)
            paths[key, default: Path()].addRect(CGRect(x: CGFloat(bar) * step, y: top + (usable - barHeight) / 2,
                                                       width: barWidth, height: barHeight))
        }
        for (key, path) in paths {
            let colorIndex = key / 2 - 1
            let base = colorIndex >= 0 && colorIndex < sections.count ? sections[colorIndex].color : color
            ctx.fill(path, with: .color(key % 2 == 1 ? base : base.opacity(progress == nil ? 0.75 : 0.4)))
        }
        if let progress, progress > 0, progress < 1 {
            ctx.fill(Path(CGRect(x: progress * width - 0.5, y: 0, width: 1, height: height)), with: .color(.primary.opacity(0.65)))
        }
    }
}

/// Peaks for short sample files, read straight from disk (the app runs next to the server)
/// and kept for the session.
enum SamplePeaks {
    @MainActor private static var cache: [String: [Double]] = [:]

    @MainActor static func load(_ path: String, count: Int = 96) async -> [Double] {
        if let hit = cache[path] { return hit }
        let peaks = await Task.detached(priority: .utility) { compute(path, count: count) }.value
        if !peaks.isEmpty { cache[path] = peaks }
        return peaks
    }

    nonisolated static func compute(_ path: String, count: Int) -> [Double] {
        guard let file = try? AVAudioFile(forReading: URL(fileURLWithPath: path)) else { return [] }
        // a minute is plenty for a card; longer files only show their start
        let frames = AVAudioFrameCount(min(file.length, AVAudioFramePosition(file.processingFormat.sampleRate * 60)))
        guard frames > 0, let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: frames),
              (try? file.read(into: buffer, frameCount: frames)) != nil,
              let data = buffer.floatChannelData?[0] else { return [] }
        let total = Int(buffer.frameLength)
        let step = max(1, total / count)
        var peaks = [Double](repeating: 0, count: count)
        var loudest: Float = 1e-6
        for k in 0 ..< count {
            var m: Float = 0
            var j = k * step
            let end = min(total, j + step)
            while j < end {
                m = max(m, abs(data[j]))
                j += 1
            }
            peaks[k] = Double(m)
            loudest = max(loudest, m)
        }
        return peaks.map { $0 / Double(loudest) }
    }
}
