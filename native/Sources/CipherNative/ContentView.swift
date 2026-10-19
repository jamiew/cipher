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
    @State private var cancelTarget: Job?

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
                        JobRow(job: job)
                            .tag(Route.job(job.id))
                            .contextMenu { menu(for: job) }
                    }
                }
            }
        }
        .listStyle(.sidebar)
        .confirmationDialog("Stop analyzing “\(cancelTarget.map(model.jobTitle) ?? "")”?",
                            isPresented: Binding(get: { cancelTarget != nil }, set: { if !$0 { cancelTarget = nil } }),
                            presenting: cancelTarget) { job in
            Button("Stop", role: .destructive) { Task { await model.cancelJob(job.id) } }
            Button("Keep Going", role: .cancel) {}
        } message: { _ in
            Text("The steps that already finished are kept.")
        }
    }

    @ViewBuilder private func menu(for job: Job) -> some View {
        if job.isActive {
            Button("Cancel") { cancelTarget = job }
        }
        if (job.isFailed || job.isCanceled) && job.retrySrc?.isEmpty == false {
            Button("Try Again") { Task { await model.retryJob(job) } }
        }
        if let slug = job.slug, job.reportUrl != nil {
            Button("Open Report") { model.navigate(to: .song(slug)) }
        }
        Button("Show Log") {
            model.expandLogForJob = job.id
            model.navigate(to: .job(job.id))
        }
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
            icon.frame(width: 16, height: 16)
            VStack(alignment: .leading, spacing: 1) {
                Text(model.jobTitle(job)).lineLimit(1)
                Group {
                    if let line = job.statusLine {
                        Text(line)
                    } else if let date = job.endedDate ?? job.startedDate {
                        Text(date, format: .relative(presentation: .named))
                    }
                }
                .font(.caption)
                .foregroundStyle(job.isFailed ? Color.red : Color.secondary)
                .lineLimit(1)
            }
        }
        .padding(.vertical, 2)
        .help(job.url)
    }

    @ViewBuilder private var icon: some View {
        if job.status == "running", job.progressPercent > 0 {
            ProgressView(value: job.progressPercent, total: 100)
                .progressViewStyle(.circular)
                .controlSize(.mini)
                .accessibilityLabel("\(Int(job.progressPercent)) percent")
        } else if job.isActive {
            ProgressView().controlSize(.mini)
        } else if job.isFailed {
            Image(systemName: "exclamationmark.circle.fill").foregroundStyle(.red)
                .accessibilityLabel("Failed")
        } else if job.isCanceled {
            Image(systemName: "stop.circle").foregroundStyle(.secondary)
                .accessibilityLabel("Canceled")
        } else {
            Image(systemName: "checkmark.circle").foregroundStyle(.secondary)
                .accessibilityLabel("Finished")
        }
    }
}

// MARK: - Detail

struct Detail: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        switch model.phase {
        case .starting:
            StartupView()
        case let .failed(message):
            StartupFailedView(message: message)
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
