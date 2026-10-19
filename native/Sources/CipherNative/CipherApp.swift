import AppKit
import SwiftUI

final class AppDelegate: NSObject, NSApplicationDelegate {
    var model: AppModel?

    func applicationDidFinishLaunching(_ notification: Notification) {
        // a bare SwiftPM binary starts as a background process; make it a regular app
        NSApp.setActivationPolicy(.regular)
        NSApp.activate()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ notification: Notification) {
        MainActor.assumeIsolated { model?.stop() }
    }
}

/// `Cipher Native --smoke` (used by CI) checks the server headlessly; anything else opens the app.
@main
enum CipherMain {
    @MainActor static func main() {
        if CommandLine.arguments.contains("--smoke") {
            Smoke.run()
        }
        CipherApp.main()
    }
}

struct CipherApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @State private var model = AppModel()

    var body: some Scene {
        Window("Cipher", id: "main") {
            ContentView()
                .environment(model)
                .frame(minWidth: 760, minHeight: 480)
                .task {
                    delegate.model = model
                    await model.start()
                }
        }
        .defaultSize(width: 1180, height: 760)
        .commands { CipherCommands(model: model) }

        Settings {
            SettingsView()
                .environment(model)
        }
    }
}

/// Every toolbar action also lives in the menu bar, with the usual Mac shortcuts.
struct CipherCommands: Commands {
    let model: AppModel

    private var ready: Bool { model.phase == .ready }

    var body: some Commands {
        // grouped: older SDKs' CommandsBuilder takes at most 10 items
        Group {
            SidebarCommands()
            ToolbarCommands()
            InspectorCommands()
        }

        CommandGroup(replacing: .appInfo) {
            Button("About Cipher Native") { Self.showAbout() }
        }

        CommandGroup(replacing: .newItem) {
            Button("Analyze Song…") { model.showAnalyzeSheet() }
                .keyboardShortcut("n")
                .disabled(!ready)
            Button("Analyze File…") { model.showAnalyzeSheet(withFile: true) }
                .keyboardShortcut("o")
                .disabled(!ready)
            Button("Analyze Link from Clipboard") { model.analyzeClipboard() }
                .keyboardShortcut("v", modifiers: [.command, .shift])
                .disabled(!ready)
            Divider()
            Button("Show Library in Finder") { model.showLibraryInFinder() }
                .keyboardShortcut("f", modifiers: [.command, .shift])
        }

        CommandGroup(after: .pasteboard) {
            Divider()
            Button("Find…") { model.searchFocusRequest += 1 }
                .keyboardShortcut("f")
        }

        CommandGroup(before: .sidebar) {
            Button("Reload") { Task { await model.refresh() } }
                .keyboardShortcut("r")
                .disabled(!ready)
            Divider()
        }

        CommandMenu("Go") {
            Button("Back") { model.goBack() }
                .keyboardShortcut("[")
                .disabled(!model.canGoBack)
            Button("Forward") { model.goForward() }
                .keyboardShortcut("]")
                .disabled(!model.canGoForward)
            Divider()
            ForEach(Array(Area.allCases.enumerated()), id: \.element) { index, area in
                Button(area.title) { model.navigate(to: .area(area)) }
                    .keyboardShortcut(KeyEquivalent(Character("\(index + 1)")))
            }
        }

        CommandMenu("Sample") {
            let selected = model.area == .samples ? model.selectedSamples : []
            Button(model.playingID == nil ? "Play" : "Stop") { model.playSelection() }
                .disabled(selected.isEmpty && model.playingID == nil)
            Button("More Like This") {
                if let sample = selected.first { Task { await model.moreLike(sample) } }
            }
            .disabled(selected.count != 1 || model.cuttingMore)
            Divider()
            Button("Show in Finder") {
                model.reveal(selected.compactMap { model.fileURL(for: $0.songSlug, file: $0.file) })
            }
            .keyboardShortcut("r", modifiers: [.command, .shift])
            .disabled(selected.isEmpty)
            Button("Copy Path") {
                model.copyPaths(selected.compactMap { model.fileURL(for: $0.songSlug, file: $0.file) })
            }
            .keyboardShortcut("c", modifiers: [.command, .option])
            .disabled(selected.isEmpty)
        }

        CommandMenu("Pack") {
            Button("Build Pack") { Task { await model.buildPack(name: PackSettings.name, model: PackSettings.model) } }
                .keyboardShortcut("b")
                .disabled(model.area != .digitakt || model.picked.isEmpty || model.packBusy)
            Button("Send to Digitakt") { Task { await model.sendPack() } }
                .disabled(model.area != .digitakt || model.builtPack == nil || model.device?.device == nil || model.packBusy)
        }

        // there's no help book, so the Help menu points at the project page instead
        CommandGroup(replacing: .help) {
            Link("Cipher on GitHub", destination: URL(string: "https://github.com/jamiew/cipher")!)
        }
    }

    /// The standard About panel with the app icon, version and copyright. The empty build
    /// version keeps AppKit from adding "(0.1.1)" after the version.
    static func showAbout() {
        let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "dev"
        NSApp.orderFrontStandardAboutPanel(options: [
            .applicationName: "Cipher Native",
            .applicationIcon: NSApp.applicationIconImage as Any,
            .applicationVersion: version,
            .version: "",
            NSApplication.AboutPanelOptionKey(rawValue: "Copyright"): "© 2026 Jamie Wilkinson",
        ])
        NSApp.activate()
    }
}

extension AppModel {
    /// File > Analyze Link from Clipboard: queue the copied link with the default profile.
    func analyzeClipboard() {
        let text = (NSPasteboard.general.string(forType: .string) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard let link = URL(string: text), let scheme = link.scheme?.lowercased(), ["http", "https"].contains(scheme) else {
            alert = "No YouTube link on the clipboard."
            return
        }
        let profile = UserDefaults.standard.string(forKey: "profile") ?? "standard"
        Task {
            do { try await analyze(url: text, profile: profile) } catch { alert = error.localizedDescription }
        }
    }

    func showLibraryInFinder() {
        NSWorkspace.shared.open(dataRoot ?? server.dataHome)
    }
}

/// `Cipher Native --smoke`: start the server (installing Python first if needed) with no
/// window, check /api/library answers, print the result and quit. CI runs this on the built app.
@MainActor
enum Smoke {
    static func run() -> Never {
        setvbuf(stdout, nil, _IOLBF, 0)
        let server = Server()
        print("smoke: data in \(server.dataHome.path), log in \(server.logURL.path)")
        Task {
            var status: Int32 = 1
            do {
                let runtime = try Server.runtime()
                print("smoke: runtime \(runtime)")
                let base = try await server.start()
                let library = try await API(base: base).get("/api/library", as: Library.self)
                print("smoke: ok, \(library.songs.count) songs in \(library.root)")
                status = 0
            } catch {
                print("smoke: failed: \(error.localizedDescription)")
            }
            server.stop()
            exit(status)
        }
        dispatchMain()
    }
}

/// Pack name and model persist in UserDefaults so the menu and the inspector share them.
enum PackSettings {
    static var name: String {
        UserDefaults.standard.string(forKey: "packName") ?? defaultName
    }

    static var model: String {
        UserDefaults.standard.string(forKey: "packModel") ?? "digitakt2"
    }

    static var defaultName: String {
        "Cipher " + Date.now.formatted(.iso8601.year().month().day())
    }
}
