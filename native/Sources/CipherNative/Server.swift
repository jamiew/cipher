import Darwin
import Foundation
import Observation

/// Runs Cipher's Python server (serve.py) as a child process on a free local port.
/// The app starts it at launch and stops it on quit.
///
/// By default it runs the copy of Cipher inside the app bundle the same way the web-view
/// app's launcher (packaging/cipher.sh) does, with the same uv flags and folders, so both
/// apps share one Python environment. On first launch that means installing Python and
/// the libraries first; `step` and `lastLine` let the window show how that's going.
@Observable
@MainActor
final class Server {
    enum Failure: LocalizedError {
        case noRuntime
        case badRepo(String)
        case noUV
        case noPort
        case installFailed(Int32, String)
        case exited(Int32, String)
        case timedOut(String)

        var errorDescription: String? {
            switch self {
            case .noRuntime:
                "Couldn't find Cipher's Python source in the app. Rebuild it with native/build.sh, or set CIPHER_REPO to a Cipher checkout."
            case let .badRepo(path):
                "CIPHER_REPO is set to \(path), but there's no serve.py there."
            case .noUV:
                "Couldn't find uv. Install it (brew install uv) or set CIPHER_UV to its path."
            case .noPort:
                "Couldn't find a free local port."
            case let .installFailed(code, log):
                "Couldn't install Python and the audio libraries (uv exit code \(code)). Check your internet connection and try again.\n\n\(log)"
            case let .exited(code, log):
                "The server stopped (exit code \(code)).\n\n\(log)"
            case let .timedOut(log):
                "The server didn't answer within three minutes.\n\n\(log)"
            }
        }
    }

    /// Where the server is in starting up.
    enum Step: Equatable {
        case idle
        /// Asking uv whether the Python environment matches uv.lock.
        case checking
        /// `uv sync`: downloading Python and the libraries.
        case installing
        /// Waiting for serve.py to answer.
        case starting
        case running
    }

    /// Cipher's own copy (inside the app) or a source checkout for development.
    enum Runtime {
        /// Contents/Resources/runtime from build.sh: the bundled uv and Cipher's source.
        case bundled(uv: URL, project: URL)
        /// CIPHER_REPO, or the repo around a `swift run` binary, run with the repo's own uv env.
        case checkout(uv: URL, repo: URL)
    }

    private(set) var step = Step.idle
    /// When the current step began.
    private(set) var stepStarted = Date()
    /// The latest line uv or the server printed while starting.
    private(set) var lastLine = ""
    /// True when this launch is installing Python for the first time.
    private(set) var firstRun = false

    /// The library and the Python environment: CIPHER_HOME, else the same
    /// Application Support folder the web-view app uses.
    let dataHome: URL
    let logURL: URL

    @ObservationIgnored private var process: Process?
    @ObservationIgnored private var installer: Process?

    init() {
        let env = ProcessInfo.processInfo.environment
        if let custom = env["CIPHER_HOME"], !custom.isEmpty {
            dataHome = URL(fileURLWithPath: (custom as NSString).expandingTildeInPath, isDirectory: true)
        } else {
            dataHome = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
                .appendingPathComponent("Cipher", isDirectory: true)
        }
        let logs = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Logs/Cipher Native", isDirectory: true)
        try? FileManager.default.createDirectory(at: logs, withIntermediateDirectories: true)
        logURL = logs.appendingPathComponent("server.log")
    }

    private static func hasServer(_ folder: URL) -> Bool {
        FileManager.default.fileExists(atPath: folder.appendingPathComponent("serve.py").path)
    }

    /// CIPHER_REPO wins, then the runtime inside the app. A bare `swift run` binary (no .app)
    /// falls back to the checkout it was built in; an app bundle never does, so a broken
    /// bundle fails here instead of quietly running whatever repo it sits in.
    static func runtime() throws -> Runtime {
        if let path = ProcessInfo.processInfo.environment["CIPHER_REPO"], !path.isEmpty {
            let repo = URL(fileURLWithPath: (path as NSString).expandingTildeInPath, isDirectory: true)
            guard hasServer(repo) else { throw Failure.badRepo(repo.path) }
            guard let uv = uvPath() else { throw Failure.noUV }
            return .checkout(uv: URL(fileURLWithPath: uv), repo: repo)
        }
        if Bundle.main.bundleURL.pathExtension == "app" {
            let runtime = Bundle.main.bundleURL.appendingPathComponent("Contents/Resources/runtime", isDirectory: true)
            let uv = runtime.appendingPathComponent("uv")
            let project = runtime.appendingPathComponent("app", isDirectory: true)
            guard FileManager.default.isExecutableFile(atPath: uv.path), hasServer(project) else { throw Failure.noRuntime }
            return .bundled(uv: uv, project: project)
        }
        var dir = Bundle.main.executableURL?.deletingLastPathComponent()
        while let current = dir, current.path != "/" {
            if hasServer(current) {
                guard let uv = uvPath() else { throw Failure.noUV }
                return .checkout(uv: URL(fileURLWithPath: uv), repo: current)
            }
            dir = current.deletingLastPathComponent()
        }
        throw Failure.noRuntime
    }

    /// uv for a source checkout. Apps opened from Finder get a bare PATH, so look in the
    /// usual install spots too. Version-manager shims are skipped because they need their
    /// manager on PATH.
    static func uvPath() -> String? {
        let env = ProcessInfo.processInfo.environment
        let home = NSHomeDirectory()
        var candidates = [env["CIPHER_UV"]].compactMap { $0 }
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

    /// The same variables packaging/cipher.sh sets, so both apps use one environment.
    private func environment(for runtime: Runtime) -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        env["CIPHER_HOME"] = dataHome.path
        // Finder starts apps with a bare PATH; lyrics need Homebrew's whisperkit-cli
        env["PATH"] = (env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin") + ":/opt/homebrew/bin:/usr/local/bin"
        env["PYTHONUNBUFFERED"] = "1"
        if case .bundled = runtime {
            env["UV_PROJECT_ENVIRONMENT"] = dataHome.appendingPathComponent("env").path
            env["UV_PYTHON_INSTALL_DIR"] = dataHome.appendingPathComponent("python").path
            // the app is read-only (and signed), so keep bytecode out of it
            env["PYTHONPYCACHEPREFIX"] = dataHome.appendingPathComponent("pycache").path
        }
        return env
    }

    private func enter(_ next: Step) {
        step = next
        stepStarted = Date()
        lastLine = ""
    }

    /// Start serve.py and wait until it answers. Returns its base URL.
    /// The bundled runtime first runs `uv sync` when the environment is missing or out of
    /// date (a new uv.lock), which on first launch downloads about 2 GB.
    func start() async throws -> URL {
        stop()
        firstRun = false
        let runtime = try Self.runtime()
        guard let port = Self.freePort() else { throw Failure.noPort }
        try FileManager.default.createDirectory(at: dataHome, withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: logURL.path, contents: nil)
        let log = try FileHandle(forWritingTo: logURL)
        var env = environment(for: runtime)

        let proc = Process()
        switch runtime {
        case let .bundled(uv, project):
            let flags = ["--project", project.path, "--frozen", "--no-dev", "--python-preference", "only-managed"]
            let python = dataHome.appendingPathComponent("env/bin/python")
            firstRun = !FileManager.default.isExecutableFile(atPath: python.path)
            var needsSync = firstRun
            if !needsSync {
                enter(.checking)
                needsSync = try await runToEnd(uv, ["sync", "--check"] + flags, env: env, output: nil) != 0
            }
            if needsSync {
                enter(.installing)
                let code = try await runToEnd(uv, ["sync"] + flags, env: env, output: log)
                guard code == 0 else { throw Failure.installFailed(code, logTail()) }
            }
            proc.executableURL = uv
            proc.arguments = ["run"] + flags + ["python", project.appendingPathComponent("serve.py").path]
            proc.currentDirectoryURL = dataHome
        case let .checkout(uv, repo):
            proc.executableURL = uv
            proc.arguments = ["run", "python", "serve.py"]
            proc.currentDirectoryURL = repo
        }

        enter(.starting)
        env["PORT"] = String(port)
        proc.environment = env
        attachOutput(of: proc, to: log)
        try proc.run()
        process = proc

        let base = URL(string: "http://127.0.0.1:\(port)")!
        // a source checkout may still be installing packages, and the first import is slow
        let deadline = Date().addingTimeInterval(180)
        while Date() < deadline {
            guard proc.isRunning else { throw Failure.exited(proc.terminationStatus, logTail()) }
            var request = URLRequest(url: base.appendingPathComponent("api/status"))
            request.timeoutInterval = 2
            if let (_, response) = try? await URLSession.shared.data(for: request),
               (response as? HTTPURLResponse)?.statusCode == 200 {
                enter(.running)
                return base
            }
            try await Task.sleep(for: .milliseconds(300))
        }
        stop()
        throw Failure.timedOut(logTail())
    }

    /// Run uv until it exits and return its exit code. `stop()` cancels it.
    private func runToEnd(_ uv: URL, _ arguments: [String], env: [String: String], output log: FileHandle?) async throws -> Int32 {
        let proc = Process()
        proc.executableURL = uv
        proc.arguments = arguments
        proc.environment = env
        proc.currentDirectoryURL = dataHome
        if let log {
            attachOutput(of: proc, to: log)
        } else {
            proc.standardInput = FileHandle.nullDevice
            proc.standardOutput = FileHandle.nullDevice
            proc.standardError = FileHandle.nullDevice
        }
        try proc.run()
        installer = proc
        defer { if installer === proc { installer = nil } }
        while proc.isRunning { try await Task.sleep(for: .milliseconds(200)) }
        return proc.terminationStatus
    }

    /// Send a process's output to the log, and its latest line to `lastLine` while starting.
    /// uv prints one line per step when it isn't writing to a terminal, such as
    /// "Downloading torch (70.0MiB)" and "Installed 180 packages in 4.2s".
    private func attachOutput(of proc: Process, to log: FileHandle) {
        let pipe = Pipe()
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = pipe
        proc.standardError = pipe
        let lines = LineSplitter { [weak self] line in
            DispatchQueue.main.async {
                MainActor.assumeIsolated {
                    guard let self, self.step != .running, self.step != .idle else { return }
                    self.lastLine = line
                }
            }
        }
        pipe.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            log.write(data)
            lines.append(data)
        }
    }

    /// Stop the installer or the server. uv passes SIGTERM on to Python; anything still
    /// alive after a moment is killed. Analysis jobs run detached and keep going, as they
    /// do on the web.
    func stop() {
        step = .idle
        if let installer, installer.isRunning { installer.terminate() }
        installer = nil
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

/// Turns chunks of process output into whole, trimmed, non-empty lines.
/// Only called from one pipe's reading queue at a time.
private final class LineSplitter: @unchecked Sendable {
    private var buffer = Data()
    private let onLine: @Sendable (String) -> Void

    init(onLine: @escaping @Sendable (String) -> Void) {
        self.onLine = onLine
    }

    func append(_ data: Data) {
        buffer.append(data)
        while let end = buffer.firstIndex(where: { $0 == 0x0A || $0 == 0x0D }) {
            let line = String(decoding: buffer[buffer.startIndex..<end], as: UTF8.self)
                .trimmingCharacters(in: .whitespaces)
            buffer.removeSubrange(buffer.startIndex...end)
            if !line.isEmpty { onLine(line) }
        }
    }
}
