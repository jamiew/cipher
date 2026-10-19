import AVFoundation
import Observation

/// Playback for the report: the song, its stems and samples all go through AppModel's
/// shared player, so only one thing plays at a time across the app. On top of
/// AppModel.togglePlay this adds pause and resume, seeking, looping and the playhead time.
@Observable
@MainActor
final class ReportPlayer {
    /// Playhead of the loaded item, in seconds.
    private(set) var time: Double = 0
    /// What this report last loaded into the shared player.
    private(set) var loadedID: String?
    /// The lead sheet row and chord under the song's playhead.
    private(set) var activeRow: Int?
    private(set) var activeChord: Int?

    @ObservationIgnored private var model: AppModel?
    @ObservationIgnored private weak var item: AVPlayerItem?
    @ObservationIgnored private var timeObserver: Any?
    @ObservationIgnored private var loopObserver: NSObjectProtocol?
    @ObservationIgnored private var songID = ""
    @ObservationIgnored private var rowSpans: [(start: Double, end: Double)] = []
    @ObservationIgnored private var chordSpans: [(start: Double, end: Double)] = []

    func attach(_ model: AppModel) {
        guard timeObserver == nil else { return }
        self.model = model
        timeObserver = model.player.addPeriodicTimeObserver(forInterval: CMTime(value: 1, timescale: 20), queue: .main) { [weak self] t in
            MainActor.assumeIsolated { self?.tick(t.seconds) }
        }
    }

    /// Leaving the report stops what it was playing.
    func detach() {
        stop()
        if let timeObserver { model?.player.removeTimeObserver(timeObserver) }
        timeObserver = nil
    }

    /// Where the lead sheet rows and chords sit, so the playhead can mark them.
    func configure(_ report: Report) {
        songID = report.songID
        rowSpans = report.rows.map { ($0.start, $0.end) }
        chordSpans = report.chords.map { ($0.start, $0.end) }
        activeRow = nil
        if let activeChord, activeChord >= chordSpans.count { self.activeChord = nil }
    }

    /// The shared player still holds the item this report loaded (Samples may have replaced it).
    private var ours: Bool { item != nil && model?.player.currentItem === item }

    func isLoaded(_ id: String) -> Bool { loadedID == id && ours }

    func isPlaying(_ id: String) -> Bool { model?.playingID == id }

    /// Only reads `time` for the loaded item, so idle views don't redraw as it moves.
    func playhead(for id: String) -> Double { isLoaded(id) ? time : 0 }

    func toggle(_ id: String, url: String, loop: Bool = false) {
        guard let model else { return }
        if isLoaded(id) {
            if model.playingID == id {
                model.player.pause()
                model.playingID = nil
            } else {
                if let item, item.duration.isNumeric, item.currentTime().seconds >= item.duration.seconds - 0.05 {
                    model.player.seek(to: .zero)
                }
                model.player.play()
                model.playingID = id
            }
        } else {
            load(id, url: url, loop: loop)
        }
    }

    /// Jump to `seconds`, loading the item first if needed, and play from there.
    func seek(_ id: String, url: String, to seconds: Double) {
        guard let model else { return }
        if !isLoaded(id) {
            load(id, url: url, loop: false)
        } else if model.playingID != id {
            model.player.play()
            model.playingID = id
        }
        guard isLoaded(id) else { return }
        time = seconds
        model.player.seek(to: CMTime(seconds: seconds, preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
        if id == songID { mark(seconds) }
    }

    func selectChord(_ index: Int) {
        activeChord = index
    }

    func stop() {
        if ours { model?.stopPlaying() }
        clearLoop()
        item = nil
        loadedID = nil
        time = 0
        activeRow = nil
    }

    private func load(_ id: String, url: String, loop: Bool) {
        guard let model, model.api != nil else { return }
        // togglePlay would treat the same id as a request to stop
        if model.playingID == id { model.stopPlaying() }
        model.togglePlay(id: id, audioUrl: url)
        item = model.player.currentItem
        loadedID = id
        time = 0
        activeRow = nil
        clearLoop()
        if loop, let item {
            loopObserver = NotificationCenter.default.addObserver(
                forName: AVPlayerItem.didPlayToEndTimeNotification, object: item, queue: .main
            ) { [weak self] _ in
                MainActor.assumeIsolated { self?.restart(id) }
            }
        }
    }

    private func clearLoop() {
        if let loopObserver { NotificationCenter.default.removeObserver(loopObserver) }
        loopObserver = nil
    }

    /// AppModel marks the item stopped when it ends; this runs after that and starts it over.
    private func restart(_ id: String) {
        Task { @MainActor [weak self] in
            guard let self, let model = self.model, self.isLoaded(id) else { return }
            model.player.seek(to: .zero)
            model.player.play()
            model.playingID = id
        }
    }

    private func tick(_ seconds: Double) {
        guard ours, seconds.isFinite else { return }
        if seconds != time { time = seconds }
        if loadedID == songID { mark(seconds) }
    }

    private func mark(_ seconds: Double) {
        let row = rowSpans.lastIndex { $0.start <= seconds && seconds < $0.end }
        if row != activeRow { activeRow = row }
        if let chord = chordSpans.lastIndex(where: { $0.start <= seconds && seconds < $0.end }), chord != activeChord {
            activeChord = chord
        }
    }
}
