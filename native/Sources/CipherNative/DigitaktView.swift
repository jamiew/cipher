import AppKit
import SwiftUI

struct DigitaktView: View {
    @Environment(AppModel.self) private var model
    @AppStorage("packName") private var packName = PackSettings.defaultName
    @AppStorage("packModel") private var packModel = "digitakt2"

    private struct Group: Identifiable {
        let id: String
        let title: String
        let samples: [DigitaktSample]
    }

    private var groups: [Group] {
        let query = model.search.trimmingCharacters(in: .whitespaces)
        let shown = query.isEmpty ? model.digitaktSamples : model.digitaktSamples.filter {
            [$0.songTitle, $0.label, $0.stem ?? ""].contains { $0.localizedCaseInsensitiveContains(query) }
        }
        let bySong = Dictionary(grouping: shown, by: \.songSlug)
        return bySong.map { Group(id: $0.key, title: model.song($0.key)?.title ?? $0.value[0].songTitle, samples: $0.value) }
            .sorted { $0.title.localizedStandardCompare($1.title) == .orderedAscending }
    }

    var body: some View {
        @Bindable var model = model
        let groups = groups
        List {
            ForEach(groups) { group in
                Section {
                    ForEach(group.samples) { sample in
                        row(sample)
                    }
                } header: {
                    HStack {
                        Text(group.title)
                        Spacer()
                        Button(group.samples.allSatisfy { model.picked.contains($0.id) } ? "Deselect All" : "Select All") {
                            let ids = Set(group.samples.map(\.id))
                            if ids.isSubset(of: model.picked) { model.picked.subtract(ids) } else { model.picked.formUnion(ids) }
                        }
                        .buttonStyle(.link)
                        .font(.caption)
                    }
                }
            }
        }
        .overlay {
            if model.digitaktSamples.isEmpty {
                ContentUnavailableView("No Samples", systemImage: "shippingbox",
                                       description: Text("Analyze a song to get samples you can pack for the Digitakt."))
            } else if groups.isEmpty {
                ContentUnavailableView.search(text: model.search)
            }
        }
        .inspector(isPresented: $model.showPackInspector) {
            PackInspector(packName: $packName, packModel: $packModel)
                .inspectorColumnWidth(min: 250, ideal: 290, max: 380)
        }
        .toolbar {
            ToolbarItem {
                Button("Build Pack", systemImage: "hammer") {
                    Task { await model.buildPack(name: packName, model: packModel) }
                }
                .help("Render the picked samples for the Digitakt (⌘B)")
                .disabled(model.picked.isEmpty || model.packBusy)
            }
            ToolbarItem {
                Button("Inspector", systemImage: "sidebar.trailing") { model.showPackInspector.toggle() }
                    .help("Show or hide the pack settings")
            }
        }
        .onChange(of: packName) { model.builtPack = nil }
        .onChange(of: packModel) { model.builtPack = nil }
        .task {
            await model.loadDigitakt()
            // the device can be plugged in at any time; elektroid-cli is cheap to ask
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(5))
                await model.checkDevice()
            }
        }
        .onDisappear { model.stopPlaying() }
    }

    private func row(_ sample: DigitaktSample) -> some View {
        Toggle(isOn: Binding(
            get: { model.picked.contains(sample.id) },
            set: { on in if on { model.picked.insert(sample.id) } else { model.picked.remove(sample.id) } }
        )) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text(sample.label)
                    Text([sample.stem?.capitalized, sample.durSec.map { String(format: "%.2f s", $0) }]
                        .compactMap { $0 }.joined(separator: " · "))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if sample.loop {
                    Text("Loop")
                        .font(.caption2.weight(.medium))
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(.quaternary, in: Capsule())
                }
                Button(model.playingID == sample.id ? "Stop" : "Play",
                       systemImage: model.playingID == sample.id ? "stop.fill" : "play.fill") {
                    model.togglePlay(id: sample.id, audioUrl: sample.audioUrl)
                }
                .labelStyle(.iconOnly)
                .buttonStyle(.borderless)
            }
        }
        .toggleStyle(.checkbox)
    }
}

struct PackInspector: View {
    @Environment(AppModel.self) private var model
    @Binding var packName: String
    @Binding var packModel: String

    private var sizeText: String {
        let seconds = model.pickedSamples.compactMap(\.durSec).reduce(0, +)
        let bytes = seconds * 48000 * 2 * (packModel == "digitakt" ? 1 : 2)
        return ByteCountFormatter.string(fromByteCount: Int64(bytes), countStyle: .file)
    }

    var body: some View {
        Form {
            Section("Pack") {
                TextField("Name", text: $packName)
                Picker("Model", selection: $packModel) {
                    Text("Digitakt").tag("digitakt")
                    Text("Digitakt II").tag("digitakt2")
                }
                LabeledContent("Samples", value: "\(model.picked.count)")
                LabeledContent("Size", value: model.picked.isEmpty ? "None" : "About \(sizeText)")
                Text(packModel == "digitakt" ? "Mono, 48 kHz, 16-bit." : "Stereo, 48 kHz, 16-bit.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Section("Device") {
                deviceLabel
            }
            Section {
                // a disabled prominent button keeps a faint accent tint, so it only turns
                // prominent once there is something to build
                let canBuild = !model.picked.isEmpty && !model.packBusy
                if canBuild {
                    buildButton.buttonStyle(.borderedProminent)
                } else {
                    buildButton.buttonStyle(.bordered).disabled(true)
                }
                Button {
                    Task { await model.sendPack() }
                } label: {
                    Text("Send to Digitakt").frame(maxWidth: .infinity)
                }
                .disabled(model.builtPack == nil || model.device?.device == nil || model.packBusy)
                if model.packBusy {
                    ProgressView().controlSize(.small).frame(maxWidth: .infinity)
                }
                if let result = model.packResult {
                    Text(result).font(.callout).textSelection(.enabled)
                }
                if model.builtPack != nil {
                    Button("Show in Finder") { model.revealPack() }
                }
            }
        }
        .formStyle(.grouped)
    }

    private var buildButton: some View {
        Button {
            Task { await model.buildPack(name: packName, model: packModel) }
        } label: {
            Text("Build Pack").frame(maxWidth: .infinity)
        }
    }

    @ViewBuilder private var deviceLabel: some View {
        switch model.device {
        case nil:
            Label("Checking…", systemImage: "circle.dotted")
        case let status? where !status.cli:
            Label("Install elektroid-cli to send packs over USB.", systemImage: "exclamationmark.circle")
                .foregroundStyle(.secondary)
        case let status?:
            if let device = status.device {
                Label("\(device.name) connected", systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
            } else {
                Label("No Digitakt found. Connect it over USB and close Elektron Transfer.", systemImage: "cable.connector")
                    .foregroundStyle(.secondary)
            }
        }
    }
}
