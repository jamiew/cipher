import SwiftUI

// MARK: - Job state, as the web job page reads it

/// Where one pipeline step stands.
enum JobStepState {
    case done, current, failed, canceled, pending
}

struct JobStep: Identifiable {
    let key: String
    let label: String
    let state: JobStepState

    var id: String { key }
}

extension Job {
    var isFailed: Bool { status == "error" || status == "interrupted" }
    var isCanceled: Bool { status == "canceled" }
    var endedDate: Date? { ended.map { Date(timeIntervalSince1970: $0) } }

    /// The toolbar subtitle, like serve.py's JOB_SUBTITLES.
    var subtitle: String {
        switch status {
        case "queued", "running": "Analyzing…"
        case "done": "Finished"
        case "canceled": "Canceled"
        case "error", "interrupted": "Failed"
        default: ""
        }
    }

    /// The step labels from the server, as (key, label) pairs.
    var stageList: [(key: String, label: String)] {
        (stages ?? []).compactMap { pair -> (key: String, label: String)? in
            pair.count == 2 ? (key: pair[0], label: pair[1]) : nil
        }
    }

    /// "Cut samples" while that step runs.
    var stageLabel: String? {
        stageList.first { $0.key == stage }?.label
    }

    /// A short status for the sidebar; nil once the job finished, where the date reads better.
    var statusLine: String? {
        switch status {
        case "queued": "Waiting to start…"
        case "running": stageLabel.map { "\($0)…" } ?? "Starting…"
        case "canceled": "Canceled"
        case "error", "interrupted": "Failed"
        default: nil
        }
    }

    /// Each step with its state. A failed or canceled job keeps the step it stopped on.
    var steps: [JobStep] {
        let order = stageList
        var at = status == "done" ? order.count : (order.firstIndex { $0.key == stage } ?? -1)
        if at < 0, isFailed || isCanceled { at = 0 }  // stopped before the first step reported in
        return order.enumerated().map { index, step in
            let state: JobStepState =
                if index < at { .done }
                else if index > at { .pending }
                else if isActive { .current }
                else if isFailed { .failed }
                else if isCanceled { .canceled }
                else { .pending }
            return JobStep(key: step.key, label: step.label, state: state)
        }
    }

    var progressPercent: Double {
        status == "done" ? 100 : min(max(progress ?? 0, 0), 100)
    }
}

extension AppModel {
    /// POST /api/jobs/<id>/cancel; the server stops the runner and marks the job canceled.
    func cancelJob(_ id: String) async {
        guard let api else { return }
        struct Canceled: Decodable { let status: String? }
        do {
            _ = try await api.post("/api/jobs/\(id)/cancel", json: [:], as: Canceled.self)
        } catch {
            alert = "Couldn't stop the analysis: \(error.localizedDescription)"
        }
        await refreshJobs()
    }

    /// Queue the same link or file again with the same profile, then show the new job.
    func retryJob(_ job: Job) async {
        guard let source = job.retrySrc, !source.isEmpty else { return }
        do {
            try await analyze(url: source, profile: job.profile ?? "standard")
        } catch {
            alert = error.localizedDescription
        }
    }
}

// MARK: - Job page

struct JobView: View {
    let id: String

    var body: some View {
        // a fresh page per job, so the log and step timings don't carry over
        JobPage(id: id).id(id)
    }
}

private struct JobPage: View {
    @Environment(AppModel.self) private var model
    let id: String

    @State private var log = ""
    @State private var showLog = false
    @State private var confirmCancel = false
    @State private var canceling = false
    @State private var retrying = false
    /// Saw the job running, so finishing opens its report.
    @State private var watching = false
    /// When each step was first seen, for its timing.
    @State private var seen: [String: Date] = [:]

    private var job: Job? { model.jobs.first { $0.id == id } }

    var body: some View {
        if let job {
            form(job)
        } else {
            ContentUnavailableView("No Such Job", systemImage: "questionmark.circle")
        }
    }

    private func form(_ job: Job) -> some View {
        Form {
            Section {
                VStack(alignment: .leading, spacing: 8) {
                    JobProgressBar(job: job)
                    HStack(alignment: .firstTextBaseline) {
                        Text(message(job))
                            .foregroundStyle(job.isFailed ? Color.red : Color.secondary)
                        Spacer()
                        TimelineView(.periodic(from: .now, by: 1)) { context in
                            Text(Self.mss(elapsed(job, now: context.date)))
                                .monospacedDigit()
                                .foregroundStyle(.secondary)
                        }
                    }
                    .font(.callout)
                }
                .padding(.vertical, 4)
                if job.isFailed {
                    Text(job.error ?? "The analysis stopped before it finished.")
                        .font(.callout)
                        .foregroundStyle(.red)
                        .textSelection(.enabled)
                }
                HStack {
                    Label(job.url, systemImage: job.isUrl == true ? "link" : "waveform")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .textSelection(.enabled)
                        .help(job.url)
                    Spacer()
                    actions(job)
                }
            }

            Section("Steps") {
                ForEach(Array(job.steps.enumerated()), id: \.element.id) { index, step in
                    HStack(spacing: 10) {
                        stepIcon(step.state).frame(width: 18)
                        Text(step.label)
                            .foregroundStyle(step.state == .pending ? Color.secondary : Color.primary)
                        Spacer()
                        stepTime(step, index: index, in: job)
                    }
                    .accessibilityElement(children: .combine)
                }
            }

            Section {
                DisclosureGroup(isExpanded: $showLog) {
                    ScrollViewReader { proxy in
                        ScrollView {
                            Text(log.isEmpty ? "The log is empty." : log)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(8)
                            Color.clear.frame(height: 1).id("end")
                        }
                        .frame(height: 280)
                        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 6))
                        .onAppear { proxy.scrollTo("end", anchor: .bottom) }
                        .onChange(of: log) { proxy.scrollTo("end", anchor: .bottom) }
                    }
                } label: {
                    Text(showLog ? "Hide Log" : "Show Log")
                }
            }
        }
        .formStyle(.grouped)
        .confirmationDialog("Stop analyzing “\(model.jobTitle(job))”?", isPresented: $confirmCancel) {
            Button("Stop", role: .destructive) {
                Task {
                    canceling = true
                    await model.cancelJob(id)
                    canceling = false
                }
            }
            Button("Keep Going", role: .cancel) {}
        } message: {
            Text("The steps that already finished are kept.")
        }
        .onChange(of: job.stage, initial: true) {
            if let stage = job.stage, seen[stage] == nil { seen[stage] = .now }
        }
        .onChange(of: model.expandLogForJob, initial: true) {
            if model.expandLogForJob == id {
                showLog = true
                model.expandLogForJob = nil
            }
        }
        .task(id: job.status) { await statusChanged() }
        .task { await followLog() }
    }

    // MARK: Actions

    @ViewBuilder private func actions(_ job: Job) -> some View {
        if job.isActive {
            Button(canceling ? "Canceling…" : "Cancel") { confirmCancel = true }
                .disabled(canceling)
        } else if job.isFailed || job.isCanceled {
            if job.retrySrc?.isEmpty == false {
                Button("Try Again") {
                    Task {
                        retrying = true
                        await model.retryJob(job)
                        retrying = false
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(retrying)
            }
        } else if let slug = job.slug, job.reportUrl != nil {
            Button("Open Report") { model.navigate(to: .song(slug)) }
                .buttonStyle(.borderedProminent)
        }
    }

    /// Opens the log on failure, and the report when a job this page watched finishes.
    private func statusChanged() async {
        guard let job else { return }
        if job.isActive { watching = true }
        if job.isFailed { showLog = true }
        guard job.status == "done", watching, let slug = job.slug, job.reportUrl != nil else { return }
        try? await Task.sleep(for: .seconds(1.4))
        // the library reloads when a job finishes; wait for the song to show up in it
        var tries = 0
        while model.song(slug)?.reportUrl == nil, tries < 20, !Task.isCancelled {
            try? await Task.sleep(for: .milliseconds(250))
            tries += 1
        }
        guard !Task.isCancelled, model.route == .job(id), model.song(slug)?.reportUrl != nil else { return }
        model.navigate(to: .song(slug))
    }

    /// Reads the log tail while the job runs, and once more after it stops.
    private func followLog() async {
        while !Task.isCancelled {
            let active = job?.isActive ?? false
            if let text = try? await model.api?.text("/api/jobs/\(id)/log?n=400") { log = text }
            if !active { break }
            try? await Task.sleep(for: .seconds(1.5))
        }
    }

    // MARK: Pieces

    private func message(_ job: Job) -> String {
        switch job.status {
        case "done": watching ? "Finished. Opening the report…" : "Finished"
        case "canceled": "Canceled"
        case "error", "interrupted": "The analysis stopped with an error."
        case "queued": "Waiting to start…"
        default: job.progressPercent > 0 ? "\(Int(job.progressPercent))%" : "Starting…"
        }
    }

    private func elapsed(_ job: Job, now: Date) -> TimeInterval {
        guard let started = job.startedDate else { return 0 }
        return max(0, (job.endedDate ?? now).timeIntervalSince(started))
    }

    @ViewBuilder private func stepIcon(_ state: JobStepState) -> some View {
        switch state {
        case .done:
            Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
                .accessibilityLabel("Done")
        case .current:
            ProgressView().controlSize(.small)
                .accessibilityLabel("In progress")
        case .failed:
            Image(systemName: "xmark.circle.fill").foregroundStyle(.red)
                .accessibilityLabel("Failed")
        case .canceled:
            Image(systemName: "stop.circle.fill").foregroundStyle(.secondary)
                .accessibilityLabel("Canceled")
        case .pending:
            Image(systemName: "circle").foregroundStyle(.tertiary)
                .accessibilityLabel("Not started")
        }
    }

    /// How long a finished step took, or how long the current one has run so far.
    @ViewBuilder private func stepTime(_ step: JobStep, index: Int, in job: Job) -> some View {
        if let start = seen[step.key] {
            switch step.state {
            case .done:
                let order = job.steps
                let next = index + 1 < order.count ? seen[order[index + 1].key] : nil
                if let end = next ?? job.endedDate {
                    Text(Self.mss(end.timeIntervalSince(start))).monospacedDigit().foregroundStyle(.secondary)
                }
            case .current:
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    Text(Self.mss(context.date.timeIntervalSince(start))).monospacedDigit().foregroundStyle(.secondary)
                }
            default:
                EmptyView()
            }
        }
    }

    static func mss(_ seconds: TimeInterval) -> String {
        let s = max(0, Int(seconds))
        return String(format: "%d:%02d", s / 60, s % 60)
    }
}

// MARK: - Progress bar

fileprivate func rgb(_ hex: UInt32) -> Color {
    Color(red: Double((hex >> 16) & 0xff) / 255, green: Double((hex >> 8) & 0xff) / 255, blue: Double(hex & 0xff) / 255)
}

/// The web job page's bar: the rainbow fills in as the job runs, red on failure, gray
/// when canceled, and a soft sweep while it waits for a first percentage.
struct JobProgressBar: View {
    let job: Job

    private static let rainbow: [Color] = ([0xff8fab, 0xffb86b, 0xffe27a, 0x8fe3a1, 0x7cc8ff, 0xa99bff] as [UInt32]).map(rgb)

    private var fill: AnyShapeStyle {
        if job.isFailed { return AnyShapeStyle(Color.red) }
        if job.isCanceled { return AnyShapeStyle(Color.secondary) }
        return AnyShapeStyle(LinearGradient(colors: Self.rainbow, startPoint: .leading, endPoint: .trailing))
    }

    var body: some View {
        let percent = job.progressPercent
        GeometryReader { geo in
            let width = geo.size.width
            ZStack(alignment: .leading) {
                Capsule().fill(.quaternary)
                if job.isActive && percent == 0 {
                    TimelineView(.animation) { context in
                        let t = context.date.timeIntervalSinceReferenceDate.truncatingRemainder(dividingBy: 1.3) / 1.3
                        Capsule()
                            .fill(fill)
                            .frame(width: width * 0.3)
                            .offset(x: (t * 1.3 - 0.3) * width)
                    }
                } else {
                    // the gradient spans the whole track, so colors appear as the bar grows
                    Capsule()
                        .fill(fill)
                        .mask(alignment: .leading) {
                            Capsule().frame(width: percent > 0 ? max(width * percent / 100, 8) : 0)
                        }
                }
            }
            .clipShape(Capsule())
        }
        .frame(height: 8)
        .animation(.easeOut(duration: 0.4), value: percent)
        .accessibilityElement()
        .accessibilityLabel("Progress")
        .accessibilityValue("\(Int(percent)) percent")
    }
}
