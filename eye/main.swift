// HaetaeEye: on-demand screen capture for 자비스 ("부를 때만 보기").
// The only 자비스 binary that holds Screen Recording. It never prompts on its own: capture refuses
// with no_permission until the user grants it once (`haetae eye grant`).
// Interface: ~/.openjarvis/eye/eye.sock (0600), one JSON line in, one JSON line out.
// Ops: front (app name only), capture (one shot + bubble flash), peek (L1b T2 talking ring: same checks,
// own rate HAETAE_EYE_PEEK_RATE >= 2 s, no flash; the daemon keeps frames in memory only).
import AppKit
import Carbon                 // IsSecureEventInputEnabled (no TCC)
import CoreGraphics
import Darwin
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

let HOME = FileManager.default.homeDirectoryForCurrentUser.path
let MAX_EDGE = 1568
let JPEG_Q = 0.7
let MAX_BYTES = 5 * 1024 * 1024
let STALE_S: TimeInterval = 600
let NOTIFY_NAME = "com.haetae.eye.captured"

// MARK: - Config (test overrides only in --test-serve)

struct Cfg {
    var dir = HOME + "/.openjarvis/eye"
    var log = HOME + "/.openjarvis/brain/eye.log"
    var rate: Double = 5
    var peekRate: Double = 2          // L1b T2 talking ring: the daemon asks every ~3 s, never faster than this
    var fake: String? = nil
    var sock: String { dir + "/eye.sock" }
    var tmp: String { dir + "/tmp" }
    var blocklist: String { dir + "/blocklist.json" }
}
var CFG = Cfg()

// MARK: - Fixed refusal lines (safe to speak; never include page text)

let SAY: [String: String] = [
    "locked": "화면이 잠겨 있어서 볼 수 없어요.",
    "screensaver": "화면 보호기가 켜져 있어서 볼 수 없어요.",
    "secure_input": "지금 비밀번호 입력 중이라 화면을 보지 않을게요.",
    "blocked_app": "보안 앱이 앞에 있어서 화면을 보지 않을게요.",
    "blocked_site": "금융·계정 관련 화면이라 보지 않을게요.",
    "rate_limited": "방금 화면을 봤어요. 잠시 후 다시 불러 주세요.",
    "no_permission": "화면 기록 권한이 아직 없어요. haetae eye grant 로 한 번 허용해 주세요.",
    "capture_failed": "화면을 캡처하지 못했어요.",
    "no_front_app": "앞에 있는 앱을 찾지 못했어요.",
    "bad_request": "잘못된 요청이에요.",
    "indicator_off": "화면을 봤다는 표시(버블)가 꺼져 있어서 보지 않을게요.",
]

func refuse(_ r: String, app: String? = nil) -> [String: Any] {
    var o: [String: Any] = ["ok": false, "reason": r, "say": SAY[r] ?? ""]
    if let a = app { o["app"] = a }
    return o
}

// MARK: - Log (timestamp + op + app + ok/reason; never titles)

func eyeLog(_ op: String, app: String, result: String) {
    let ts = ISO8601DateFormatter().string(from: Date())
    let clean = String(app.unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) }.prefix(60).map(Character.init))
    let line = "\(ts) \(op) app=\(clean.replacingOccurrences(of: " ", with: "_")) \(result)\n"
    let fd = open(CFG.log, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW, 0o600)
    guard fd >= 0 else { return }
    fchmod(fd, 0o600)
    _ = line.withCString { write(fd, $0, strlen($0)) }
    close(fd)
}

// MARK: - Blocklist (built-in + ~/.openjarvis/eye/blocklist.json written by eyectl from browser_highrisk.txt)

struct Blocklist {
    var bundles: Set<String> = [
        "com.apple.Passwords", "com.apple.keychainaccess", "com.1password.1password", "com.agilebits.onepassword7",
        "com.agilebits.onepassword-osx", "com.bitwarden.desktop", "com.lastpass.LastPass", "com.dashlane.dashlanephonefinal",
        "com.apple.systempreferences.password", "org.keepassxc.keepassxc", "com.viva.republica.toss", "com.kbstar.kbbank",
    ]
    var appNames: [String] = ["passwords", "암호", "keychain", "키체인", "1password", "bitwarden", "lastpass", "dashlane",
                              "keepass", "은행", "bank", "증권", "securities", "upbit", "업비트", "빗썸", "bithumb"]
    var titleTerms: [String] = [
        "국민은행", "kb국민", "신한", "우리은행", "하나은행", "농협", "기업은행", "카카오뱅크", "케이뱅크", "토스", "카카오페이",
        "네이버페이", "페이코", "키움", "미래에셋", "삼성증권", "한국투자", "업비트", "빗썸", "코인원", "코빗", "바이낸스",
        "홈택스", "위택스", "정부24", "국민건강보험", "국민연금", "인터넷뱅킹", "은행", "증권",
        "로그인", "sign in", "log in", "password", "비밀번호", "암호", "google 계정", "apple 계정", "apple id", "1password", "bitwarden",
    ]
    private var mtime: Date? = nil

    mutating func reload() {
        let attrs = try? FileManager.default.attributesOfItem(atPath: CFG.blocklist)
        let m = attrs?[.modificationDate] as? Date
        if m == mtime { return }
        mtime = m
        guard let d = FileManager.default.contents(atPath: CFG.blocklist),
              let o = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any] else { return }
        // The file can only add entries; the built-ins always stay.
        for b in (o["bundles"] as? [String] ?? []) { bundles.insert(b) }
        for n in (o["app_names"] as? [String] ?? []) where !appNames.contains(n.lowercased()) { appNames.append(n.lowercased()) }
        for t in (o["title_terms"] as? [String] ?? []) where t.count >= 3 && !titleTerms.contains(t.lowercased()) { titleTerms.append(t.lowercased()) }
    }

    static func norm(_ s: String) -> String {
        s.precomposedStringWithCompatibilityMapping.lowercased()
    }

    func appBlocked(name: String, bundle: String) -> Bool {
        if bundles.contains(bundle) { return true }
        let n = Blocklist.norm(name)
        return appNames.contains { n.contains($0) }
    }

    func titleBlocked(_ title: String) -> Bool {
        let t = Blocklist.norm(title)
        return titleTerms.contains { t.contains($0) }
    }
}
var BL = Blocklist()

// MARK: - Environment (real system, or a fake JSON file for tests)

struct Front { let name: String; let bundle: String; let pid: pid_t }
struct Win { let app: String; let bundle: String; let title: String }

/// Apps never captured: system UI that can show OTPs, auth prompts or the login screen, plus the bubble.
/// Blocked apps (password managers, banks) are excluded too, via the blocklist.
let SYSTEM_EXCLUDE_BUNDLES: Set<String> = [
    "com.apple.notificationcenterui", "com.apple.UserNotificationCenter", "com.apple.loginwindow",
    "com.apple.SecurityAgent", "com.apple.LocalAuthentication.UIAgent", "com.apple.CoreAuthUI",
    "com.apple.coreservices.uiagent", "com.haetae.bubble",
]
let SYSTEM_EXCLUDE_NAMES = ["notification center", "알림 센터", "usernotificationcenter", "loginwindow", "securityagent",
                            "localauthentication", "coreautha"]

func excludedApp(name: String, bundle: String) -> Bool {
    if SYSTEM_EXCLUDE_BUNDLES.contains(bundle) { return true }
    let n = Blocklist.norm(name)
    if SYSTEM_EXCLUDE_NAMES.contains(where: { n.contains($0) }) { return true }
    return BL.appBlocked(name: name, bundle: bundle)
}

protocol Env {
    func permitted() -> Bool
    func locked() -> Bool
    func screensaver() -> Bool
    func secureInput() -> Bool
    func indicatorOn() -> Bool                    // the bubble runs, so a capture is visible to the user
    func front() -> Front?
    func frontAfter() -> Front?
    func title(_ f: Front) -> String
    /// Every on-screen window on the main display (all layers). nil = could not enumerate (fail closed).
    func windows(after: Bool) -> [Win]?
    /// Main display, with every app for which `excluding` is true left out of the image.
    func capture(excluding: @escaping (String, String) -> Bool) -> CGImage?
}

final class RealEnv: Env {
    func permitted() -> Bool { CGPreflightScreenCaptureAccess() }     // never prompts

    func locked() -> Bool {
        guard let d = CGSessionCopyCurrentDictionary() as? [String: Any] else { return true }
        if (d["CGSSessionScreenIsLocked"] as? Bool) == true { return true }
        if let on = d[kCGSessionOnConsoleKey as String] as? Bool, !on { return true }   // fast user switch
        return false
    }

    func screensaver() -> Bool {
        onMain { NSWorkspace.shared.runningApplications.contains { ($0.bundleIdentifier ?? "").hasPrefix("com.apple.ScreenSaver") } }
    }

    func secureInput() -> Bool { IsSecureEventInputEnabled() }

    func indicatorOn() -> Bool {
        onMain { NSWorkspace.shared.runningApplications.contains { $0.bundleIdentifier == "com.haetae.bubble" && !$0.isTerminated } }
    }

    func front() -> Front? {
        onMain {
            guard let a = NSWorkspace.shared.frontmostApplication else { return nil }
            return Front(name: a.localizedName ?? "", bundle: a.bundleIdentifier ?? "", pid: a.processIdentifier)
        }
    }

    func frontAfter() -> Front? { front() }

    func title(_ f: Front) -> String {
        guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else { return "" }
        for w in list where (w[kCGWindowOwnerPID as String] as? pid_t) == f.pid && (w[kCGWindowLayer as String] as? Int) == 0 {
            if let n = w[kCGWindowName as String] as? String, !n.isEmpty { return n }
        }
        return ""
    }

    /// SCShareableContent + the main display, bridged to this (socket) thread.
    private func content() -> (SCShareableContent, SCDisplay)? {
        let sem = DispatchSemaphore(value: 0)
        var out: (SCShareableContent, SCDisplay)? = nil
        Task.detached {
            defer { sem.signal() }
            guard let c = try? await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true) else { return }
            let mainID = CGMainDisplayID()
            if let d = c.displays.first(where: { $0.displayID == mainID }) { out = (c, d) }
        }
        if sem.wait(timeout: .now() + 10) == .timedOut { return nil }
        return out
    }

    func windows(after: Bool) -> [Win]? {
        guard let (c, d) = content() else { return nil }
        return c.windows.filter { $0.isOnScreen && $0.frame.intersects(d.frame) }.map {
            Win(app: $0.owningApplication?.applicationName ?? "", bundle: $0.owningApplication?.bundleIdentifier ?? "", title: $0.title ?? "")
        }
    }

    func capture(excluding: @escaping (String, String) -> Bool) -> CGImage? {
        guard let (c, display) = content() else { return nil }
        let apps = c.applications.filter { excluding($0.applicationName, $0.bundleIdentifier) }
        let filter = SCContentFilter(display: display, excludingApplications: apps, exceptingWindows: [])
        var pw = display.width, ph = display.height
        if let mode = CGDisplayCopyDisplayMode(display.displayID) { pw = mode.pixelWidth; ph = mode.pixelHeight }
        let (w, h) = fit(pw, ph)
        let conf = SCStreamConfiguration()
        conf.width = w
        conf.height = h
        conf.showsCursor = false
        conf.capturesAudio = false
        let sem = DispatchSemaphore(value: 0)
        var out: CGImage? = nil
        Task.detached {
            defer { sem.signal() }
            do {
                out = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: conf)
            } catch {
                FileHandle.standardError.write("eye: capture error \(type(of: error))\n".data(using: .utf8)!)
            }
        }
        if sem.wait(timeout: .now() + 10) == .timedOut { return nil }
        return out
    }

    private func onMain<T>(_ f: () -> T) -> T {
        if Thread.isMainThread { return f() }
        return DispatchQueue.main.sync(execute: f)
    }
}

/// Test backend: every call re-reads a JSON file, so a test can change the "world" between requests.
/// capture() writes the apps it excluded to <world dir>/excluded.json so tests can check the filter.
final class FakeEnv: Env {
    let path: String
    init(_ p: String) { path = p }
    private var o: [String: Any] {
        guard let d = FileManager.default.contents(atPath: path),
              let o = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any] else { return [:] }
        return o
    }
    func permitted() -> Bool { o["perm"] as? Bool ?? true }
    func locked() -> Bool { o["locked"] as? Bool ?? false }
    func screensaver() -> Bool { o["screensaver"] as? Bool ?? false }
    func secureInput() -> Bool { o["secure"] as? Bool ?? false }
    func indicatorOn() -> Bool { o["bubble"] as? Bool ?? true }
    func front() -> Front? {
        guard let n = o["app"] as? String else { return nil }
        return Front(name: n, bundle: o["bundle"] as? String ?? "", pid: 1)
    }
    func frontAfter() -> Front? {
        if let n = o["app_after"] as? String { return Front(name: n, bundle: o["bundle_after"] as? String ?? "", pid: 2) }
        return front()
    }
    func title(_ f: Front) -> String { o["title"] as? String ?? "" }
    private func wins(_ key: String) -> [Win] {
        (o[key] as? [[String: String]] ?? []).map { Win(app: $0["app"] ?? "", bundle: $0["bundle"] ?? "", title: $0["title"] ?? "") }
    }
    func windows(after: Bool) -> [Win]? {
        if o["windows_fail"] as? Bool == true { return nil }
        if after, o["windows_after"] != nil { return wins("windows_after") }
        return wins("windows")
    }
    func capture(excluding: @escaping (String, String) -> Bool) -> CGImage? {
        if o["fail"] as? Bool == true { return nil }
        let ex = wins("windows").filter { excluding($0.app, $0.bundle) }.map { $0.bundle }
        let dir = (path as NSString).deletingLastPathComponent
        if let d = try? JSONSerialization.data(withJSONObject: ["excluded": Array(Set(ex)).sorted()]) {
            FileManager.default.createFile(atPath: dir + "/excluded.json", contents: d)
        }
        let w = o["w"] as? Int ?? 3024, h = o["h"] as? Int ?? 1964
        guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpace(name: CGColorSpace.sRGB)!,
                                  bitmapInfo: CGImageAlphaInfo.premultipliedFirst.rawValue) else { return nil }
        ctx.setFillColor(CGColor(srgbRed: 0.1, green: 0.5, blue: 0.7, alpha: 1))
        ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
        ctx.setFillColor(CGColor(srgbRed: 0.9, green: 0.9, blue: 0.2, alpha: 1))
        ctx.fill(CGRect(x: w / 4, y: h / 4, width: w / 2, height: h / 2))
        return ctx.makeImage()
    }
}

// MARK: - Image pipeline

func fit(_ w: Int, _ h: Int) -> (Int, Int) {
    let m = max(w, h)
    if m <= MAX_EDGE { return (w, h) }                 // never upscale
    let s = Double(MAX_EDGE) / Double(m)
    return (max(1, Int((Double(w) * s).rounded())), max(1, Int((Double(h) * s).rounded())))
}

func downscale(_ img: CGImage) -> CGImage? {
    let (w, h) = fit(img.width, img.height)
    if w == img.width && h == img.height { return img }
    guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                              space: CGColorSpace(name: CGColorSpace.sRGB)!,
                              bitmapInfo: CGImageAlphaInfo.noneSkipFirst.rawValue) else { return nil }
    ctx.interpolationQuality = .high
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
    return ctx.makeImage()
}

func jpeg(_ img: CGImage) -> Data? {
    let data = NSMutableData()
    guard let dst = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
    CGImageDestinationAddImage(dst, img, [kCGImageDestinationLossyCompressionQuality: JPEG_Q] as CFDictionary)
    guard CGImageDestinationFinalize(dst) else { return nil }
    return data as Data
}

func writePrivate(_ d: Data) -> String? {
    let name = String(format: "eye-%lld-%08x.jpg", Int64(Date().timeIntervalSince1970 * 1000), arc4random())
    let path = CFG.tmp + "/" + name
    let fd = open(path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
    guard fd >= 0 else { return nil }
    defer { close(fd) }
    let ok = d.withUnsafeBytes { p -> Bool in
        var off = 0
        while off < d.count {
            let n = write(fd, p.baseAddress! + off, d.count - off)
            if n <= 0 { return false }
            off += n
        }
        return true
    }
    if !ok { unlink(path); return nil }
    return path
}

func sweepTmp() {
    guard let names = try? FileManager.default.contentsOfDirectory(atPath: CFG.tmp) else { return }
    let now = Date()
    for n in names where n.hasPrefix("eye-") && n.hasSuffix(".jpg") {
        let p = CFG.tmp + "/" + n
        var st = stat()
        guard lstat(p, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG else { continue }
        let m = Date(timeIntervalSince1970: TimeInterval(st.st_mtimespec.tv_sec))
        if now.timeIntervalSince(m) > STALE_S { unlink(p) }
    }
}

func cleanTitle(_ s: String) -> String {
    String(s.unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) }.map(Character.init)).prefix(120).description
}

// MARK: - Ops

final class Eye {
    let env: Env
    var lastCapture: Date = .distantPast
    var lastPeek: Date = .distantPast       // own rate slot: a peek never makes the next "화면 봐줘" rate_limited
    let lock = NSLock()
    init(_ e: Env) { env = e }

    func handle(_ req: [String: Any]?) -> [String: Any] {
        guard let req = req, let op = req["op"] as? String else {
            eyeLog("?", app: "", result: "bad_request")
            return refuse("bad_request")
        }
        lock.lock()
        defer { lock.unlock() }
        sweepTmp()
        switch op {
        case "front":
            guard let f = env.front(), !f.name.isEmpty else { eyeLog("front", app: "", result: "no_front_app"); return refuse("no_front_app") }
            eyeLog("front", app: f.name, result: "ok")
            return ["ok": true, "app": f.name]
        case "capture":
            let (res, app) = shot(peek: false)
            eyeLog("capture", app: app, result: (res["ok"] as? Bool == true) ? "ok" : (res["reason"] as? String ?? "?"))
            return res
        case "peek":
            // L1b T2 talking ring: same checks and the same private JPEG as capture, own (shorter) rate,
            // no "자비스가 화면을 봤어요" flash per frame (the bubble live pill shows "보는 중" instead).
            let (res, app) = shot(peek: true)
            eyeLog("peek", app: app, result: (res["ok"] as? Bool == true) ? "ok" : (res["reason"] as? String ?? "?"))
            return res
        default:
            eyeLog(String(op.prefix(20)), app: "", result: "bad_request")
            return refuse("bad_request")
        }
    }

    /// A visible window that is not excluded from the image and whose title is high-risk, if any.
    private func riskyWindow(_ wins: [Win]) -> Win? {
        wins.first { !excludedApp(name: $0.app, bundle: $0.bundle) && BL.titleBlocked($0.title) }
    }

    private func shot(peek: Bool) -> ([String: Any], String) {
        let now = Date()
        if peek {
            if now.timeIntervalSince(lastPeek) < CFG.peekRate { return (refuse("rate_limited"), "") }
            lastPeek = now                                     // every attempt counts (no rapid probing)
        } else {
            if now.timeIntervalSince(lastCapture) < CFG.rate { return (refuse("rate_limited"), "") }
            lastCapture = now
        }
        if !env.permitted() { return (refuse("no_permission"), "") }
        if !env.indicatorOn() { return (refuse("indicator_off"), "") }   // no visible indicator, no capture
        if env.locked() { return (refuse("locked"), "") }
        if env.screensaver() { return (refuse("screensaver"), "") }
        if env.secureInput() { return (refuse("secure_input"), "") }
        guard let f = env.front() else { return (refuse("no_front_app"), "") }
        BL.reload()
        if BL.appBlocked(name: f.name, bundle: f.bundle) { return (refuse("blocked_app", app: f.name), f.name) }
        let title = env.title(f)
        if BL.titleBlocked(title) { return (refuse("blocked_site", app: f.name), f.name) }
        // Whole main display: every visible window counts, not just the front one. Blocked apps and
        // system UI (notification banners, auth prompts, login window) are cut out of the image, so
        // their titles do not matter; any other visible high-risk title refuses the capture.
        guard let before = env.windows(after: false) else { return (refuse("capture_failed"), f.name) }
        if let w = riskyWindow(before) { return (refuse("blocked_site", app: w.app), w.app) }
        guard let raw = env.capture(excluding: { excludedApp(name: $0, bundle: $1) }), let img = downscale(raw) else {
            return (refuse("capture_failed"), f.name)
        }
        // Re-check after the shot: lock, password field, front app, and every visible window again.
        if env.locked() || env.secureInput() { return (refuse(env.locked() ? "locked" : "secure_input"), f.name) }
        if let g = env.frontAfter() {
            if BL.appBlocked(name: g.name, bundle: g.bundle) { return (refuse("blocked_app", app: g.name), g.name) }
            if BL.titleBlocked(env.title(g)) { return (refuse("blocked_site", app: g.name), g.name) }
        }
        guard let after = env.windows(after: true) else { return (refuse("capture_failed"), f.name) }
        if let w = riskyWindow(after) { return (refuse("blocked_site", app: w.app), w.app) }
        // A blocked/system app that was not on screen before the shot may have appeared between the
        // filter and the shot (e.g. an OTP banner): refuse rather than trust the filter.
        let preExcluded = Set(before.filter { excludedApp(name: $0.app, bundle: $0.bundle) }.map { $0.bundle + "|" + $0.app })
        if let w = after.first(where: { excludedApp(name: $0.app, bundle: $0.bundle) && !preExcluded.contains($0.bundle + "|" + $0.app) }) {
            return (refuse("blocked_app", app: w.app), w.app)
        }
        guard let data = jpeg(img), data.count <= MAX_BYTES, let path = writePrivate(data) else { return (refuse("capture_failed"), f.name) }
        if !peek {
            // Darwin notification (same as notify_post): the bubble flashes "자비스가 화면을 봤어요"
            CFNotificationCenterPostNotification(CFNotificationCenterGetDarwinNotifyCenter(),
                                                 CFNotificationName(NOTIFY_NAME as CFString), nil, nil, true)
        }
        return (["ok": true, "path": path, "app": f.name, "title": cleanTitle(title),
                 "width": img.width, "height": img.height, "bytes": data.count], f.name)
    }
}

// MARK: - Socket server

func ensureDirs() {
    for d in [CFG.dir, CFG.tmp] {
        try? FileManager.default.createDirectory(atPath: d, withIntermediateDirectories: true, attributes: nil)
        chmod(d, 0o700)
    }
}

func serve(_ eye: Eye) {
    let path = CFG.sock
    var st = stat()
    if lstat(path, &st) == 0 {
        if (st.st_mode & S_IFMT) == S_IFSOCK { unlink(path) } else { fatalError("eye.sock exists and is not a socket") }
    }
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    precondition(fd >= 0)
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8)
    precondition(bytes.count < MemoryLayout.size(ofValue: addr.sun_path), "socket path too long")
    withUnsafeMutableBytes(of: &addr.sun_path) { p in
        for (i, b) in bytes.enumerated() { p[i] = b }
        p[bytes.count] = 0
    }
    let old = umask(0o177)
    let rc = withUnsafePointer(to: &addr) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) } }
    umask(old)
    precondition(rc == 0, "bind failed errno \(errno)")
    chmod(path, 0o600)
    precondition(listen(fd, 8) == 0)
    Thread.detachNewThread {
        while true {
            let c = accept(fd, nil, nil)
            if c < 0 { continue }
            var tv = timeval(tv_sec: 3, tv_usec: 0)
            setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
            var one: Int32 = 1
            setsockopt(c, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
            var buf = [UInt8](repeating: 0, count: 4096)
            var got = Data()
            while got.count < 4096, !got.contains(0x0A) {
                let n = read(c, &buf, buf.count)
                if n <= 0 { break }
                got.append(contentsOf: buf[0..<n])
            }
            let line = got.prefix(while: { $0 != 0x0A })
            let req = got.contains(0x0A) ? (try? JSONSerialization.jsonObject(with: line)) as? [String: Any] : nil
            let res = eye.handle(req)
            if var d = try? JSONSerialization.data(withJSONObject: res) {
                d.append(0x0A)
                _ = d.withUnsafeBytes { write(c, $0.baseAddress!, d.count) }
            }
            close(c)
        }
    }
}

func singleInstance() {
    let fd = open(CFG.dir + "/eye.lock", O_RDWR | O_CREAT, 0o600)
    if fd >= 0 && flock(fd, LOCK_EX | LOCK_NB) != 0 {
        FileHandle.standardError.write("eye: another instance is running\n".data(using: .utf8)!)
        exit(0)
    }
}

// MARK: - Entry

let args = CommandLine.arguments
let mode = args.count > 1 ? args[1] : "serve"
signal(SIGPIPE, SIG_IGN)
switch mode {
case "--check":                     // permission state, never prompts
    print(CGPreflightScreenCaptureAccess() ? "granted" : "not_granted")
    exit(0)
case "--grant":                     // the ONE place that may show the macOS prompt; run only when the user asks
    let ok = CGRequestScreenCaptureAccess()
    print(ok ? "granted" : "requested (System Settings > Privacy & Security > Screen Recording)")
    exit(0)
case "--test-serve":                // fake backend, paths/rate from env (tests only)
    let e = ProcessInfo.processInfo.environment
    guard let fake = e["HAETAE_EYE_FAKE"], let dir = e["HAETAE_EYE_DIR"] else { print("need HAETAE_EYE_FAKE and HAETAE_EYE_DIR"); exit(2) }
    CFG.dir = dir
    CFG.log = e["HAETAE_EYE_LOG"] ?? dir + "/eye.log"
    CFG.rate = Double(e["HAETAE_EYE_RATE"] ?? "5") ?? 5
    CFG.peekRate = Double(e["HAETAE_EYE_PEEK_RATE"] ?? "2") ?? 2
    CFG.fake = fake
    ensureDirs()
    singleInstance()
    serve(Eye(FakeEnv(fake)))
    print("READY")
    fflush(stdout)
    RunLoop.main.run()
case "serve":
    if let s = ProcessInfo.processInfo.environment["HAETAE_EYE_PEEK_RATE"], let v = Double(s), v >= 2 { CFG.peekRate = v }  // never below 2 s
    ensureDirs()
    singleInstance()
    let app = NSApplication.shared
    app.setActivationPolicy(.prohibited)   // no Dock icon, no menu, no windows
    serve(Eye(RealEnv()))
    app.run()
default:
    print("usage: HaetaeEye [serve|--check|--grant]")
    exit(2)
}
