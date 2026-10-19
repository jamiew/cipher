import SwiftUI

struct ContentView: View {
    @Environment(AppModel.self) private var model
    @FocusState private var searchFocused: Bool
    @State private var dropTargeted = false

    var body: some View {
        @Bindable var model = model
        NavigationSplitView {
            Sidebar()
                .navigationSplitViewColumnWidth(min: 180, ideal: 210, max: 300)
        } detail: {
            Detail()
        }
        .navigationTitle(model.title)
        .navigationSubtitle(model.subtitle)
        .searchable(text: $model.search, placement: .toolbar, prompt: model.searchPrompt)
        .searchFocused($searchFocused)
        .toolbar {
            ToolbarItem(placement: .navigation) {
                ControlGroup {
                    Button("Back", systemImage: "chevron.backward") { model.goBack() }
                        .disabled(!model.canGoBack)
                        .help("Show the previous view")
                    Button("Forward", systemImage: "chevron.forward") { model.goForward() }
                        .disabled(!model.canGoForward)
                        .help("Show the next view")
                }
                .controlGroupStyle(.navigation)
            }
            ToolbarItem(placement: .primaryAction) {
                Button("Analyze", systemImage: "plus") { model.showAnalyzeSheet() }
                    .buttonStyle(.glassProminent)
                    .help("Analyze a song from YouTube or an audio file")
                    .disabled(model.phase != .ready)
            }
        }
        .sheet(isPresented: $model.showAnalyze) {
            AnalyzeSheet(startWithFile: model.analyzeStartsWithFile)
        }
        .alert("Cipher", isPresented: Binding(get: { model.alert != nil }, set: { if !$0 { model.alert = nil } })) {
            Button("OK") { model.alert = nil }
        } message: {
            Text(model.alert ?? "")
        }
        .dropDestination(for: URL.self) { urls, _ in
            model.phase == .ready && model.analyzeDropped(urls)
        } isTargeted: { dropTargeted = $0 }
        .overlay {
            if dropTargeted {
                RoundedRectangle(cornerRadius: 10)
                    .strokeBorder(Color.accentColor, lineWidth: 3)
                    .padding(4)
                    .allowsHitTesting(false)
            }
        }
        .onChange(of: model.searchFocusRequest) { searchFocused = true }
    }
}

// MARK: - Sidebar

struct Sidebar: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        @Bindable var model = model
        List(selection: $model.sidebarSelection) {
            Section {
                ForEach(Area.allCases) { area in
                    Label(area.title, systemImage: area.symbol)
                        .badge(badge(for: area))
                        .tag(Route.area(area))
                }
            }
            if !model.activity.isEmpty {
                Section("Activity") {
                    ForEach(model.activity) { job in
                        JobRow(job: job).tag(Route.job(job.id))
                    }
                }
            }
        }
        .listStyle(.sidebar)
    }

    private func badge(for area: Area) -> Int {
        switch area {
        case .library: model.songs.count
        case .samples: model.samples.count
        case .digitakt: model.picked.count
        }
    }
}

struct JobRow: View {
    @Environment(AppModel.self) private var model
    let job: Job

    var body: some View {
        HStack(spacing: 8) {
            icon.frame(width: 16)
            VStack(alignment: .leading, spacing: 3) {
                Text(model.jobTitle(job)).lineLimit(1)
                if job.isActive {
                    ProgressView(value: min(max(job.progress ?? 0, 0), 100), total: 100)
                        .controlSize(.small)
                        .progressViewStyle(.linear)
                    Text((job.message ?? job.stage ?? job.status).capitalizedFirst)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                } else if let started = job.startedDate {
                    Text(started, format: .relative(presentation: .named))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(.vertical, 2)
        .help(job.url)
    }

    @ViewBuilder private var icon: some View {
        switch job.status {
        case "queued", "running": ProgressView().controlSize(.mini)
        case "done": Image(systemName: "checkmark.circle").foregroundStyle(.secondary)
        default: Image(systemName: "exclamationmark.triangle").foregroundStyle(.orange)
        }
    }
}

extension String {
    var capitalizedFirst: String { prefix(1).uppercased() + dropFirst() }
}

// MARK: - Detail

struct Detail: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        switch model.phase {
        case .starting:
            ProgressView("Starting Cipher…")
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        case let .failed(message):
            ContentUnavailableView {
                Label("Cipher Couldn't Start", systemImage: "exclamationmark.triangle")
            } description: {
                Text(message).textSelection(.enabled)
            } actions: {
                Button("Try Again") { Task { await model.start() } }
                Button("Show Log") { NSWorkspace.shared.open(model.server.logURL) }
            }
        case .ready:
            switch model.route {
            case .area(.library): LibraryView()
            case .area(.samples): SamplesView()
            case .area(.digitakt): DigitaktView()
            case let .song(slug): ReportView(slug: slug)
            case let .job(id): JobView(id: id)
            }
        }
    }
}
