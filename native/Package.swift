// swift-tools-version: 6.2
import PackageDescription

let package = Package(
    name: "CipherNative",
    // macOS 26 so the app links against the current SDK and gets the system's
    // current look (Liquid Glass toolbars and sidebars) rather than the compatibility one.
    platforms: [.macOS(.v26)],
    targets: [
        .executableTarget(
            name: "CipherNative",
            path: "Sources/CipherNative",
            // Swift 5 mode keeps the AppKit and AVFoundation glue free of strict
            // concurrency noise; the UI state still lives on the main actor.
            swiftSettings: [.swiftLanguageMode(.v5)]
        ),
    ]
)
