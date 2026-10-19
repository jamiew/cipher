import AppKit
import SwiftUI

/// What the detail area shows while the server starts: a brief spinner on normal
/// launches, and the setup screen while uv installs Python and the libraries.
struct StartupView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let server = model.server
        TimelineView(.periodic(from: .now, by: 1)) { context in
            if showsSetup(server, now: context.date) {
                SetupView(server: server, now: context.date)
            } else {
                ProgressView("Starting Cipher…")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
    }

    /// The first launch shows setup throughout. An update that changes the libraries
    /// shows it only if installing takes more than a moment.
    private func showsSetup(_ server: Server, now: Date) -> Bool {
        switch server.step {
        case .installing:
            server.firstRun || now.timeIntervalSince(server.stepStarted) > 2
        case .starting:
            server.firstRun
        case .idle, .checking, .running:
            false
        }
    }
}

struct SetupView: View {
    let server: Server
    let now: Date

    private var title: String {
        server.firstRun ? "Setting Up Cipher" : "Updating Cipher"
    }

    private var explanation: String {
        if server.firstRun {
            return "Cipher is downloading Python and the audio models it uses for analysis. This happens once and needs about 2 GB, so it can take a few minutes. Later launches take a few seconds."
        }
        return "Cipher is installing updated audio libraries. This happens once after an update."
    }

    private var status: String {
        if !server.lastLine.isEmpty { return server.lastLine }
        return server.step == .starting ? "Starting the server…" : "Installing…"
    }

    private var elapsed: String {
        let seconds = max(0, now.timeIntervalSince(server.stepStarted))
        return Duration.seconds(seconds).formatted(.time(pattern: .minuteSecond))
    }

    var body: some View {
        VStack(spacing: 16) {
            Image(nsImage: NSApp.applicationIconImage)
                .resizable()
                .frame(width: 96, height: 96)
                .accessibilityHidden(true)
            Text(title)
                .font(.title)
                .bold()
            Text(explanation)
                .multilineTextAlignment(.center)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            VStack(alignment: .leading, spacing: 6) {
                ProgressView()
                    .progressViewStyle(.linear)
                HStack {
                    Text(status)
                        .lineLimit(1)
                        .truncationMode(.middle)
                    Spacer()
                    Text(elapsed)
                        .monospacedDigit()
                }
                .font(.caption)
                .foregroundStyle(.secondary)
            }
            Button("Show Log") { NSWorkspace.shared.open(server.logURL) }
        }
        .frame(maxWidth: 440)
        .padding(40)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// Startup failed: the reason, the end of the log, and ways to retry or report it.
struct StartupFailedView: View {
    @Environment(AppModel.self) private var model
    let message: String

    /// Server errors put the log tail after a blank line; show it apart, in a fixed-width font.
    private var parts: (summary: String, log: String) {
        guard let range = message.range(of: "\n\n") else { return (message, "") }
        return (String(message[..<range.lowerBound]), String(message[range.upperBound...]))
    }

    var body: some View {
        ContentUnavailableView {
            Label("Cipher Couldn't Start", systemImage: "exclamationmark.triangle")
        } description: {
            VStack(spacing: 12) {
                Text(parts.summary)
                    .textSelection(.enabled)
                if !parts.log.isEmpty {
                    ScrollView {
                        Text(parts.log)
                            .font(.caption.monospaced())
                            .multilineTextAlignment(.leading)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .textSelection(.enabled)
                            .padding(8)
                    }
                    .defaultScrollAnchor(.bottom)
                    .frame(maxWidth: 560, maxHeight: 180)
                    .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 6))
                }
            }
        } actions: {
            HStack {
                Button("Show Log") { NSWorkspace.shared.open(model.server.logURL) }
                Button("Copy Error") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(message, forType: .string)
                }
                Button("Try Again") { Task { await model.start() } }
                    .buttonStyle(.borderedProminent)
                    .keyboardShortcut(.defaultAction)
            }
        }
    }
}
