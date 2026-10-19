import AppKit
import SwiftUI

/// Cipher Native > Settings (⌘,).
struct SettingsView: View {
    var body: some View {
        TabView {
            Tab("General", systemImage: "gearshape") {
                GeneralSettings()
            }
        }
        .frame(width: 500)
    }
}

struct GeneralSettings: View {
    @Environment(AppModel.self) private var model
    /// The same key AnalyzeSheet uses, so the sheet and drops start from this profile.
    @AppStorage("profile") private var profile = "standard"

    private var folder: URL { model.dataRoot ?? model.server.dataHome }

    var body: some View {
        Form {
            Section {
                LabeledContent("Library folder") {
                    HStack {
                        Text((folder.path as NSString).abbreviatingWithTildeInPath)
                            .lineLimit(1)
                            .truncationMode(.middle)
                            .textSelection(.enabled)
                            .help(folder.path)
                        Button("Show in Finder") { NSWorkspace.shared.open(folder) }
                    }
                }
            } footer: {
                Text("Your songs, samples and packs live here. The Cipher app uses the same folder. To use another one, open Cipher Native with CIPHER_HOME set.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            Section {
                Picker("Analysis profile", selection: $profile) {
                    Text("Quick").tag("quick")
                    Text("Standard").tag("standard")
                    Text("Full").tag("full")
                }
            } footer: {
                Text("Used for new analyses, links from the clipboard and files dropped on the window. The Analyze sheet remembers the last profile you picked there. Analyses keep running if you quit and show up again when you reopen Cipher Native.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .scrollDisabled(true)
        .fixedSize(horizontal: false, vertical: true)
    }
}
