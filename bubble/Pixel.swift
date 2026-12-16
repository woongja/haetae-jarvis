// Retro pixel dialog box for the HUD subtitle (original design, genre look only).
// A thick pixel double border (orange-red outer frame, dark gap, light inner line, plum fill)
// with notched pixel corners, the bundled OFL pixel font Galmuri11 (Contents/Resources/fonts,
// registered for this process only), a typewriter reveal per sentence, and a blinking ▼ when the
// turn's speech ends. Text and border are drawn with antialiasing off for crisp pixels. The
// reveal timer runs only while characters are still coming in; idle cost is zero.
import AppKit
import CoreText
import QuartzCore

enum PixelFont {
    /// Registered once from the app bundle (process scope, no TCC); nil -> system mono fallback.
    static let descriptor: CTFontDescriptor? = {
        guard let url = Bundle.main.url(forResource: "Galmuri11", withExtension: "ttf", subdirectory: "fonts") else { return nil }
        CTFontManagerRegisterFontsForURL(url as CFURL, .process, nil)
        return (CTFontManagerCreateFontDescriptorsFromURL(url as CFURL) as? [CTFontDescriptor])?.first
    }()

    /// Galmuri11 is drawn on an 11 px grid: 11 pt = 22 px on Retina, 16.5 pt = 33 px.
    static func font(_ size: CGFloat) -> NSFont {
        if let d = descriptor { return CTFontCreateWithFontDescriptor(d, size, nil) as NSFont }
        return NSFont.monospacedSystemFont(ofSize: size, weight: .regular)
    }

    static var name: String { descriptor.map { (CTFontDescriptorCopyAttribute($0, kCTFontNameAttribute) as? String) ?? "" } ?? "" }
}

/// One pixel box: border + text (+ optional ▼).
final class PixelBoxView: NSView {
    static let U: CGFloat = 2                          // one "pixel" = 2 pt
    var text = "" { didSet { needsDisplay = true } }
    let dim: Bool
    let font: NSFont
    let maxLines: Int
    private let arrow = CAShapeLayer()

    init(frame: NSRect, dim: Bool, fontSize: CGFloat, maxLines: Int) {
        self.dim = dim
        font = PixelFont.font(fontSize)
        self.maxLines = maxLines
        super.init(frame: frame)
        wantsLayer = true
        layer?.backgroundColor = .clear
        layer?.magnificationFilter = .nearest
        layer?.minificationFilter = .nearest
        // ▼ as a stepped pixel triangle (bottom-right inside the box)
        let u = PixelBoxView.U
        let p = CGMutablePath()
        let ax = frame.width - 9 * u - 14, ay = 6 * u
        for (row, w) in [(3, 7), (2, 5), (1, 3), (0, 1)] as [(CGFloat, CGFloat)] {
            p.addRect(CGRect(x: ax + (7 - w) / 2 * u, y: ay + row * u, width: w * u, height: u))
        }
        arrow.path = p
        arrow.fillColor = rgb(250, 236, 214)
        arrow.isHidden = true
        arrow.shouldRasterize = false
        layer?.addSublayer(arrow)
    }
    required init?(coder: NSCoder) { fatalError() }

    var arrowShown: Bool { !arrow.isHidden }

    func setArrow(_ on: Bool) {
        if on == arrowShown { return }
        arrow.isHidden = !on
        arrow.removeAllAnimations()
        if on {   // hard blink (discrete steps, like an old handheld)
            let a = CAKeyframeAnimation(keyPath: "opacity")
            a.values = [1, 0]
            a.keyTimes = [0, 0.55]
            a.calculationMode = .discrete
            a.duration = 0.9
            a.repeatCount = .infinity
            arrow.add(a, forKey: "blink")
        }
    }

    override func draw(_ dirty: NSRect) {
        guard let ctx = NSGraphicsContext.current?.cgContext else { return }
        ctx.setShouldAntialias(false)
        ctx.setAllowsAntialiasing(false)
        ctx.setShouldSmoothFonts(false)
        ctx.interpolationQuality = .none
        let u = PixelBoxView.U
        let b = bounds
        let a: CGFloat = dim ? 0.82 : 1
        func fill(_ r: CGRect, _ c: CGColor) { ctx.setFillColor(c); ctx.fill(r) }
        // outer frame: orange-red, 3u thick, corners notched by 1u
        let outer = rgb(232, 84, 42, a), deep = rgb(150, 40, 30, a)
        fill(b.insetBy(dx: u, dy: 0), outer)
        fill(b.insetBy(dx: 0, dy: u), outer)
        // a darker bottom/right edge for a little depth
        fill(CGRect(x: b.minX + u, y: b.minY, width: b.width - 2 * u, height: u), deep)
        fill(CGRect(x: b.maxX - u, y: b.minY + u, width: u, height: b.height - 2 * u), deep)
        // dark gap, light inner line, plum fill
        let g = b.insetBy(dx: 3 * u, dy: 3 * u)
        fill(g, rgb(30, 14, 26, a))
        let inner = g.insetBy(dx: u, dy: u)
        fill(inner.insetBy(dx: u, dy: 0), rgb(246, 232, 214, a))
        fill(inner.insetBy(dx: 0, dy: u), rgb(246, 232, 214, a))
        fill(inner.insetBy(dx: u, dy: u), rgb(46, 22, 52, dim ? 0.9 : 0.96))
        // text
        let textRect = inner.insetBy(dx: 5 * u, dy: 4 * u)
        let para = NSMutableParagraphStyle()
        para.lineBreakMode = .byWordWrapping
        para.lineSpacing = 4
        let attrs: [NSAttributedString.Key: Any] = [.font: font, .paragraphStyle: para,
                                                    .foregroundColor: dim ? NSColor(srgbRed: 0.85, green: 0.78, blue: 0.86, alpha: 1)
                                                                          : NSColor(srgbRed: 0.98, green: 0.95, blue: 0.9, alpha: 1)]
        let shown = PixelBoxView.fitTail(text, attrs: attrs, width: textRect.width, lines: maxLines, lineH: font.ascender - font.descender + 4)
        (shown as NSString).draw(with: textRect, options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine], attributes: attrs)
    }

    /// Keeps the newest words: drops leading characters until the text fits in `lines` lines.
    static func fitTail(_ s: String, attrs: [NSAttributedString.Key: Any], width: CGFloat, lines: Int, lineH: CGFloat) -> String {
        func h(_ t: String) -> CGFloat {
            (t as NSString).boundingRect(with: NSSize(width: width, height: 10_000), options: [.usesLineFragmentOrigin], attributes: attrs).height
        }
        let limit = lineH * CGFloat(lines) + 2
        if s.isEmpty || h(s) <= limit { return s }
        let chars = Array(s)
        var lo = 0, hi = chars.count
        while lo < hi {                                  // smallest cut that fits
            let mid = (lo + hi) / 2
            if h("…" + String(chars[mid...])) <= limit { hi = mid } else { lo = mid + 1 }
        }
        return "…" + String(chars[min(lo, chars.count)...])
    }
}

enum SubtitleStyle: String { case float, pixel }

/// Subtitle = optional dim user line above + main line, one click-through panel, typewriter reveal.
/// style .float (default): box-less floating text (Overlay.swift FloatTextView); .pixel: the retro box.
final class PixelSubtitle {
    private(set) var hp: HudPanel?
    private var main: (NSView & SubtitleBox)?
    private var user: (NSView & SubtitleBox)?
    var style: SubtitleStyle = .float { didSet { if style != oldValue { hide() } } }
    var scrim = false { didSet { if scrim != oldValue { hide() } } }   // menu "자막 배경": faint 25% dark backing
    private var target = ""            // full assistant text so far (tail)
    private var remaining = 0          // characters of `target` not yet revealed (from the end)
    private var userText = ""
    private var ended = false
    private var timer: Timer?
    private var activity: NSObjectProtocol?   // keeps App Nap from throttling the reveal; held only while typing
    private var linger: DispatchWorkItem?
    var lingerAfterEnd: Double = 4
    var charDelay: Double = 0.03

    var visible: Bool { hp != nil }
    var shownText: String { String(target.prefix(max(0, target.count - remaining))) }
    var arrow: Bool { main?.arrowShown ?? false }
    var userShown: String { user?.text ?? "" }

    /// New state from the model. `appended` = characters just added to the end of `text`.
    func update(text: String, appended: Int, user u: String) {
        ended = false
        linger?.cancel()
        let grew = text != target
        target = text
        remaining = grew ? min(text.count, remaining + max(0, appended)) : remaining
        userText = u
        ensurePanel()
        user?.text = userText
        main?.setArrow(false)
        render()
        if remaining > 0 { startTimer() }
    }

    /// The turn's speech ended: finish the reveal, then ▼ and fade after `lingerAfterEnd`.
    func end() {
        ended = true
        if remaining == 0 { finish() }
    }

    func hide() {
        stopTimer()
        linger?.cancel()
        hp?.dismiss()
        hp = nil; main = nil; user = nil
        remaining = 0
    }

    private func finish() {
        guard hp != nil else { return }
        main?.setArrow(true)
        let item = DispatchWorkItem { [weak self] in self?.hide() }
        linger = item
        DispatchQueue.main.asyncAfter(deadline: .now() + lingerAfterEnd, execute: item)
    }

    private func startTimer() {
        guard timer == nil else { return }
        activity = ProcessInfo.processInfo.beginActivity(options: [.userInitiatedAllowingIdleSystemSleep, .latencyCritical],
                                                         reason: "subtitle typewriter")
        let t = Timer(timeInterval: charDelay, repeats: true) { [weak self] _ in self?.tick() }
        t.tolerance = 0.005
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    private func stopTimer() {
        timer?.invalidate(); timer = nil
        if let a = activity { ProcessInfo.processInfo.endActivity(a); activity = nil }
    }

    private func tick() {
        // ~30 ms per character; when far behind, reveal several per tick so it catches up quickly
        remaining = max(0, remaining - max(1, remaining / 25))
        render()
        if remaining == 0 {
            stopTimer()
            if ended { finish() }
        }
    }

    private func render() {
        main?.text = shownText
        guard let hp = hp, let line = firstLineOnScreen else { return }
        let close = hp.close
        close.alphaValue = line.isEmpty ? 0 : 1
        close.ignoresMouseEvents = line.isEmpty   // hidden ✕ must not keep a live hit area
        if !line.isEmpty {
            close.setFrameOrigin(NSPoint(x: (line.maxX + 6).rounded(), y: (line.midY - close.frame.height / 2).rounded()))
        }
    }

    private var firstLineOnScreen: NSRect? {
        guard let view = main as? FloatTextView, let window = view.window else { return nil }
        return window.convertToScreen(view.convert(view.firstLine, to: nil))
    }

    var closeGeometry: [String: CGFloat] {
        guard let hp = hp, let line = firstLineOnScreen else { return [:] }
        let close = hp.close.frame
        return ["width": close.width, "height": close.height, "gap": close.minX - line.maxX,
                "dy": close.midY - line.midY, "dx": close.minX - hp.panel.frame.midX,
                "y": close.midY - hp.panel.frame.minY]
    }

    private func ensurePanel() {
        let hasUser = !userText.isEmpty
        if hp != nil && (user != nil) == hasUser { return }
        hp?.dismiss()
        let vf = (NSScreen.screens.first ?? NSScreen.main)?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 875)
        let float = style == .float
        let w = float ? min(860, vf.width - 200).rounded() : min(780, vf.width - 160).rounded()
        let mainH: CGFloat = float ? 82 : 104, userH: CGFloat = float ? 24 : 50, gap: CGFloat = float ? 0 : 6
        let h = mainH + (hasUser ? userH + gap : 0)
        let root = NSView(frame: NSRect(x: 0, y: 0, width: w, height: h))
        root.wantsLayer = true
        let m: NSView & SubtitleBox = float
            ? FloatTextView(frame: NSRect(x: 0, y: 0, width: w, height: mainH), dim: false, fontSize: 24, maxLines: 2, scrim: scrim)
            : PixelBoxView(frame: NSRect(x: 0, y: 0, width: w, height: mainH), dim: false, fontSize: 16.5, maxLines: 2)
        root.addSubview(m)
        main = m
        if hasUser {
            let uw = float ? w : (w * 0.62).rounded()
            let ub: NSView & SubtitleBox = float
                ? FloatTextView(frame: NSRect(x: 0, y: mainH + gap, width: uw, height: userH), dim: true, fontSize: 15, maxLines: 1, scrim: false)
                : PixelBoxView(frame: NSRect(x: 0, y: mainH + gap, width: uw, height: userH), dim: true, fontSize: 11, maxLines: 1)
            root.addSubview(ub)
            user = ub
        } else {
            user = nil
        }
        let p = HudPanel(frame: NSRect(x: (vf.midX - w / 2).rounded(), y: vf.minY + (float ? 36 : 28), width: w, height: h),
                         content: root, closeSize: float ? 24 : 18) { [weak self] in self?.hide() }
        hp = p
        p.show()
    }
}
