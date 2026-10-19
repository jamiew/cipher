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

@main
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
    }
}

/// Every toolbar action also lives in the menu bar, with the usual Mac shortcuts.
struct CipherCommands: Commands {
    let model: AppModel

    private var ready: Bool { model.phase == .ready }

    var body: some Commands {
        SidebarCommands()
        ToolbarCommands()
        InspectorCommands()

        CommandGroup(replacing: .newItem) {
            Button("Analyze Song…") { model.showAnalyzeSheet() }
                .keyboardShortcut("n")
                .disabled(!ready)
            Button("Analyze Audio File…") { model.showAnalyzeSheet(withFile: true) }
                .keyboardShortcut("o")
                .disabled(!ready)
        }

        CommandGroup(after: .pasteboard) {
            Divider()
            Button("Find…") { model.searchFocusRequest += 1 }
                .keyboardShortcut("f")
        }

        CommandGroup(before: .sidebar) {
            Button("Refresh") { Task { await model.refresh() } }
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
