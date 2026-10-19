import Foundation

// MARK: - Models (JSON from serve.py, snake_case keys)

struct Song: Decodable, Identifiable, Hashable {
    let slug: String
    let title: String
    let key: String
    let bpm: Double
    let duration: Double
    let coverUrl: String?
    let reportUrl: String?
    let samples: Int
    let hasLyrics: Bool
    let added: Double
    /// The audio file Analyze Again sends back to the server.
    let input: String?
    /// The YouTube link a downloaded song came from.
    let sourceUrl: String?

    var id: String { slug }
    var keyAndTempo: String { "\(key.sharpened) · \(Int(bpm.rounded())) BPM" }
}

struct Library: Decodable {
    let root: String
    let songs: [Song]
}

/// One row of /api/samples. The index rows carry many analysis fields that vary between
/// chop strategies, so each field is read leniently and a stray type never drops the list.
struct Sample: Decodable, Identifiable, Hashable {
    let songSlug: String
    let file: String
    let audioUrl: String
    let stem: String?
    let mode: String?
    let durSec: Double?
    let bpm: Double?
    let key: String?

    var id: String { "\(songSlug)/\(file)" }

    enum CodingKeys: String, CodingKey { case songSlug, file, audioUrl, stem, mode, durSec, bpm, key }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        songSlug = try c.decode(String.self, forKey: .songSlug)
        file = try c.decode(String.self, forKey: .file)
        audioUrl = try c.decode(String.self, forKey: .audioUrl)
        stem = try? c.decodeIfPresent(String.self, forKey: .stem)
        mode = try? c.decodeIfPresent(String.self, forKey: .mode)
        durSec = try? c.decodeIfPresent(Double.self, forKey: .durSec)
        bpm = try? c.decodeIfPresent(Double.self, forKey: .bpm)
        key = try? c.decodeIfPresent(String.self, forKey: .key)
    }

    var kind: String {
        switch mode {
        case "oneshot": "One-shot"
        case let mode?: mode.replacingOccurrences(of: "_", with: " ").capitalized
        case nil: ""
        }
    }
}

struct SampleList: Decodable { let samples: [Sample] }

struct DigitaktSample: Decodable, Identifiable, Hashable {
    let songSlug: String
    let file: String
    let audioUrl: String
    let stem: String?
    let durSec: Double?
    let songTitle: String
    let label: String
    let loop: Bool

    var id: String { "\(songSlug)/\(file)" }
}

struct DigitaktSampleList: Decodable { let samples: [DigitaktSample] }

struct DeviceStatus: Decodable, Equatable {
    struct Device: Decodable, Equatable {
        let id: String
        let model: String
        let name: String
    }

    let cli: Bool
    let device: Device?
}

struct Pack: Decodable, Equatable {
    struct Item: Decodable, Equatable { let loop: Bool }
    let name: String
    let model: String
    let samples: [Item]
    let dir: String
    let zip: String
}

struct SendResult: Decodable {
    let uploaded: Int
    let dest: String
}

struct Job: Decodable, Identifiable, Hashable {
    let id: String
    let url: String
    let status: String
    let stage: String?
    let progress: Double?
    let message: String?
    let error: String?
    let started: Double?
    let ended: Double?
    let slug: String?
    let reportUrl: String?
    let profile: String?
    /// The song name the server derives, like the web job page shows.
    let title: String?
    /// The pipeline steps as [key, label] pairs, without "download" for files.
    let stages: [[String]]?
    let isUrl: Bool?
    /// What Try Again sends to /analyze; only set for failed and canceled jobs.
    let retrySrc: String?

    var isActive: Bool { status == "queued" || status == "running" }
    var startedDate: Date? { started.map { Date(timeIntervalSince1970: $0) } }

    /// A short name until the song title is known: the YouTube id or the file name.
    var sourceLabel: String {
        if let comps = URLComponents(string: url), let host = comps.host {
            if let v = comps.queryItems?.first(where: { $0.name == "v" })?.value { return "YouTube \(v)" }
            if host.contains("youtu.be") { return "YouTube \(comps.path.dropFirst())" }
            return host
        }
        return (url as NSString).deletingPathExtension
    }
}

private struct ErrorBody: Decodable { let error: String }

extension String {
    /// "C# minor" reads better as "C♯ minor", like the web pages show it.
    var sharpened: String { replacingOccurrences(of: "#", with: "♯") }
}

// MARK: - Client

struct APIError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

/// Talks to serve.py. URLSession sends Host 127.0.0.1:<port> and no Origin header,
/// which is what the server's DNS-rebinding and same-origin checks expect.
struct API {
    let base: URL

    private static let decoder: JSONDecoder = {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return d
    }()

    func url(_ path: String) -> URL {
        URL(string: path, relativeTo: base)?.absoluteURL ?? base
    }

    func get<T: Decodable>(_ path: String, as type: T.Type = T.self) async throws -> T {
        try await decode(URLSession.shared.data(from: url(path)))
    }

    func text(_ path: String) async throws -> String {
        let (data, response) = try await URLSession.shared.data(from: url(path))
        try check(data, response)
        return String(decoding: data, as: UTF8.self)
    }

    /// Percent-escape a form or query value, including the "&", "=" and "+" that
    /// URLComponents would leave alone.
    static func formEscape(_ value: String) -> String {
        value.addingPercentEncoding(withAllowedCharacters: CharacterSet(charactersIn:
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~")) ?? value
    }

    func post<T: Decodable>(_ path: String, json: [String: Any], as type: T.Type = T.self) async throws -> T {
        var request = URLRequest(url: url(path))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: json)
        request.timeoutInterval = 900  // building or sending a pack can take minutes
        return try await decode(URLSession.shared.data(for: request))
    }

    /// POST /analyze answers 303 → /jobs/<id>; URLSession follows it, so the id is the
    /// last path component of the final URL.
    func analyze(source: String, profile: String) async throws -> String {
        var request = URLRequest(url: url("/analyze"))
        request.httpMethod = "POST"
        request.setValue("application/x-www-form-urlencoded", forHTTPHeaderField: "Content-Type")
        request.httpBody = Data("url=\(Self.formEscape(source))&profile=\(Self.formEscape(profile))".utf8)
        let (data, response) = try await URLSession.shared.data(for: request)
        try check(data, response)
        guard let final = response.url, final.pathComponents.dropLast().last == "jobs" else {
            throw APIError(message: "The server didn't start a job.")
        }
        return final.lastPathComponent
    }

    /// POST /upload?name=&profile= with the file as the raw body; answers {"job": "/jobs/<id>"}.
    func upload(file: URL, profile: String) async throws -> String {
        let query = "name=\(Self.formEscape(file.lastPathComponent))&profile=\(Self.formEscape(profile))"
        var request = URLRequest(url: url("/upload?\(query)"))
        request.httpMethod = "POST"
        request.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        request.timeoutInterval = 600
        let scoped = file.startAccessingSecurityScopedResource()
        defer { if scoped { file.stopAccessingSecurityScopedResource() } }
        struct Queued: Decodable { let job: String }
        let queued: Queued = try await decode(URLSession.shared.upload(for: request, fromFile: file))
        return (queued.job as NSString).lastPathComponent
    }

    private func decode<T: Decodable>(_ result: (Data, URLResponse)) throws -> T {
        try check(result.0, result.1)
        return try Self.decoder.decode(T.self, from: result.0)
    }

    private func check(_ data: Data, _ response: URLResponse) throws {
        guard let http = response as? HTTPURLResponse, !(200 ..< 300).contains(http.statusCode) else { return }
        if let body = try? Self.decoder.decode(ErrorBody.self, from: data) {
            throw APIError(message: body.error)
        }
        // http.server's send_error page carries the reason as "Message: …."
        let page = String(decoding: data, as: UTF8.self)
        if let range = page.range(of: #"(?<=Message: )[^<]+"#, options: .regularExpression) {
            throw APIError(message: String(page[range]).trimmingCharacters(in: CharacterSet(charactersIn: ". \n")))
        }
        throw APIError(message: "The server answered \(http.statusCode).")
    }
}
