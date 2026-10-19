import Darwin
import Foundation

/// Runs Cipher's Python server (serve.py) as a child process on a free local port.
/// The app starts it at launch and stops it on quit.
@MainActor
final class Server {
    enum Failure: LocalizedError {
        case noRepo
        case noUV
        case noPort
        case exited(Int32, String)
        case timedOut(String)

        var errorDescription: String? {
            switch self {
            case .noRepo:
                "Couldn't find the Cipher folder (the one with serve.py). Rebuild the app with native/build.sh or set CIPHER_REPO."
            case .noUV:
                "Couldn't find uv. Install it (brew install uv) or set CIPHER_UV to its path."
            case .noPort:
                "Couldn't find a free local port."
            case let .exited(code, log):
                "The server stopped (exit code \(code)).\n\n\(log)"
            case let .timedOut(log):
                "The server didn't answer within three minutes.\n\n\(log)"
            }
        }
    }

    let logURL: URL
    private var process: Process?

    init() {
        let logs = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Logs/Cipher Native", isDirectory: true)
        try? FileManager.default.createDirectory(at: logs, withIntermediateDirectories: true)
        logURL = logs.appendingPathComponent("server.log")
    }

    /// The source checkout to run serve.py from: CIPHER_REPO, then the path build.sh wrote
    /// into Info.plist, then any folder above the executable (for `swift run`).
    static func repoRoot() -> URL? {
        var candidates: [String] = []
        if let path = ProcessInfo.processInfo.environment["CIPHER_REPO"] { candidates.append(path) }
        if let path = Bundle.main.object(forInfoDictionaryKey: "CipherRepoRoot") as? String { candidates.append(path) }
        var dir = Bundle.main.executableURL?.deletingLastPathComponent()
        while let current = dir, current.path != "/" {
            candidates.append(current.path)
            dir = current.deletingLastPathComponent()
        }
        return candidates.lazy
            .map { URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath) }
            .first { FileManager.default.fileExists(atPath: $0.appendingPathComponent("serve.py").path) }
    }

    /// Apps opened from Finder get a bare PATH, so look in the usual install spots too.
    /// Version-manager shims are skipped because they need their manager on PATH.
    static func uvPath() -> String? {
        let env = ProcessInfo.processInfo.environment
        let home = NSHomeDirectory()
        var candidates = [env["CIPHER_UV"], Bundle.main.object(forInfoDictionaryKey: "CipherUV") as? String].compactMap { $0 }
        candidates += (env["PATH"] ?? "").split(separator: ":").map { "\($0)/uv" }
        candidates += ["\(home)/.local/bin/uv", "/opt/homebrew/bin/uv", "/usr/local/bin/uv", "\(home)/.cargo/bin/uv"]
        return candidates.first { !$0.contains("/shims/") && FileManager.default.isExecutableFile(atPath: $0) }
    }

    /// Ask the kernel for an unused port by binding to port 0, then release it for serve.py.
    static func freePort() -> Int? {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        addr.sin_port = 0
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        let bound = withUnsafeMutablePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                bind(fd, sa, len) == 0 && getsockname(fd, sa, &len) == 0
            }
        }
        return bound ? Int(UInt16(bigEndian: addr.sin_port)) : nil
    }

    /// Start serve.py and wait until it answers. Returns its base URL.
    func start() async throws -> URL {
        stop()
        guard let repo = Self.repoRoot() else { throw Failure.noRepo }
        guard let uv = Self.uvPath() else { throw Failure.noUV }
        guard let port = Self.freePort() else { throw Failure.noPort }

        FileManager.default.createFile(atPath: logURL.path, contents: nil)
        let log = try FileHandle(forWritingTo: logURL)
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: uv)
        proc.arguments = ["run", "python", "serve.py"]
        proc.currentDirectoryURL = repo
        var env = ProcessInfo.processInfo.environment  // keeps CIPHER_HOME when it's set
        env["PORT"] = String(port)
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = log
        proc.standardError = log
        try proc.run()
        process = proc

        let base = URL(string: "http://127.0.0.1:\(port)")!
        // the first launch may wait on uv installing packages, so be patient
        let deadline = Date().addingTimeInterval(180)
        while Date() < deadline {
            guard proc.isRunning else { throw Failure.exited(proc.terminationStatus, logTail()) }
            var request = URLRequest(url: base.appendingPathComponent("api/status"))
            request.timeoutInterval = 2
            if let (_, response) = try? await URLSession.shared.data(for: request),
               (response as? HTTPURLResponse)?.statusCode == 200 {
                return base
            }
            try await Task.sleep(for: .milliseconds(300))
        }
        stop()
        throw Failure.timedOut(logTail())
    }

    /// Stop the server. uv passes SIGTERM on to Python; anything still alive after a
    /// moment is killed. Analysis jobs run detached and keep going, as they do on the web.
    func stop() {
        guard let proc = process else { return }
        process = nil
        guard proc.isRunning else { return }
        proc.terminate()
        let deadline = Date().addingTimeInterval(3)
        while proc.isRunning && Date() < deadline { usleep(50_000) }
        if proc.isRunning { kill(proc.processIdentifier, SIGKILL) }
    }

    func logTail(lines: Int = 12) -> String {
        guard let text = try? String(contentsOf: logURL, encoding: .utf8) else { return "" }
        return text.split(separator: "\n", omittingEmptySubsequences: false).suffix(lines).joined(separator: "\n")
    }
}
