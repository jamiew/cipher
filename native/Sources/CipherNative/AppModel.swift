import AppKit
import AVFoundation
import Observation
import SwiftUI

/// The top-level areas in the sidebar.
enum Area: String, CaseIterable, Identifiable {
    case library, samples, digitakt

    var id: Self { self }

    var title: String {
        switch self {
        case .library: "Library"
        case .samples: "Samples"
        case .digitakt: "Digitakt Packs"
        }
    }

    var symbol: String {
        switch self {
        case .library: "square.grid.2x2"
        case .samples: "waveform"
        case .digitakt: "shippingbox"
        }
    }
}

/// A place the detail area can show. Back and forward walk a history of these.
enum Route: Hashable {
    case area(Area)
    case song(String)
    case job(String)
}

@Observable
@MainActor
final class AppModel {
    enum Phase: Equatable {
        case starting
        case ready
        case failed(String)
    }

    let server = Server()
    var phase = Phase.starting
    var api: API?
    var dataRoot: URL?

    var songs: [Song] = []
    var samples: [Sample] = []
    var jobs: [Job] = []

    var search = ""
    var searchFocusRequest = 0
    var showAnalyze = false
    var analyzeStartsWithFile = false
    var alert: String?
    var notice: String?

    // MARK: Navigation

    private(set) var history: [Route] = [.area(.library)]
    private(set) var position = 0
    var route: Route { history[position] }
    var canGoBack: Bool { position > 0 }
    var canGoForward: Bool { position < history.count - 1 }

    var area: Area? {
        switch route {
        case let .area(area): area
        case .song: .library
        case .job: nil
        }
    }

    /// The sidebar highlights the area a song belongs to; picking a finished job opens its report.
    var sidebarSelection: Route? {
        get {
            if case .song = route { return .area(.library) }
            return route
        }
        set {
            guard let newValue else { return }
            if case let .job(id) = newValue, let job = jobs.first(where: { $0.id == id }),
               job.reportUrl != nil, let slug = job.slug {
                navigate(to: .song(slug))
            } else {
                navigate(to: newValue)
            }
        }
    }

    /// Search filters the current view, so it starts empty on each new one.
    func navigate(to target: Route) {
        guard target != route else { return }
        history = Array(history[...position]) + [target]
        position = history.count - 1
        search = ""
    }

    func goBack() {
        guard canGoBack else { return }
        position -= 1
        search = ""
    }

    func goForward() {
        guard canGoForward else { return }
        position += 1
        search = ""
    }

    func song(_ slug: String) -> Song? { songs.first { $0.slug == slug } }

    func title(forSong slug: String) -> String { song(slug)?.title ?? slug }

    var title: String {
        switch route {
        case let .area(area): area.title
        case let .song(slug): title(forSong: slug)
        case let .job(id): jobs.first { $0.id == id }.map(jobTitle) ?? "Analysis"
        }
    }

    var subtitle: String {
        if let notice { return notice }
        switch route {
        case .area(.library): return Self.count(shownSongs.count, of: songs.count, "song", searching: isSearching)
        case .area(.samples): return Self.count(shownSampleRows.count, of: samples.count, "sample", searching: isSearching)
        case .area(.digitakt): return pickedSamples.isEmpty ? "No samples picked" : "\(pickedSamples.count) picked"
        case let .song(slug): return song(slug)?.keyAndTempo ?? ""
        case let .job(id): return jobs.first { $0.id == id }?.subtitle ?? ""
        }
    }

    var isSearching: Bool { !search.trimmingCharacters(in: .whitespaces).isEmpty }

    /// "166 samples", or "21 of 166 samples" while a search filters the list.
    private static func count(_ shown: Int, of total: Int, _ noun: String, searching: Bool) -> String {
        let nouns = total == 1 ? noun : noun + "s"
        return searching ? "\(shown) of \(total) \(nouns)" : "\(total) \(nouns)"
    }

    var searchPrompt: String {
        switch route {
        case .area(.library): "Search Songs"
        case .area(.samples), .area(.digitakt): "Search Samples"
        case .song: "Find in Report"
        case .job: "Search"
        }
    }

    // MARK: Startup and refresh

    func start() async {
        phase = .starting
        do {
            let base = try await server.start()
            api = API(base: base)
            phase = .ready
            await refresh()
            pollJobs()
        } catch {
            phase = .failed(error.localizedDescription)
        }
    }

    func stop() {
        player.pause()
        server.stop()
    }

    func refresh() async {
        guard let api else { return }
        async let library = api.get("/api/library", as: Library.self)
        async let sampleList = api.get("/api/samples", as: SampleList.self)
        do {
            let lib = try await library
            songs = lib.songs
            dataRoot = URL(fileURLWithPath: lib.root)
            samples = try await sampleList.samples
        } catch {
            alert = "Couldn't load the library: \(error.localizedDescription)"
        }
        await refreshJobs()
        if area == .digitakt { await loadDigitakt() }
    }

    func refreshJobs() async {
        guard let api, let fresh = try? await api.get("/api/status", as: [Job].self) else { return }
        let finished = jobs.filter(\.isActive).contains { old in fresh.first { $0.id == old.id }?.isActive == false }
        jobs = fresh.sorted { ($0.started ?? 0) > ($1.started ?? 0) }
        if finished { await refresh() }
    }

    private var pollTask: Task<Void, Never>?

    private func pollJobs() {
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                let busy = self?.jobs.contains(where: \.isActive) ?? false
                try? await Task.sleep(for: .seconds(busy ? 1.5 : 8))
                await self?.refreshJobs()
            }
        }
    }

    /// Running jobs, then the few most recent finished ones, one row per song: analyzing a
    /// song again shouldn't stack up rows that all say the same thing.
    var activity: [Job] {
        var seen = Set<String>()
        let finished = jobs.filter { !$0.isActive }.filter { seen.insert($0.slug ?? $0.url).inserted }
        return jobs.filter(\.isActive) + finished.prefix(5)
    }

    /// Set to a job id to open that job's log the next time its page shows.
    var expandLogForJob: String?

    func jobTitle(_ job: Job) -> String {
        job.slug.flatMap { song($0)?.title } ?? job.title ?? job.sourceLabel
    }

    // MARK: Analyze

    func showAnalyzeSheet(withFile: Bool = false) {
        analyzeStartsWithFile = withFile
        showAnalyze = true
    }

    func analyze(url: String, profile: String) async throws {
        guard let api else { return }
        let id = try await api.analyze(source: url.trimmingCharacters(in: .whitespacesAndNewlines), profile: profile)
        await jobStarted(id)
    }

    func analyze(file: URL, profile: String) async throws {
        guard let api else { return }
        notice = "Uploading \(file.lastPathComponent)…"
        defer { notice = nil }
        let id = try await api.upload(file: file, profile: profile)
        await jobStarted(id)
    }

    private func jobStarted(_ id: String) async {
        await refreshJobs()
        pollJobs()
        navigate(to: .job(id))
    }

    static let audioExtensions: Set<String> = ["aac", "aif", "aiff", "flac", "m4a", "mp3", "mp4", "ogg", "opus", "wav", "webm"]

    static let youTubeHosts: Set<String> = ["youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"]

    /// Audio files and YouTube links dropped on the window start an analysis with the
    /// profile last used in the sheet. The server takes the same file types and hosts.
    func analyzeDropped(_ urls: [URL]) -> Bool {
        let audio = urls.filter { $0.isFileURL && Self.audioExtensions.contains($0.pathExtension.lowercased()) }
        let links = urls.filter { !$0.isFileURL && Self.youTubeHosts.contains($0.host()?.lowercased() ?? "") }
        guard !audio.isEmpty || !links.isEmpty else { return false }
        let profile = UserDefaults.standard.string(forKey: "profile") ?? "standard"
        Task {
            for file in audio {
                do { try await analyze(file: file, profile: profile) } catch { alert = error.localizedDescription }
            }
            for link in links {
                do { try await analyze(url: link.absoluteString, profile: profile) } catch { alert = error.localizedDescription }
            }
        }
        return true
    }

    // MARK: Samples

    let player = AVPlayer()
    var playingID: String?
    var sampleSelection = Set<String>()
    private var endObserver: NSObjectProtocol?

    var selectedSamples: [Sample] { samples.filter { sampleSelection.contains($0.id) } }

    func fileURL(for songSlug: String, file: String) -> URL? {
        dataRoot?.appendingPathComponent("analysis/\(songSlug)/samples/\(file)")
    }

    func togglePlay(id: String, audioUrl: String) {
        guard let api else { return }
        if playingID == id {
            stopPlaying()
            return
        }
        let item = AVPlayerItem(url: api.url(audioUrl))
        if let endObserver { NotificationCenter.default.removeObserver(endObserver) }
        endObserver = NotificationCenter.default.addObserver(
            forName: AVPlayerItem.didPlayToEndTimeNotification, object: item, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated { self?.playingID = nil }
        }
        player.replaceCurrentItem(with: item)
        player.play()
        playingID = id
    }

    func stopPlaying() {
        player.pause()
        player.replaceCurrentItem(with: nil)
        playingID = nil
    }

    func playSelection() {
        if playingID != nil, sampleSelection.contains(playingID!) || sampleSelection.isEmpty {
            stopPlaying()
        } else if let sample = selectedSamples.first {
            togglePlay(id: sample.id, audioUrl: sample.audioUrl)
        }
    }

    func reveal(_ urls: [URL]) {
        NSWorkspace.shared.activateFileViewerSelecting(urls)
    }

    func copyPaths(_ urls: [URL]) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(urls.map(\.path).joined(separator: "\n"), forType: .string)
    }

    var cuttingMore = false

    /// Cut more samples that sound like this one (more_samples.py "like").
    func moreLike(_ sample: Sample) async {
        guard let api, !cuttingMore else { return }
        cuttingMore = true
        notice = "Cutting samples like \(sample.file)…"
        defer { cuttingMore = false; notice = nil }
        struct Added: Decodable { let added: [String] }
        do {
            let result: Added = try await api.post("/api/samples/more",
                                                   json: ["song": sample.songSlug, "action": "like", "file": sample.file])
            await refresh()
            sampleSelection = Set(result.added.map { "\(sample.songSlug)/\($0)" })
            if result.added.isEmpty { alert = "No more samples like that one in this song." }
        } catch {
            alert = error.localizedDescription
        }
    }

    // MARK: Digitakt

    var digitaktSamples: [DigitaktSample] = []
    var picked = Set<String>() { didSet { builtPack = nil } }
    var device: DeviceStatus?
    var builtPack: Pack?
    var packBusy = false
    var packResult: String?
    var showPackInspector = true

    var pickedSamples: [DigitaktSample] { digitaktSamples.filter { picked.contains($0.id) } }

    func loadDigitakt() async {
        guard let api else { return }
        do {
            digitaktSamples = try await api.get("/api/digitakt/samples", as: DigitaktSampleList.self).samples
            let known = Set(digitaktSamples.map(\.id))
            if !picked.isSubset(of: known) { picked.formIntersection(known) }
        } catch {
            alert = "Couldn't load samples for the Digitakt: \(error.localizedDescription)"
        }
        await checkDevice()
    }

    func checkDevice() async {
        guard let api else { return }
        device = try? await api.get("/api/digitakt/status", as: DeviceStatus.self)
    }

    func buildPack(name: String, model: String) async {
        guard let api, !picked.isEmpty, !packBusy else { return }
        packBusy = true
        packResult = nil
        defer { packBusy = false }
        let items = pickedSamples.map { ["song": $0.songSlug, "file": $0.file] }
        do {
            let pack: Pack = try await api.post("/api/digitakt/pack", json: ["name": name, "model": model, "items": items])
            builtPack = pack
            let loops = pack.samples.filter(\.loop).count
            packResult = "Built \(pack.samples.count) samples (\(loops) loops) for \(pack.model)."
        } catch {
            packResult = error.localizedDescription
        }
    }

    func sendPack() async {
        guard let api, let pack = builtPack, !packBusy else { return }
        packBusy = true
        defer { packBusy = false }
        do {
            let sent: SendResult = try await api.post("/api/digitakt/send", json: ["pack": pack.name])
            packResult = "Sent \(sent.uploaded) samples to +Drive\(sent.dest)."
        } catch {
            packResult = error.localizedDescription
        }
    }

    func revealPack() {
        guard let pack = builtPack, let dataRoot else { return }
        reveal([dataRoot.appendingPathComponent("exports/\(pack.zip)")])
    }
}
