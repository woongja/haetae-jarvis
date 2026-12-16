// HaetaeBubble: Holodesk SSE + mute client, state mapping.
// Only Foundation + Darwin. No microphone, camera, screen or accessibility APIs.
import Foundation
import Darwin

let HOME = FileManager.default.homeDirectoryForCurrentUser.path

/// Paths. Env overrides are honored only in probe (test) modes; see main.swift.
struct Paths {
    static var holoState = HOME + "/.openjarvis/holodesk.json"
}

func elog(_ s: String) {
    // Log lines never carry conversation text (only kinds, counts, error classes).
    FileHandle.standardError.write(("bubble: " + s + "\n").data(using: .utf8)!)
}

// MARK: - SSE parser (Holodesk /api/events: "data: {json}\n\n", ": ping\n\n")

struct SSEParser {
    private var buf = Data()
    var keepLevels = false           // parse mic/tts level events (only while the edge glow wants them)
    private var skipping = false     // inside an oversized event: drop bytes until its blank line
    static let levelMarks: [Data] = ["\"type\": \"level\"", "\"type\":\"level\""].map { Data($0.utf8) }

    /// Returns parsed JSON objects for each complete event. Mic level events (~25 Hz while the
    /// mic is open) are dropped before JSON parsing to keep CPU near zero.
    mutating func feed(_ d: Data) -> [[String: Any]] {
        buf.append(d)
        var out: [[String: Any]] = []
        while true {
            guard let end = SSEParser.blockEnd(buf) else { break }
            let block = buf.subdata(in: buf.startIndex..<end.start)
            buf.removeSubrange(buf.startIndex..<end.end)
            if skipping { skipping = false; continue }      // tail of the oversized event
            if block.count > 4_000_000 { continue }         // complete but oversized: skip it
            if !keepLevels && SSEParser.levelMarks.contains(where: { block.range(of: $0) != nil }) { continue }
            guard let text = String(data: block, encoding: .utf8) else { continue }
            var dataLines: [String] = []
            for raw in text.split(separator: "\n", omittingEmptySubsequences: false) {
                var line = String(raw)
                if line.hasSuffix("\r") { line.removeLast() }
                if line.hasPrefix("data:") {
                    var v = String(line.dropFirst(5))
                    if v.hasPrefix(" ") { v.removeFirst() }
                    dataLines.append(v)
                }
            }
            if dataLines.isEmpty { continue }
            if let obj = (try? JSONSerialization.jsonObject(with: Data(dataLines.joined(separator: "\n").utf8))) as? [String: Any] {
                out.append(obj)
            }
        }
        if buf.count > 4_000_000 {      // oversized event: skip only that event (keep a possible split terminator)
            let keep = buf.suffix(3)
            buf = Data(keep)
            skipping = true
        }
        return out
    }

    private static func blockEnd(_ b: Data) -> (start: Data.Index, end: Data.Index)? {
        let lf = b.range(of: Data([0x0A, 0x0A]))
        let crlf = b.range(of: Data([0x0D, 0x0A, 0x0D, 0x0A]))
        switch (lf, crlf) {
        case let (l?, c?): return l.lowerBound <= c.lowerBound ? (l.lowerBound, l.upperBound) : (c.lowerBound, c.upperBound)
        case let (l?, nil): return (l.lowerBound, l.upperBound)
        case let (nil, c?): return (c.lowerBound, c.upperBound)
        default: return nil
        }
    }
}

// MARK: - Orb state

enum OrbState: String {
    case idle, listening, thinking, speaking, muted, offline
}

/// What the bubble knows about Holodesk (from the SSE stream).
struct HoloStatus {
    var connected = false
    var state = "starting"
    var muted = false
    var pending = 0          // approvals waiting (count only; approvals are never possible here)
    var liveOn = false       // live companion T1 (front app/title log in the daemon): flag set
    var livePaused = false   // ... and paused by the user (HUD menu / voice / CLI). Flags only, never titles.
    var liveWatching = false // T2 (L1b): the talking ring is active -> steady "보는 중" on the pill (no per-frame flash)
    var acting = false       // L2a: an app task is clicking/typing (flag only)
    var actPaused = false    // ... and paused because the user took over (resume = "계속" or the menu)
    var actStep = ""         // one fixed-vocabulary line from the daemon ("Notes: 클릭"); never typed text

    /// Merges one SSE event. Returns true when something visible changed.
    mutating func apply(_ ev: [String: Any]) -> Bool {
        let before = (state, muted, pending, liveOn, livePaused, liveWatching)
        let beforeAct = (acting, actPaused, actStep)
        let type = ev["type"] as? String ?? ""
        if type == "snapshot" || type == "state" {
            if let s = ev["state"] as? String { state = s }
            if let m = ev["muted"] as? Bool { muted = m }
        }
        if type == "snapshot" || type == "tasks" {
            if let g = ev["global"] as? [String: Any] {
                pending = HoloStatus.pendingCount(g)
                if let lv = g["live"] as? [String: Any] {
                    liveOn = (lv["on"] as? Bool) == true
                    livePaused = liveOn && (lv["paused"] as? Bool) == true
                    liveWatching = liveOn && !livePaused && (lv["watching"] as? Bool) == true
                }
                if let a = g["act"] as? [String: Any] {
                    acting = (a["on"] as? Bool) == true
                    actPaused = acting && (a["paused"] as? Bool) == true
                    actStep = acting ? HoloStatus.cleanStep(a["step"] as? String ?? "") : ""
                } else {
                    acting = false; actPaused = false; actStep = ""
                }
            }
        }
        return before != (state, muted, pending, liveOn, livePaused, liveWatching) || beforeAct != (acting, actPaused, actStep)
    }

    /// Step line: printable characters only, folded whitespace, at most 40 characters.
    static func cleanStep(_ s: String) -> String {
        let folded = s.split(whereSeparator: { $0.isWhitespace || $0.isNewline }).joined(separator: " ")
        let printable = folded.unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) }
        return String(String.UnicodeScalarView(printable).prefix(40))
    }

    /// Status pill suffix: acting (or paused acting) wins over the live-log states; then paused; then "보는 중".
    func liveSuffix() -> String {
        if actPaused { return " · 앱 조작 멈춤 (\"계속\"으로 재개)" }
        if acting { return actStep.isEmpty ? " · 앱 조작 중" : " · 앱 조작 중: " + actStep }
        if livePaused { return " · 화면 인식 멈춤" }
        if liveWatching { return " · 보는 중" }
        return ""
    }

    static func pendingCount(_ g: [String: Any]) -> Int {
        let list = (g["pending"] as? [Any])?.count ?? 0
        let nc = (g["needs_confirm"] as? Int) ?? 0
        return max(0, min(99, max(list, nc)))
    }

    /// Orb state from what Holodesk reported.
    func orb() -> OrbState {
        if !connected { return .offline }
        if muted || state == "muted" { return .muted }
        switch state {
        case "speaking": return .speaking
        case "heard", "listening": return .listening
        case "thinking": return .thinking
        case "idle": return .idle
        default: return .offline       // starting, unavailable, unknown
        }
    }
}

/// Main-thread shortcut state. Ignore late replies from earlier presses and never display server text.
struct EmergencyStop {
    private(set) var lastPress = -Double.infinity

    mutating func accept(_ now: TimeInterval) -> Bool {
        guard now - lastPress >= 1 else { return false }
        lastPress = now
        return true
    }

    static func notice(_ reply: [String: Any]?) -> String {
        guard reply?["type"] as? String == "estop", reply?["ok"] as? Bool == true,
              let count = reply?["count"] as? Int, count >= 0 else {
            return "긴급 정지 — 정지 여부를 확인할 수 없어요"
        }
        return count == 0 ? "정지할 작업이 없어요" : "긴급 정지 — \(count)개 작업 멈춤"
    }
}

// MARK: - Holodesk client (SSE + mute). Port/token come from ~/.openjarvis/holodesk.json (0600),
// the same file `haetae holo mute` (holodesk/ctl.py) reads. Re-read on every connect.

struct HoloEndpoint {
    let port: Int
    let token: String
    var base: String { "http://127.0.0.1:\(port)" }

    static func load(_ path: String = Paths.holoState) -> HoloEndpoint? {
        guard let d = FileManager.default.contents(atPath: path),
              let o = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any],
              let port = o["port"] as? Int, (1024...65535).contains(port),
              let token = o["token"] as? String, !token.isEmpty, token.count < 512 else { return nil }
        return HoloEndpoint(port: port, token: token)
    }
}

final class HoloClient: NSObject, URLSessionDataDelegate {
    var onEvent: (([String: Any]) -> Void)?
    var onConnection: ((Bool) -> Void)?
    private var session: URLSession!
    private var task: URLSessionDataTask?
    private var parser = SSEParser()          // touched only on netQueue
    private let levelLock = NSLock()
    private var _wantLevels = false
    private var lastLevelAt: TimeInterval = 0   // netQueue only
    /// Level events are dropped unless wanted; when wanted they are throttled to ~20 Hz off-main.
    var wantLevels: Bool {
        get { levelLock.lock(); defer { levelLock.unlock() }; return _wantLevels }
        set { levelLock.lock(); _wantLevels = newValue; levelLock.unlock() }
    }
    var onLevel: ((Double, String) -> Void)?
    private let netQueue = OperationQueue()
    private var backoff = 0
    private static let delays: [Double] = [1, 2, 5, 10, 30]
    private var connected = false
    private var lastCode = 0                   // 404 = endpoint not there (older Holodesk): retry slowly, log once
    private var stopped = false
    private let statePath: String
    private let path: String                   // "/api/events" (state) or "/api/hud" (HUD text channel)
    private static let postSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        return URLSession(configuration: cfg)
    }()

    init(statePath: String = Paths.holoState, path: String = "/api/events") {
        self.statePath = statePath
        self.path = path
        super.init()
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 45          // server pings every 15 s; silence = dead
        cfg.timeoutIntervalForResource = 7 * 24 * 3600
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        cfg.connectionProxyDictionary = [:]         // loopback only, never a proxy
        // Delegate callbacks run on a private serial queue: mic level events (~25 Hz) are dropped
        // there and never wake the main thread. Only real events hop to main.
        netQueue.maxConcurrentOperationCount = 1
        netQueue.qualityOfService = .utility
        session = URLSession(configuration: cfg, delegate: self, delegateQueue: netQueue)
    }

    func start() { stopped = false; connect() }
    func stop() { stopped = true; task?.cancel() }
    /// Reconnect now (e.g. Holodesk just came back) instead of waiting out a slow 404 backoff.
    func kick() {
        guard !stopped, !connected, task == nil else { return }
        backoff = 0
        lastCode = 0
        connect()
    }

    private func connect() {
        guard !stopped else { return }
        guard let ep = HoloEndpoint.load(statePath), let url = URL(string: ep.base + path) else {
            setConnected(false); scheduleRetry(); return
        }
        var req = URLRequest(url: url)
        req.setValue(ep.token, forHTTPHeaderField: "X-Holodesk-Token")
        req.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        task = session.dataTask(with: req)
        task?.resume()
    }

    private func setConnected(_ v: Bool) {
        if v != connected { connected = v; onConnection?(v) }
    }

    private func scheduleRetry() {
        guard !stopped else { return }
        let d = lastCode == 404 ? 300 : HoloClient.delays[min(backoff, HoloClient.delays.count - 1)]
        backoff += 1
        DispatchQueue.main.asyncAfter(deadline: .now() + d) { [weak self] in
            guard let self = self, self.task == nil || self.task?.state != .running else { return }
            self.connect()
        }
    }

    func urlSession(_ s: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse,
                    completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
        let code = (response as? HTTPURLResponse)?.statusCode ?? 0
        let changed = code != lastCode
        DispatchQueue.main.async { self.lastCode = code }
        if code == 200 {
            parser = SSEParser()
            completionHandler(.allow)
            DispatchQueue.main.async { self.backoff = 0; self.setConnected(true) }
        } else {
            if changed { elog("holodesk \(path) http \(code)") }     // 503 = voice off, 401 = stale token, 404 = no endpoint
            completionHandler(.cancel)
        }
    }

    func urlSession(_ s: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        parser.keepLevels = wantLevels
        var evs = parser.feed(data)
        if parser.keepLevels {
            var lv: (Double, String)? = nil
            evs.removeAll { ev in
                guard (ev["type"] as? String) == "level" else { return false }
                lv = ((ev["v"] as? Double) ?? 0, (ev["src"] as? String) ?? "mic")
                return true
            }
            let now = ProcessInfo.processInfo.systemUptime
            if let l = lv, now - lastLevelAt >= 0.08 {      // ~12 Hz; CA smooths between updates
                lastLevelAt = now
                DispatchQueue.main.async { self.onLevel?(l.0, l.1) }
            }
        }
        if evs.isEmpty { return }
        DispatchQueue.main.async { for ev in evs { self.onEvent?(ev) } }
    }

    func urlSession(_ s: URLSession, task t: URLSessionTask, didCompleteWithError error: Error?) {
        DispatchQueue.main.async {
            if t === self.task { self.task = nil }
            self.setConnected(false)
            self.scheduleRetry()
        }
    }

    /// POST a small JSON body to a Holodesk route with token + Origin; `done(nil)` on any failure.
    func post(_ route: String, _ body: [String: Any], timeout: TimeInterval = 5, done: @escaping ([String: Any]?) -> Void) {
        guard let ep = HoloEndpoint.load(statePath), let url = URL(string: ep.base + route) else { done(nil); return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue(ep.token, forHTTPHeaderField: "X-Holodesk-Token")
        req.setValue(ep.base, forHTTPHeaderField: "Origin")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        req.timeoutInterval = timeout
        HoloClient.postSession.dataTask(with: req) { data, resp, _ in
            var out: [String: Any]? = nil
            if let data = data, let code = (resp as? HTTPURLResponse)?.statusCode, code == 200 || code == 400 || code == 403 || code == 409,
               let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] { out = o }
            DispatchQueue.main.async { done(out) }
        }.resume()
    }

    /// POST /api/live_pause {"paused": bool} (explicit, no toggle): the daemon persists the pause flag of the
    /// live companion T1 log. `done(nil)` on any failure; otherwise the daemon's (on, paused) flags.
    func livePause(paused: Bool, done: @escaping ((on: Bool, paused: Bool)?) -> Void) {
        post("/api/live_pause", ["paused": paused]) { o in
            guard let o = o, (o["ok"] as? Bool) == true else { done(nil); return }
            done(((o["on"] as? Bool) == true, (o["paused"] as? Bool) == true))
        }
    }

    /// POST /api/act_control {"action": "stop"|"resume"} (L2a acting): the daemon writes the 0600 marker and
    /// decides. `done(nil)` on any failure; otherwise the daemon's (on, paused) acting flags.
    func actControl(action: String, done: @escaping ((on: Bool, paused: Bool)?) -> Void) {
        post("/api/act_control", ["action": action]) { o in
            guard let o = o, (o["ok"] as? Bool) == true else { done(nil); return }
            done(((o["on"] as? Bool) == true, (o["paused"] as? Bool) == true))
        }
    }

    /// POST /api/mute ({} toggles, {"on": bool} sets). Origin is required for POST.
    func mute(on: Bool?, done: @escaping (Bool?) -> Void) {
        guard let ep = HoloEndpoint.load(statePath), let url = URL(string: ep.base + "/api/mute") else { done(nil); return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue(ep.token, forHTTPHeaderField: "X-Holodesk-Token")
        req.setValue(ep.base, forHTTPHeaderField: "Origin")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let body: [String: Any] = on == nil ? [:] : ["on": on!]
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        req.timeoutInterval = 5
        HoloClient.postSession.dataTask(with: req) { data, resp, _ in
            var muted: Bool? = nil
            if (resp as? HTTPURLResponse)?.statusCode == 200, let data = data,
               let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                muted = o["muted"] as? Bool
            }
            DispatchQueue.main.async { done(muted) }
        }.resume()
    }
}
