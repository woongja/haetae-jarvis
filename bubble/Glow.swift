// Aurora ambient glow around the screen edges (2026-12-14 redesign; replaces the "humming" band).
// Four thin click-through strip panels (left, right, top, bottom), never screen-sized. Per strip:
// two soft axial gradients from the edge inward (a sky-ish shade ~90 pt, a violet-ish shade ~140 pt,
// colour -> transparent; no line, no CIFilter blur) plus two wide radial blobs that drift slowly along
// the edge (12-20 s) like an aurora. Colours by GlowMode: listening blue, speaking orange,
// thinking/searching soft sky/violet. The width follows the mic level (listening) or the TTS level
// (speaking); the whole strip throbs at ~1.5-2 Hz; states cross-fade in 0.3 s; off fades out and
// releases everything (unless the opt-in static idle aurora is on). Reduce Motion turns drift and
// throb off. GPU-only Core Animation.
import AppKit
import QuartzCore

enum GlowMode: String { case off, listening, searching, thinking, speaking, acting }

final class EdgeGlow {
    enum Edge: Int { case left, right, bottom, top }
    private struct Strip {
        let edge: Edge
        let panel: OrbPanel
        let root: CALayer       // fade
        let level: CALayer      // width by level (anchored at the edge)
        let throb: CALayer      // hum (anchored at the edge)
        let bands: [CAGradientLayer]
        let blobs: [CAGradientLayer]
        let len: CGFloat        // strip length along the edge
    }
    private var strips: [Strip] = []
    private var release: DispatchWorkItem?
    private(set) var mode: GlowMode = .off
    private(set) var level: Double = 0
    private var lastLevelAt: TimeInterval = 0
    private var peaks: [(TimeInterval, Double)] = []   // rolling peak window (2.5 s)
    private var amp: Double = 0.5                      // smoothed, normalised amplitude a (0.25...0.85)
    private var motionObserver: NSObjectProtocol?
    var onMode: ((GlowMode) -> Void)?
    /// On by default (menu "대기 중 오로라" turns it off): when the mode is off, keep a faint static aurora instead of releasing.
    private(set) var ambient = false
    static let FADE = 0.3
    static let MAX_FRAC: CGFloat = 0.11        // kept for the status report: strips never exceed 11% of the screen width
    static let THROB: CGFloat = 0.08           // hum: ±8% of the current width
    static let A_MIN: CGFloat = 0.25, A_MAX: CGFloat = 0.85
    static let STRIP: CGFloat = 170            // strip thickness (pt); band widths below stay inside it at full throb
    static let BAND_W: [CGFloat] = [90, 140]   // sky-ish band, violet-ish band (at width scale 1)
    static let AMBIENT_OPACITY: Float = 0.5

    var on: Bool { mode != .off }

    init() {
        motionObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.accessibilityDisplayOptionsDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self = self, !self.strips.isEmpty else { return }
            if self.on { self.animate() } else { self.stopMotion() }
        }
    }

    static var reduceMotion: Bool { NSWorkspace.shared.accessibilityDisplayShouldReduceMotion }

    /// Two shades (r, g, b) and their edge alphas.
    static func palette(_ m: GlowMode) -> (c1: (CGFloat, CGFloat, CGFloat), c2: (CGFloat, CGFloat, CGFloat), a1: CGFloat, a2: CGFloat) {
        switch m {
        case .listening: return ((76, 141, 255), (159, 182, 255), 0.62, 0.48)      // #4c8dff -> #9fb6ff
        case .speaking:  return ((255, 154, 77), (255, 201, 138), 0.62, 0.48)      // #ff9a4d -> #ffc98a
        case .acting:    return ((34, 211, 238), (192, 132, 252), 0.58, 0.46)      // cyan #22d3ee -> violet #c084fc (L2a)
        case .thinking, .searching, .off:
            return ((56, 189, 248), (168, 85, 247), 0.48, 0.40)                     // sky #38bdf8 / violet #a855f7
        }
    }

    /// Band 0 = first shade over ~90 pt, band 1 = second shade over ~140 pt: edge -> 40% at 45% -> clear.
    static func colors(_ m: GlowMode, band: Int) -> [CGColor] {
        let p = palette(m)
        let (r, g, b) = band == 0 ? p.c1 : p.c2
        let a = band == 0 ? p.a1 : p.a2
        return [rgb(r, g, b, a), rgb(r, g, b, a * 0.4), rgb(r, g, b, 0)]
    }

    static func blobColors(_ m: GlowMode, _ i: Int) -> [CGColor] {
        let p = palette(m)
        let (r, g, b) = i == 0 ? p.c2 : p.c1
        return [rgb(r, g, b, 0.34), rgb(r, g, b, 0.12), rgb(r, g, b, 0)]
    }

    /// Throb half period (s): ~1.6 Hz by default, faster while searching, slow breathing while thinking.
    static func throbHalf(_ m: GlowMode) -> Double {
        switch m {
        case .thinking: return .pi / 3
        case .searching: return .pi / 14
        case .acting: return .pi / 16
        default: return .pi / 10
        }
    }

    func show() { set(.thinking) }
    func hide() { set(.off) }

    func setAmbient(_ on: Bool) {
        ambient = on
        if mode != .off { return }
        if on {
            release?.cancel(); release = nil
            if strips.isEmpty { build() }
            showAmbient()
        } else {
            set(.thinking); set(.off)          // fade out and release
        }
    }

    func set(_ m: GlowMode) {
        guard m != mode else { return }
        let old = mode
        mode = m
        onMode?(m)
        if m == .off {
            if ambient { showAmbient(); return }
            fadeRoots(to: 0)
            release?.cancel()
            let item = DispatchWorkItem { [weak self] in self?.releaseAll() }
            release = item
            DispatchQueue.main.asyncAfter(deadline: .now() + EdgeGlow.FADE + 0.1, execute: item)
            return
        }
        release?.cancel()
        release = nil
        let fresh = strips.isEmpty
        if fresh { build() }
        recolor(m, animated: !fresh)
        animate()
        if fresh || old == .off { fadeRoots(to: 1) }
    }

    /// Level 0...1 (mic while listening, tts while speaking). Normalised by a 2.5 s rolling peak so
    /// loud and quiet sources give similar sizes, mapped into a = 0.25...0.85, then smoothed with a
    /// one-pole filter (attack ~120 ms, release ~400 ms). Applied at most ~12 Hz.
    func setLevel(_ v: Double, src: String) {
        guard (mode == .listening && src == "mic") || (mode == .speaking && src == "tts") else { return }
        let x = max(0, min(1, v))
        let now = ProcessInfo.processInfo.systemUptime
        peaks.append((now, x))
        peaks.removeAll { now - $0.0 > 2.5 }
        let peak = max(0.08, peaks.map { $0.1 }.max() ?? x)
        let target = Double(EdgeGlow.A_MIN) + Double(EdgeGlow.A_MAX - EdgeGlow.A_MIN) * min(1, x / peak)
        let dt = min(0.5, max(0.01, now - lastLevelAt))
        let tau = target > amp ? 0.12 : 0.40
        let next = amp + (target - amp) * (1 - exp(-dt / tau))
        lastLevelAt = now
        if abs(next - amp) < 0.015 { amp = next; return }
        amp = next
        level = x
        setWidth(baseWidth(), duration: 0.14)
    }

    func reset() {
        release?.cancel()
        mode = .off
        onMode?(.off)
        if ambient { showAmbient(); return }
        releaseAll()
    }

    // MARK: - internals

    private func baseWidth() -> CGFloat {
        switch mode {
        case .listening, .speaking: return EdgeGlow.ampScale(CGFloat(amp))
        case .searching: return EdgeGlow.ampScale(0.7)
        case .acting:    return EdgeGlow.ampScale(0.65)
        case .thinking:  return EdgeGlow.ampScale(0.5)
        case .off:       return ambient ? EdgeGlow.ampScale(0.25) : 0
        }
    }

    /// Width scale for amplitude a: (0.55 + 0.35a) / (0.55 + 0.35·A_MAX), so <= 1.
    static func ampScale(_ a: CGFloat) -> CGFloat {
        let c = min(A_MAX, max(A_MIN, a))
        return (0.55 + 0.35 * c) / (0.55 + 0.35 * A_MAX)
    }

    private static func scaleTransform(_ e: Edge, _ k: CGFloat) -> CGAffineTransform {
        e == .left || e == .right ? CGAffineTransform(scaleX: k, y: 1) : CGAffineTransform(scaleX: 1, y: k)
    }

    private func setWidth(_ k: CGFloat, duration: Double) {
        CATransaction.begin()
        CATransaction.setAnimationDuration(duration)
        for s in strips { s.level.setAffineTransform(EdgeGlow.scaleTransform(s.edge, k)) }
        CATransaction.commit()
    }

    private func recolor(_ m: GlowMode, animated: Bool) {
        for s in strips {
            for (i, b) in s.bands.enumerated() { tint(b, EdgeGlow.colors(m, band: i), animated) }
            for (i, b) in s.blobs.enumerated() { tint(b, EdgeGlow.blobColors(m, i), animated) }
        }
    }

    private func tint(_ g: CAGradientLayer, _ to: [CGColor], _ animated: Bool) {
        if animated {
            let a = CABasicAnimation(keyPath: "colors")
            a.fromValue = g.presentation()?.colors ?? g.colors
            a.toValue = to
            a.duration = EdgeGlow.FADE
            g.add(a, forKey: "tint")
        }
        g.colors = to
    }

    /// (Re)starts the throb and the aurora drift for this state (both off under Reduce Motion).
    private func animate() {
        setWidth(baseWidth(), duration: EdgeGlow.FADE)
        stopMotion()
        if EdgeGlow.reduceMotion { return }
        for s in strips {
            let key = s.edge == .left || s.edge == .right ? "transform.scale.x" : "transform.scale.y"
            let h = CABasicAnimation(keyPath: key)
            h.fromValue = 1.0 - EdgeGlow.THROB
            h.toValue = 1.0 + EdgeGlow.THROB
            h.duration = EdgeGlow.throbHalf(mode)
            h.autoreverses = true
            h.repeatCount = .infinity
            h.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
            s.throb.add(h, forKey: "hum")
            for (i, b) in s.blobs.enumerated() {
                let along = s.edge == .left || s.edge == .right ? "position.y" : "position.x"
                let p = b.position
                let c = s.edge == .left || s.edge == .right ? p.y : p.x
                let d = CABasicAnimation(keyPath: along)
                d.fromValue = c - s.len * 0.14
                d.toValue = c + s.len * 0.14
                d.duration = 14 + Double((s.edge.rawValue * 2 + i) % 6)      // 14-19 s, never in sync
                d.autoreverses = true
                d.repeatCount = .infinity
                d.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
                d.timeOffset = Double(i) * 5
                b.add(d, forKey: "drift")
            }
        }
    }

    private func stopMotion() {
        for s in strips {
            s.throb.removeAnimation(forKey: "hum")
            s.blobs.forEach { $0.removeAnimation(forKey: "drift") }
        }
    }

    /// Faint static aurora while idle (opt-in): no animation, so no idle CPU.
    private func showAmbient() {
        release?.cancel(); release = nil
        if strips.isEmpty { build() }
        stopMotion()
        recolor(.off, animated: true)
        setWidth(baseWidth(), duration: EdgeGlow.FADE)
        fadeRoots(to: EdgeGlow.AMBIENT_OPACITY)
    }

    private func releaseAll() {
        guard mode == .off, !ambient else { return }
        for s in strips {
            s.panel.contentView?.layer?.sublayers?.forEach { $0.removeAllAnimations(); $0.removeFromSuperlayer() }
            s.panel.orderOut(nil)
            s.panel.close()
        }
        strips = []
        level = 0
        amp = 0.5
        peaks = []
    }

    private func fadeRoots(to v: Float) {
        for s in strips {
            let a = CABasicAnimation(keyPath: "opacity")
            a.fromValue = s.root.presentation()?.opacity ?? s.root.opacity
            a.toValue = v
            a.duration = EdgeGlow.FADE
            s.root.opacity = v
            s.root.add(a, forKey: "fade")
        }
    }

    private func build() {
        let sf = (NSScreen.screens.first ?? NSScreen.main)?.frame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let T = min(EdgeGlow.STRIP, (sf.width * EdgeGlow.MAX_FRAC).rounded())
        for e in [Edge.left, .right, .bottom, .top] {
            let r: NSRect
            switch e {
            case .left:   r = NSRect(x: sf.minX, y: sf.minY, width: T, height: sf.height)
            case .right:  r = NSRect(x: sf.maxX - T, y: sf.minY, width: T, height: sf.height)
            case .bottom: r = NSRect(x: sf.minX, y: sf.minY, width: sf.width, height: T)
            case .top:    r = NSRect(x: sf.minX, y: sf.maxY - T, width: sf.width, height: T)
            }
            let p = makePanel(r)
            p.ignoresMouseEvents = true
            let v = NSView(frame: NSRect(origin: .zero, size: r.size))
            v.wantsLayer = true
            v.layer?.backgroundColor = .clear
            let b = v.bounds
            let vertical = e == .left || e == .right
            let anchor: CGPoint
            switch e {
            case .left: anchor = CGPoint(x: 0, y: 0.5)
            case .right: anchor = CGPoint(x: 1, y: 0.5)
            case .bottom: anchor = CGPoint(x: 0.5, y: 0)
            case .top: anchor = CGPoint(x: 0.5, y: 1)
            }
            let root = CALayer(); root.frame = b; root.opacity = 0
            func edgeAnchored(_ l: CALayer) { l.anchorPoint = anchor; l.frame = b }
            let lvl = CALayer(); edgeAnchored(lvl)
            let thr = CALayer(); edgeAnchored(thr)
            root.addSublayer(lvl); lvl.addSublayer(thr)
            var bands: [CAGradientLayer] = []
            for (i, w) in EdgeGlow.BAND_W.enumerated() {
                let f = min(1, w / T)
                let g = CAGradientLayer()
                g.frame = b
                g.startPoint = anchor
                switch e {
                case .left: g.endPoint = CGPoint(x: f, y: 0.5)
                case .right: g.endPoint = CGPoint(x: 1 - f, y: 0.5)
                case .bottom: g.endPoint = CGPoint(x: 0.5, y: f)
                case .top: g.endPoint = CGPoint(x: 0.5, y: 1 - f)
                }
                g.locations = [0, 0.45, 1]
                g.colors = EdgeGlow.colors(.thinking, band: i)
                thr.addSublayer(g)
                bands.append(g)
            }
            // two radial blobs centred on the edge, a third of the strip length each, drifting along it
            let len = vertical ? b.height : b.width
            var blobs: [CAGradientLayer] = []
            for i in 0..<2 {
                let g = CAGradientLayer()
                g.type = .radial
                g.startPoint = CGPoint(x: 0.5, y: 0.5)
                g.endPoint = CGPoint(x: 1, y: 1)
                g.locations = [0, 0.5, 1]
                g.colors = EdgeGlow.blobColors(.thinking, i)
                let across = T * 2, along = len * 0.45
                let at = len * (i == 0 ? 0.3 : 0.72)
                let edgePos: CGFloat
                switch e {
                case .left, .bottom: edgePos = 0
                case .right: edgePos = b.width
                case .top: edgePos = b.height
                }
                g.bounds = vertical ? CGRect(x: 0, y: 0, width: across, height: along) : CGRect(x: 0, y: 0, width: along, height: across)
                g.position = vertical ? CGPoint(x: edgePos, y: at) : CGPoint(x: at, y: edgePos)
                thr.addSublayer(g)
                blobs.append(g)
            }
            v.layer?.addSublayer(root)
            p.contentView = v
            p.orderFrontRegardless()
            strips.append(Strip(edge: e, panel: p, root: root, level: lvl, throb: thr, bands: bands, blobs: blobs, len: len))
        }
    }

    var state: [String: Any] {
        let c0 = strips.first?.bands.first?.colors?.first.map { (c: Any) -> [Int] in
            ((c as! CGColor).components ?? []).prefix(3).map { Int(($0 * 255).rounded()) }
        } ?? []
        return ["glow": on && !strips.isEmpty, "glow_mode": mode.rawValue, "glow_level": level, "glow_amp": amp,
                "glow_max_frac": Double(EdgeGlow.MAX_FRAC), "glow_width_scale": Double(strips.first?.level.affineTransform().a ?? 0),   // left strip: x scale
                "glow_panels": strips.count,
                "glow_bands": strips.reduce(0) { $0 + $1.bands.count }, "glow_blobs": strips.reduce(0) { $0 + $1.blobs.count },
                "glow_color": c0, "glow_ambient": ambient,
                "glow_drift": strips.first?.blobs.first?.animation(forKey: "drift") != nil,
                "glow_hum": strips.first?.throb.animation(forKey: "hum") != nil,
                "glow_reduce_motion": EdgeGlow.reduceMotion,
                "glow_click_through": strips.allSatisfy { $0.panel.ignoresMouseEvents },
                "glow_key": strips.contains { $0.panel.isKeyWindow },
                "glow_frames": strips.map { [$0.panel.frame.minX, $0.panel.frame.minY, $0.panel.frame.width, $0.panel.frame.height] }]
    }
}
