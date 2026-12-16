// HaetaeBubble: a small floating 자비스 orb (top-left) + status pill. Orb click = toggle Holodesk mute;
// status pill click = open the HUD overlay (never approves).
// Only modifier state is polled for emergency stop. Voice stays in Holodesk.
import AppKit
import QuartzCore

let ORB_W: CGFloat = 76          // sphere 40 pt + sound arcs on both sides
let ORB_H: CGFloat = 56
let POS_VERSION = 4               // bump to reset remembered positions once (4: HUD redesign, 56 pt from the edges)

// MARK: - Palette

func rgb(_ r: CGFloat, _ g: CGFloat, _ b: CGFloat, _ a: CGFloat = 1) -> CGColor {
    CGColor(srgbRed: r / 255, green: g / 255, blue: b / 255, alpha: a)
}

let VIOLET = rgb(140, 92, 255), BLUE = rgb(64, 132, 255), CYAN = rgb(80, 220, 255), ARC = rgb(150, 205, 255)
let GREY = rgb(130, 136, 148)

// MARK: - Emblem view: dark navy glass sphere, glossy top-left highlight, violet -> blue glowing rim,
// a big rounded white "W", a cyan voice waveform under it, and ((( ))) sound arcs outside.
// All vector layers (crisp on Retina). Core Animation only, no timers.

final class EmblemView: NSView {
    var onClick: (() -> Void)?
    var onMenu: ((NSEvent) -> Void)?
    var onMoved: ((NSPoint) -> Void)?

    static let D: CGFloat = 40                 // sphere diameter
    private let rimBox = CALayer()             // glow (shadow) around the rim
    private let rim = CAGradientLayer()        // conic violet/blue, masked to a ring; rotates while thinking
    private let sphere = CAGradientLayer()
    private let gloss = CAGradientLayer()
    private let mono = CAShapeLayer()
    private var bars: [CALayer] = []
    private var arcs: [CAShapeLayer] = []      // [left inner, left outer, right inner, right outer]
    private let stopRing = CAShapeLayer()
    private let ripple = CAShapeLayer()
    private let slashBadge = CALayer()
    private let badge = CALayer()
    private let badgeText = CATextLayer()
    private var downScreen = NSPoint.zero
    private var downOrigin = NSPoint.zero
    private var dragging = false
    private(set) var current: OrbState = .offline
    static let BAR_H: [CGFloat] = [3, 4.5, 6, 8, 10, 12, 10, 8, 6, 4.5, 3]

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        layer?.backgroundColor = .clear
        let b = CGRect(origin: .zero, size: frame.size)
        let c = CGPoint(x: b.midX, y: b.midY)
        let scale = NSScreen.main?.backingScaleFactor ?? 2
        let D = EmblemView.D
        let sr = CGRect(x: c.x - D / 2, y: c.y - D / 2, width: D, height: D)

        // sound arcs ((( ))) outside the sphere
        for (side, radii) in [(CGFloat.pi, [25.0, 30.5]), (0, [25.0, 30.5])] as [(CGFloat, [CGFloat])] {
            for r in radii {
                let a = CAShapeLayer()
                a.frame = b
                let p = CGMutablePath()
                p.addArc(center: c, radius: r, startAngle: side - 0.5, endAngle: side + 0.5, clockwise: false)
                a.path = p
                a.fillColor = nil
                a.strokeColor = ARC
                a.lineWidth = 1.8
                a.lineCap = .round
                a.contentsScale = scale
                arcs.append(a)
                layer?.addSublayer(a)
            }
        }
        // rim glow: conic gradient masked to a ring, inside a container that carries the shadow
        rimBox.frame = b
        rimBox.shadowPath = CGPath(ellipseIn: sr.insetBy(dx: -1, dy: -1), transform: nil)
        rimBox.shadowColor = VIOLET
        rimBox.shadowOffset = .zero
        rimBox.shadowRadius = 5
        rimBox.shadowOpacity = 0.8
        rim.frame = sr.insetBy(dx: -2, dy: -2)
        rim.type = .conic
        rim.startPoint = CGPoint(x: 0.5, y: 0.5)
        rim.endPoint = CGPoint(x: 1.0, y: 0.5)
        rim.colors = [VIOLET, BLUE, rgb(110, 160, 255), VIOLET]
        let ring = CAShapeLayer()
        ring.frame = rim.bounds
        ring.path = CGPath(ellipseIn: rim.bounds.insetBy(dx: 1.5, dy: 1.5), transform: nil)
        ring.fillColor = nil
        ring.strokeColor = rgb(0, 0, 0)
        ring.lineWidth = 2.6
        rim.mask = ring
        rimBox.addSublayer(rim)
        layer?.addSublayer(rimBox)
        // dark navy glass sphere
        sphere.frame = sr
        sphere.cornerRadius = D / 2
        sphere.masksToBounds = true
        sphere.type = .radial
        sphere.startPoint = CGPoint(x: 0.42, y: 0.58)
        sphere.endPoint = CGPoint(x: 1.05, y: -0.05)
        sphere.colors = [rgb(48, 60, 92), rgb(22, 28, 50), rgb(8, 11, 24)]
        sphere.locations = [0, 0.6, 1]
        // glossy top-left highlight
        gloss.frame = sphere.bounds
        gloss.startPoint = CGPoint(x: 0.2, y: 1.0)
        gloss.endPoint = CGPoint(x: 0.55, y: 0.55)
        gloss.colors = [rgb(255, 255, 255, 0.55), rgb(255, 255, 255, 0.0)]
        let gm = CAShapeLayer()
        gm.path = CGPath(ellipseIn: CGRect(x: D * 0.12, y: D * 0.52, width: D * 0.5, height: D * 0.36), transform: nil)
        gloss.mask = gm
        sphere.addSublayer(gloss)
        layer?.addSublayer(sphere)
        // big rounded W, upper-middle
        let w = CGMutablePath()
        let wy = c.y + 2.5
        w.move(to: CGPoint(x: c.x - 9.5, y: wy + 6.5))
        w.addLine(to: CGPoint(x: c.x - 5, y: wy - 5.5))
        w.addLine(to: CGPoint(x: c.x, y: wy + 2.5))
        w.addLine(to: CGPoint(x: c.x + 5, y: wy - 5.5))
        w.addLine(to: CGPoint(x: c.x + 9.5, y: wy + 6.5))
        mono.frame = b
        mono.path = w
        mono.fillColor = nil
        mono.strokeColor = rgb(255, 255, 255)
        mono.lineWidth = 3.4
        mono.lineJoin = .round
        mono.lineCap = .round
        mono.shadowColor = rgb(190, 215, 255)
        mono.shadowOffset = .zero
        mono.shadowRadius = 2
        mono.shadowOpacity = 0.9
        mono.contentsScale = scale
        layer?.addSublayer(mono)
        // cyan voice waveform under the W
        let bw: CGFloat = 1.5, gap: CGFloat = 1.3
        let total = CGFloat(EmblemView.BAR_H.count) * bw + CGFloat(EmblemView.BAR_H.count - 1) * gap
        let by = c.y - 9.5
        for (i, h) in EmblemView.BAR_H.enumerated() {
            let l = CALayer()
            l.bounds = CGRect(x: 0, y: 0, width: bw, height: h)
            l.position = CGPoint(x: c.x - total / 2 + bw / 2 + CGFloat(i) * (bw + gap), y: by)
            l.cornerRadius = bw / 2
            l.backgroundColor = CYAN
            l.shadowColor = CYAN
            l.shadowOffset = .zero
            l.shadowRadius = 1.2
            l.shadowOpacity = 0.8
            bars.append(l)
            layer?.addSublayer(l)
        }
        // screen-seen / flash ripple
        ripple.frame = b
        ripple.path = CGPath(ellipseIn: sr, transform: nil)
        ripple.fillColor = nil
        ripple.lineWidth = 1.4
        ripple.opacity = 0
        layer?.addSublayer(ripple)
        // muted badge: dark disc with a white slash, bottom-right of the sphere
        let bd: CGFloat = 15
        slashBadge.frame = CGRect(x: sr.maxX - bd + 3, y: sr.minY - 2, width: bd, height: bd)
        slashBadge.cornerRadius = bd / 2
        slashBadge.backgroundColor = rgb(22, 26, 40)
        slashBadge.borderColor = rgb(255, 255, 255, 0.35)
        slashBadge.borderWidth = 1
        let sl = CAShapeLayer()
        sl.frame = slashBadge.bounds
        let sp = CGMutablePath()
        sp.move(to: CGPoint(x: 4, y: 4))
        sp.addLine(to: CGPoint(x: bd - 4, y: bd - 4))
        sl.path = sp
        sl.strokeColor = rgb(255, 255, 255)
        sl.lineWidth = 1.8
        sl.lineCap = .round
        sl.contentsScale = scale
        slashBadge.addSublayer(sl)
        layer?.addSublayer(slashBadge)
        // pending-approval count, top-left of the sphere
        badge.frame = CGRect(x: sr.minX - 3, y: sr.maxY - 13, width: 15, height: 15)
        badge.cornerRadius = 7.5
        badge.backgroundColor = rgb(255, 86, 110)
        badge.borderColor = rgb(20, 20, 28)
        badge.borderWidth = 1
        badgeText.frame = CGRect(x: 0, y: 1.5, width: 15, height: 12)
        badgeText.alignmentMode = .center
        badgeText.fontSize = 9
        badgeText.font = NSFont.boldSystemFont(ofSize: 9)
        badgeText.foregroundColor = rgb(255, 255, 255)
        badgeText.contentsScale = scale
        badge.addSublayer(badgeText)
        layer?.addSublayer(badge)
        // Brief, click-through hold feedback, independent of the status pill and HUD.
        stopRing.frame = b
        let path = CGMutablePath()
        path.addArc(center: c, radius: D / 2 + 3, startAngle: .pi / 2, endAngle: -3 * .pi / 2, clockwise: true)
        stopRing.path = path
        stopRing.fillColor = nil
        stopRing.strokeColor = rgb(255, 97, 107)
        stopRing.lineWidth = 2.5
        stopRing.lineCap = .round
        stopRing.isHidden = true
        let hint = CATextLayer()
        hint.frame = CGRect(x: c.x - 31, y: c.y - 7, width: 62, height: 15)
        hint.cornerRadius = 6
        hint.backgroundColor = rgb(60, 15, 25, 0.96)
        hint.foregroundColor = rgb(255, 235, 235)
        hint.font = NSFont.systemFont(ofSize: 10, weight: .medium)
        hint.fontSize = 10
        hint.alignmentMode = .center
        hint.contentsScale = scale
        hint.string = "긴급 정지…"
        stopRing.addSublayer(hint)
        layer?.addSublayer(stopRing)
        setPending(0)
        apply(.offline, force: true)
    }

    required init?(coder: NSCoder) { fatalError() }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    func showStopProgress(_ progress: Double?) {
        if progress == nil && stopRing.isHidden { return }
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        stopRing.isHidden = progress == nil
        stopRing.strokeEnd = progress ?? 0
        CATransaction.commit()
    }

    private func setBars(_ k: CGFloat) {
        for l in bars { l.transform = CATransform3DMakeScale(1, k, 1) }
    }

    func apply(_ s: OrbState, force: Bool = false) {
        if s == current && !force { return }
        current = s
        let grey = s == .muted || s == .offline
        CATransaction.begin()
        CATransaction.setAnimationDuration(0.25)
        rim.colors = grey ? [GREY, rgb(90, 96, 108), GREY] : [VIOLET, BLUE, rgb(110, 160, 255), VIOLET]
        rimBox.shadowOpacity = grey ? 0.15 : (s == .idle ? 0.6 : 0.95)
        rimBox.shadowRadius = s == .listening || s == .speaking ? 7 : 5
        for l in bars { l.backgroundColor = grey ? GREY : CYAN; l.shadowOpacity = grey ? 0 : 0.8 }
        for a in arcs { a.isHidden = grey; a.opacity = s == .idle || s == .thinking ? 0.35 : 0.75 }
        setBars(s == .muted ? 0.18 : (s == .idle || s == .offline || s == .thinking ? 0.4 : 0.7))
        mono.opacity = grey ? 0.8 : 1
        layer?.opacity = s == .offline ? 0.45 : 1
        slashBadge.isHidden = s != .muted
        CATransaction.commit()
        for l in [rimBox, rim] + arcs + bars as [CALayer] { l.removeAllAnimations() }
        switch s {
        case .idle:        // faint rim breathing; bars static and low
            rimBox.add(EmblemView.loop("shadowOpacity", 0.35, 0.8, 2.6), forKey: "breathe")
        case .listening:   // bars bounce, arcs pulse outward
            for (i, l) in bars.enumerated() {
                let a = EmblemView.loop("transform.scale.y", 0.3, 1.0, 0.28 + Double((i * 7) % 5) * 0.06)
                a.timeOffset = Double(i) * 0.07
                l.add(a, forKey: "bounce")
            }
            pulseArcs(duration: 1.2)
        case .speaking:    // bars follow a speech-like rhythm, arcs ripple
            for (i, l) in bars.enumerated() {
                let k = CAKeyframeAnimation(keyPath: "transform.scale.y")
                let seq: [Double] = [0.3, 0.9, 0.5, 1.0, 0.35, 0.75, 0.25, 0.95, 0.55, 0.3]
                k.values = (0..<seq.count).map { seq[($0 + i * 3) % seq.count] }
                k.duration = 1.3 + Double(i % 3) * 0.15
                k.repeatCount = .infinity
                k.calculationMode = .cubic
                l.add(k, forKey: "speech")
            }
            pulseArcs(duration: 0.8)
        case .thinking:    // rim glow rotates slowly
            let r = CABasicAnimation(keyPath: "transform.rotation.z")
            r.fromValue = 0
            r.toValue = -2 * Double.pi
            r.duration = 3.0
            r.repeatCount = .infinity
            rim.add(r, forKey: "spin")
            rimBox.add(EmblemView.loop("shadowOpacity", 0.6, 1.0, 1.5), forKey: "glow")
        case .muted, .offline:
            break          // static: no animation at all
        }
        toolTip = "자비스 · " + EmblemView.label(s) + (s == .offline ? "" : "\n클릭: 음소거 " + (s == .muted ? "해제" : "켜기"))
    }

    /// Arcs pulse outward: inner then outer, on both sides.
    private func pulseArcs(duration: Double) {
        for (i, a) in arcs.enumerated() {
            let op = CABasicAnimation(keyPath: "opacity")
            op.fromValue = 0.15
            op.toValue = 0.95
            let sc = CABasicAnimation(keyPath: "transform.scale")
            sc.fromValue = 0.96
            sc.toValue = 1.06
            let g = CAAnimationGroup()
            g.animations = [op, sc]
            g.duration = duration / 2
            g.autoreverses = true
            g.repeatCount = .infinity
            g.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
            g.timeOffset = (i % 2 == 0) ? 0 : duration / 4     // outer arc follows the inner one
            a.add(g, forKey: "pulse")
        }
    }

    static func loop(_ key: String, _ from: Double, _ to: Double, _ dur: Double) -> CABasicAnimation {
        let a = CABasicAnimation(keyPath: key)
        a.fromValue = from
        a.toValue = to
        a.duration = dur
        a.autoreverses = true
        a.repeatCount = .infinity
        a.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
        return a
    }

    func setPending(_ n: Int) {
        badge.isHidden = n <= 0
        badgeText.string = n > 9 ? "9+" : "\(n)"
    }

    /// Screen-seen flash: three quick white ripples and a rim glow blink.
    func flash() {
        let sc = CABasicAnimation(keyPath: "transform.scale")
        sc.fromValue = 1.0
        sc.toValue = 1.3
        let op = CABasicAnimation(keyPath: "opacity")
        op.fromValue = 1.0
        op.toValue = 0
        let g = CAAnimationGroup()
        g.animations = [sc, op]
        g.duration = 0.45
        g.repeatCount = 3
        ripple.strokeColor = rgb(255, 255, 255)
        ripple.add(g, forKey: "seen")
        let b = CABasicAnimation(keyPath: "shadowOpacity")
        b.fromValue = 1.0
        b.toValue = 0.2
        b.duration = 0.225
        b.autoreverses = true
        b.repeatCount = 3
        rimBox.add(b, forKey: "seen")
    }

    /// Brief dip when a click cannot do anything (Holodesk down or the mute call failed).
    func nudge() {
        let a = CAKeyframeAnimation(keyPath: "transform.translation.x")
        a.values = [0, -2.5, 2.5, -1.5, 0]
        a.duration = 0.25
        layer?.add(a, forKey: "nudge")
    }

    static func label(_ s: OrbState) -> String {
        switch s {
        case .idle: return "대기"
        case .listening: return "듣는 중"
        case .thinking: return "생각 중"
        case .speaking: return "말하는 중"
        case .muted: return "음소거"
        case .offline: return "Holodesk 꺼짐"
        }
    }

    // Click vs drag: a move of more than 4 pt drags the panel, otherwise it is a click.
    override func mouseDown(with e: NSEvent) {
        downScreen = NSEvent.mouseLocation
        downOrigin = window?.frame.origin ?? .zero
        dragging = false
    }

    override func mouseDragged(with e: NSEvent) {
        let p = NSEvent.mouseLocation
        let dx = p.x - downScreen.x, dy = p.y - downScreen.y
        if !dragging && hypot(dx, dy) > 4 { dragging = true }
        if dragging { window?.setFrameOrigin(NSPoint(x: downOrigin.x + dx, y: downOrigin.y + dy)) }
    }

    override func mouseUp(with e: NSEvent) {
        if dragging {
            dragging = false
            if let o = window?.frame.origin { onMoved?(o) }
        } else {
            onClick?()
        }
    }

    override func rightMouseDown(with e: NSEvent) { onMenu?(e) }
}

// MARK: - Panel

final class OrbPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

func makePanel(_ rect: NSRect) -> OrbPanel {
    let p = OrbPanel(contentRect: rect, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
    p.level = .floating
    p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
    p.isOpaque = false
    p.backgroundColor = .clear
    p.hasShadow = false
    p.hidesOnDeactivate = false
    p.isFloatingPanel = true
    p.isReleasedWhenClosed = false
    p.animationBehavior = .none
    return p
}

// MARK: - Emergency stop

struct StopHold {
    static let required: NSEvent.ModifierFlags = [.control, .option, .command]
    private var started: TimeInterval?
    private var latched = false

    mutating func sample(_ flags: NSEvent.ModifierFlags, at now: TimeInterval) -> (fire: Bool, progress: Double?) {
        let down = flags.intersection(Self.required)
        if down.isEmpty { latched = false }
        guard !latched, down == Self.required, flags.intersection([.shift, .function]).isEmpty else {
            started = nil
            return (false, nil)
        }
        guard let started else {
            started = now
            return (false, nil)
        }
        guard now >= started + 1.0 else {
            return (false, now >= started + 0.4 ? now - started : nil)
        }
        latched = true
        self.started = nil
        return (true, nil)
    }
}

// MARK: - App

final class AppDelegate: NSObject, NSApplicationDelegate {
    var panel: OrbPanel!
    var emblem: EmblemView!
    let holo = HoloClient()
    var hudClient: HoloClient?
    let hud = HudController()
    var hudEnabled: Bool {
        get { defaults.object(forKey: "hudEnabled") as? Bool ?? true }
        set { defaults.set(newValue, forKey: "hudEnabled") }
    }
    var glowEnabled: Bool {
        get { defaults.object(forKey: "glowEnabled") as? Bool ?? true }
        set { defaults.set(newValue, forKey: "glowEnabled") }
    }
    var subtitleStyle: SubtitleStyle {
        get { SubtitleStyle(rawValue: defaults.string(forKey: "subtitleStyle") ?? "") ?? .float }
        set { defaults.set(newValue.rawValue, forKey: "subtitleStyle") }
    }
    var subtitleScrim: Bool {
        get { defaults.object(forKey: "subtitleScrim") as? Bool ?? false }
        set { defaults.set(newValue, forKey: "subtitleScrim") }
    }
    var idleAurora: Bool {               // faint static aurora while idle (no animation); on by default (user 2026-12-14), menu turns it off
        get { defaults.object(forKey: "idleAurora") as? Bool ?? true }
        set { defaults.set(newValue, forKey: "idleAurora") }
    }
    var subtitleStyleOverride: SubtitleStyle?   // probe only (HAETAE_BUBBLE_SUBTITLE)
    var idleAuroraOverride: Bool?               // probe only: tests never inherit the user's idle-aurora setting
    var hs = HoloStatus()
    var muteInFlight = false
    let defaults = UserDefaults.standard
    var seenPanel: OrbPanel?
    var seenHide: DispatchWorkItem?
    private var stopTimer: Timer?
    private var stopHold = StopHold()
    private var stopShortcut = EmergencyStop()
    private(set) var stopPanel: OrbPanel?

    private func startStopPolling() {
        let timer = Timer(timeInterval: 0.05, repeats: true) { [weak self] _ in
            self?.pollStop(NSEvent.modifierFlags, at: ProcessInfo.processInfo.systemUptime)
        }
        stopTimer = timer
        RunLoop.main.add(timer, forMode: .common)
    }

    func pollStop(_ flags: NSEvent.ModifierFlags, at now: TimeInterval) {
        let result = stopHold.sample(flags, at: now)
        emblem.showStopProgress(result.progress)
        if result.fire { emergencyStop() }
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopTimer?.invalidate()
    }

    func emergencyStop() {
        let now = ProcessInfo.processInfo.systemUptime
        guard stopShortcut.accept(now) else { return }
        hud.emergencyStop()
        if args.dropFirst().first != "--probe-estop" { NSSound.beep() }
        holo.post("/api/estop", [:], timeout: 12) { [weak self] reply in  // daemon may wait ~2 s per stuck task
            guard let self = self, self.stopShortcut.lastPress == now else { return }
            self.stopNotice(EmergencyStop.notice(reply))
        }
    }

    private func stopNotice(_ text: String) {
        stopPanel?.orderOut(nil)
        let p = makeNoticePanel(text, red: true)
        stopPanel = p
        let screen = (NSScreen.screens.first { $0.frame.intersects(panel.frame) } ?? NSScreen.main)?.visibleFrame ?? hudScreen()
        p.setFrameOrigin(NSPoint(x: screen.midX - p.frame.width / 2, y: screen.maxY - 64))
        p.level = .statusBar
        p.orderFrontRegardless()
        DispatchQueue.main.asyncAfter(deadline: .now() + 4) { [weak p] in p?.orderOut(nil) }
    }

    func applicationDidFinishLaunching(_ n: Notification) {
        panel = makePanel(NSRect(origin: savedOrigin() ?? defaultOrigin(), size: NSSize(width: ORB_W, height: ORB_H)))
        emblem = EmblemView(frame: NSRect(x: 0, y: 0, width: ORB_W, height: ORB_H))
        panel.contentView = emblem
        emblem.onClick = { [weak self] in self?.clicked() }
        emblem.onMoved = { [weak self] o in self?.saveOrigin(o) }
        emblem.onMenu = { [weak self] e in self?.showMenu(e) }
        panel.orderFrontRegardless()
        if args.dropFirst().first?.hasPrefix("--probe-") != true { startStopPolling() }
        holo.onEvent = { [weak self] ev in
            guard let self = self else { return }
            if self.hs.apply(ev) { self.refresh() }
            if (ev["type"] as? String) == "state", self.glowEnabled { self.hud.working(ev) }   // listening comes from here too
        }
        hud.glow.onMode = { [weak self] m in self?.holo.wantLevels = (m == .listening || m == .speaking) }
        holo.onLevel = { [weak self] v, src in self?.hud.glow.setLevel(v, src: src) }
        holo.onConnection = { [weak self] up in
            guard let self = self else { return }
            self.hs.connected = up
            if up { self.hudClient?.kick() }      // Holodesk (re)started: pick up /api/hud now
            self.refresh()
        }
        holo.start()
        hud.panelsEnabled = hudEnabled
        hud.glowEnabled = glowEnabled
        hud.pixel.style = subtitleStyleOverride ?? subtitleStyle
        hud.pixel.scrim = subtitleScrim
        if glowEnabled && (idleAuroraOverride ?? idleAurora) { hud.glow.setAmbient(true) }
        hud.onChip = { [weak self] chip in self?.setChip(chip) }
        hud.approvals = ApprovalController(post: { [weak self] route, body, done in
            guard let self = self else { done(nil); return }
            self.holo.post(route, body, done: done)
        })
        hud.onWorkers = { [weak self] active, max in self?.setWorkers(active, max) }
        hud.onTaint = { [weak self] on, left in self?.setTaint(on, left) }
        if hudEnabled || glowEnabled { startHud() }
        observeEye()
        NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self = self else { return }
            self.panel.setFrameOrigin(self.clamp(self.panel.frame.origin))
        }
        refresh()
    }

    /// HaetaeEye posts the Darwin notification "com.haetae.eye.captured" after every capture
    /// (no payload, no TCC). The bubble shows a visible "자비스가 화면을 봤어요" for 2.5 s.
    func observeEye() {
        CFNotificationCenterAddObserver(CFNotificationCenterGetDarwinNotifyCenter(), Unmanaged.passUnretained(self).toOpaque(),
            { _, observer, _, _, _ in
                guard let observer = observer else { return }
                let me = Unmanaged<AppDelegate>.fromOpaque(observer).takeUnretainedValue()
                DispatchQueue.main.async { me.screenSeen() }
            }, "com.haetae.eye.captured" as CFString, nil, .deliverImmediately)
    }

    func screenSeen() {
        emblem.flash()
        let p = seenPanel ?? makeNoticePanel("자비스가 화면을 봤어요")
        seenPanel = p
        let f = panel.frame
        let vf = (NSScreen.screens.first(where: { $0.frame.intersects(f) }) ?? NSScreen.main)?.visibleFrame ?? f
        var x = f.maxX + 4
        if x + p.frame.width > vf.maxX { x = f.minX - 4 - p.frame.width }
        p.setFrameOrigin(NSPoint(x: x, y: f.midY - p.frame.height / 2))
        p.alphaValue = 1
        p.orderFrontRegardless()
        seenHide?.cancel()
        let w = DispatchWorkItem { [weak p] in p?.orderOut(nil) }
        seenHide = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.5, execute: w)
    }

    func makeNoticePanel(_ text: String, red: Bool = false) -> OrbPanel {
        let font = NSFont.systemFont(ofSize: 12, weight: .medium)
        let tw = ceil((text as NSString).size(withAttributes: [.font: font]).width)
        let p = makePanel(NSRect(x: 0, y: 0, width: tw + 22, height: 24))
        p.ignoresMouseEvents = true
        let v = NSView(frame: NSRect(x: 0, y: 0, width: tw + 22, height: 24))
        v.wantsLayer = true
        v.layer?.backgroundColor = red ? rgb(174, 20, 36, 0.98) : rgb(8, 16, 24, 0.92)
        v.layer?.cornerRadius = 12
        v.layer?.borderWidth = 1
        v.layer?.borderColor = red ? rgb(255, 110, 110) : rgb(70, 225, 255, 0.6)
        let l = NSTextField(labelWithString: text)
        l.font = font
        l.textColor = red ? .white : NSColor(srgbRed: 0.85, green: 0.97, blue: 1, alpha: 1)
        l.frame = NSRect(x: 11, y: 4, width: tw + 2, height: 16)
        v.addSubview(l)
        p.contentView = v
        return p
    }

    func refresh() {
        emblem.apply(hs.orb())
        emblem.setPending(hs.pending)
        syncStatusPill()
        // L2a: aurora "acting" state (cyan/violet, faster) while an app task clicks/types; released when it ends
        if hs.acting && !hs.actPaused {
            if hud.glow.mode == .off || hud.glow.mode == .acting { hud.glow.set(.acting) }
        } else if hud.glow.mode == .acting {
            hud.glow.set(.off)
        }
    }

    // -- top-left status pill next to the orb: "자비스" + state + profile chip. Click = open the overlay.
    var statusPill: OrbPanel?
    var statusBtn: PillButton?
    var chip = ""
    private var statusKey = ""

    func setChip(_ c: String) {
        chip = c
        syncStatusPill()
    }

    func syncStatusPill() {
        guard hudEnabled else {
            statusPill.map { panel.removeChildWindow($0); $0.orderOut(nil); $0.close() }
            statusPill = nil; statusBtn = nil; statusKey = ""
            placeWorkerChip()
            return
        }
        // paused indicator for the live companion T1 log / steady "보는 중" while the T2 talking ring is active
        // (flags only; the daemon never sends titles here)
        let line = EmblemView.label(hs.orb()) + hs.liveSuffix()
        let key = line + "|" + chip
        if key == statusKey && statusPill != nil { return }
        statusKey = key
        statusPill.map { panel.removeChildWindow($0); $0.orderOut(nil); $0.close() }
        let font = NSFont.systemFont(ofSize: 11)
        let chipFont = NSFont.systemFont(ofSize: 10.5, weight: .semibold)
        let lw = ceil((line as NSString).size(withAttributes: [.font: font]).width)
        let cw = chip.isEmpty ? 0 : ceil((chip as NSString).size(withAttributes: [.font: chipFont]).width) + 26
        let w = max(96, 18 + max(44, lw + 14) + (cw > 0 ? cw + 8 : 0) + 18), h: CGFloat = 44
        let b = PillButton(frame: NSRect(x: 0, y: 0, width: w, height: h))
        b.addSubview(pillBackground(b.frame.size))
        let t = label("자비스", 13, .medium)
        t.frame = NSRect(x: 18, y: 21, width: 70, height: 17)
        b.addSubview(t)
        let s = label(line, 11, alpha: 0.85)
        s.frame = NSRect(x: 18, y: 6, width: lw + 4, height: 15)
        b.addSubview(s)
        let dot = CALayer()
        let on = hs.connected && !(hs.muted || hs.state == "muted")
        dot.frame = CGRect(x: 18 + lw + 8, y: 11, width: 5, height: 5)
        dot.cornerRadius = 2.5
        dot.backgroundColor = on ? rgb(143, 240, 192) : rgb(150, 150, 160)
        b.layer?.addSublayer(dot)
        if !chip.isEmpty {
            // box and text separate so the text sits in the vertical centre of the chip (UI check 2026-12-14)
            let box = NSView(frame: NSRect(x: w - 18 - cw, y: (h - 20) / 2, width: cw, height: 20))
            box.wantsLayer = true
            box.layer?.cornerRadius = 10
            box.layer?.backgroundColor = chip.hasPrefix("Private") ? rgb(168, 85, 247, 0.35) : rgb(56, 189, 248, 0.22)
            box.layer?.borderWidth = 1
            box.layer?.borderColor = rgb(255, 255, 255, 0.3)
            let c = label(chip, 10.5, .semibold, align: .center)
            let lineH = ceil(chipFont.ascender - chipFont.descender)
            c.frame = NSRect(x: 0, y: ((20 - lineH) / 2).rounded(), width: cw, height: lineH)
            box.addSubview(c)
            b.addSubview(box)
        }
        b.onClick = { [weak self] in self?.hud.overlay.expand("pill") }    // expands only: never approves
        b.onReject = { [weak self] r in self?.hud.overlay.pillRejections.append(r) }
        let f = panel.frame
        let p = pillPanel(NSRect(x: f.maxX - 12, y: f.midY - h / 2, width: w, height: h), b)
        panel.addChildWindow(p, ordered: .above)
        p.orderFrontRegardless()
        statusPill = p; statusBtn = b
        placeWorkerChip()
    }

    /// Click: set Holodesk mute to the opposite of what is shown. Instant visual change, then the
    /// server answer (and the SSE stream after it) reconciles.
    func clicked() {
        guard hs.connected, !muteInFlight else { emblem.nudge(); return }
        let before = hs
        let target = !(hs.muted || hs.state == "muted")
        hs.muted = target
        hs.state = target ? "muted" : "idle"
        muteInFlight = true
        refresh()
        holo.mute(on: target) { [weak self] m in
            guard let self = self else { return }
            self.muteInFlight = false
            if let m = m {
                self.hs.muted = m
                if !m && self.hs.state == "muted" { self.hs.state = "idle" }
            } else {
                elog("mute call failed; reverted")
                self.hs.muted = before.muted
                self.hs.state = before.state
                self.emblem.nudge()
            }
            self.refresh()
        }
    }

    // -- position
    func defaultOrigin() -> NSPoint {
        let vf = (NSScreen.screens.first ?? NSScreen.main)?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 875)
        // the sphere (40 pt, centred in the 76x56 panel) sits 56 pt from the left and top screen edges,
        // kept below the menu bar
        let full = (NSScreen.screens.first ?? NSScreen.main)?.frame ?? vf
        let x = full.minX + 56 - (ORB_W - EmblemView.D) / 2
        let y = min(full.maxY - 56 - (ORB_H + EmblemView.D) / 2, vf.maxY - ORB_H)
        return NSPoint(x: x, y: y)
    }

    func clamp(_ p: NSPoint) -> NSPoint {
        let r = NSRect(origin: p, size: NSSize(width: ORB_W, height: ORB_H))
        if NSScreen.screens.contains(where: { $0.visibleFrame.insetBy(dx: -4, dy: -4).contains(r) }) { return p }
        guard let v = (NSScreen.screens.first(where: { $0.frame.intersects(r) }) ?? NSScreen.screens.first)?.visibleFrame else { return defaultOrigin() }
        return NSPoint(x: min(max(p.x, v.minX), v.maxX - ORB_W), y: min(max(p.y, v.minY), v.maxY - ORB_H))
    }

    func savedOrigin() -> NSPoint? {
        if defaults.integer(forKey: "posVersion") != POS_VERSION {      // new size/default: forget the old spot once
            defaults.removeObject(forKey: "orbX")
            defaults.removeObject(forKey: "orbY")
            defaults.set(POS_VERSION, forKey: "posVersion")
        }
        guard defaults.object(forKey: "orbX") != nil else { return nil }
        return clamp(NSPoint(x: defaults.double(forKey: "orbX"), y: defaults.double(forKey: "orbY")))
    }

    func saveOrigin(_ o: NSPoint) {
        let c = clamp(o)
        if c != o { panel.setFrameOrigin(c) }
        defaults.set(Double(c.x), forKey: "orbX")
        defaults.set(Double(c.y), forKey: "orbY")
    }

    // -- right-click menu
    // -- "⚡ 워커 2/3" chip next to the orb while workers run (click-through child panel)
    var workerChip: OrbPanel?
    func setWorkers(_ active: Int, _ max: Int) {
        workerChip.map { panel.removeChildWindow($0); $0.orderOut(nil); $0.close() }
        workerChip = nil
        guard active > 0 else { return }
        let text = "⚡ 워커 \(active)/\(Swift.max(active, max))"
        let font = NSFont.systemFont(ofSize: 11, weight: .semibold)
        let tw = ceil((text as NSString).size(withAttributes: [.font: font]).width) + 16
        let f = panel.frame
        let p = makePanel(NSRect(x: (statusPill?.frame.maxX ?? f.maxX - 4) + 6, y: f.midY - 9, width: tw, height: 18))
        p.ignoresMouseEvents = true
        let v = NSView(frame: NSRect(x: 0, y: 0, width: tw, height: 18))
        v.wantsLayer = true
        v.layer?.backgroundColor = rgb(20, 24, 48, 0.9)
        v.layer?.cornerRadius = 9
        v.layer?.borderWidth = 1
        v.layer?.borderColor = rgb(140, 92, 255, 0.8)
        let l = NSTextField(labelWithString: text)
        l.font = font
        l.textColor = NSColor(srgbRed: 1, green: 0.85, blue: 0.45, alpha: 1)
        l.frame = NSRect(x: 8, y: 1, width: tw - 12, height: 15)
        v.addSubview(l)
        p.contentView = v
        panel.addChildWindow(p, ordered: .above)
        p.orderFrontRegardless()
        workerChip = p
    }

    /// The worker chip sits right of the status pill (or the orb when the pill is off).
    func placeWorkerChip() {
        guard let c = workerChip else { return }
        let f = panel.frame
        c.setFrameOrigin(NSPoint(x: (statusPill?.frame.maxX ?? f.maxX - 4) + 6, y: f.midY - 9))
    }

    // -- "외부 글 읽음 · N턴 제한" chip under the orb while the brain is tainted (flag + count only)
    var taintChip: OrbPanel?
    func setTaint(_ on: Bool, _ left: Int) {
        taintChip.map { panel.removeChildWindow($0); $0.orderOut(nil); $0.close() }
        taintChip = nil
        guard on, left > 0 else { return }
        let text = "외부 글 읽음 · \(left)턴 제한"
        let font = NSFont.systemFont(ofSize: 10.5, weight: .semibold)
        let tw = ceil((text as NSString).size(withAttributes: [.font: font]).width) + 16
        let f = panel.frame
        let p = makePanel(NSRect(x: f.midX - tw / 2, y: f.minY - 20, width: tw, height: 18))
        p.ignoresMouseEvents = true
        let v = NSView(frame: NSRect(x: 0, y: 0, width: tw, height: 18))
        v.wantsLayer = true
        v.layer?.backgroundColor = rgb(40, 22, 14, 0.9)
        v.layer?.cornerRadius = 9
        v.layer?.borderWidth = 1
        v.layer?.borderColor = rgb(255, 170, 60, 0.85)
        let l = NSTextField(labelWithString: text)
        l.font = font
        l.textColor = NSColor(srgbRed: 1, green: 0.8, blue: 0.5, alpha: 1)
        l.frame = NSRect(x: 8, y: 1, width: tw - 12, height: 15)
        v.addSubview(l)
        p.contentView = v
        panel.addChildWindow(p, ordered: .above)
        p.orderFrontRegardless()
        taintChip = p
    }

    // -- desktop HUD (subtitle / task cards / info cards) from Holodesk /api/hud
    func startHud() {
        guard hudClient == nil else { return }
        let c = HoloClient(path: "/api/hud")
        c.onEvent = { [weak self] ev in
            guard let self = self else { return }
            self.hud.handle(ev, muted: self.hs.muted || self.hs.state == "muted")
        }
        c.onConnection = { [weak self] up in if !up { self?.hud.hideAll() } }
        hudClient = c
        c.start()
    }

    func stopHud() {
        hudClient?.stop()
        hudClient = nil
        hud.hideAll()
    }

    @objc func menuHud() {
        hudEnabled.toggle()
        hud.panelsEnabled = hudEnabled
        if !hudEnabled { hud.hidePanels() }
        syncStatusPill()
        syncHud()
    }

    @objc func menuSubtitleStyle() {
        subtitleStyle = subtitleStyle == .float ? .pixel : .float
        hud.pixel.style = subtitleStyle
    }

    @objc func menuScrim() {
        subtitleScrim.toggle()
        hud.pixel.scrim = subtitleScrim
    }

    @objc func menuAurora() {
        idleAurora.toggle()
        hud.glow.setAmbient(idleAurora && glowEnabled)
    }

    @objc func menuGlow() {
        glowEnabled.toggle()
        hud.glowEnabled = glowEnabled
        if !glowEnabled { hud.glow.setAmbient(false); hud.glow.reset() } else if idleAurora { hud.glow.setAmbient(true) }
        syncHud()
    }

    /// The /api/hud stream runs while either the HUD panels or the working glow is on.
    func syncHud() { (hudEnabled || glowEnabled) ? startHud() : stopHud() }

    func showMenu(_ e: NSEvent) {
        let m = NSMenu()
        m.autoenablesItems = false
        let st = NSMenuItem(title: "자비스 · " + EmblemView.label(hs.orb()), action: nil, keyEquivalent: "")
        st.isEnabled = false
        m.addItem(st)
        if hs.pending > 0 {   // count only: approvals happen in Holodesk, on the phone or by text
            let p = NSMenuItem(title: "승인 대기 \(hs.pending)건 (Holodesk·전화·문자에서)", action: nil, keyEquivalent: "")
            p.isEnabled = false
            m.addItem(p)
        }
        m.addItem(.separator())
        m.addItem(withTitle: hudEnabled ? "HUD 끄기" : "HUD 켜기", action: #selector(menuHud), keyEquivalent: "").target = self
        m.addItem(withTitle: glowEnabled ? "작업 중 효과 끄기" : "작업 중 효과 켜기", action: #selector(menuGlow), keyEquivalent: "").target = self
        m.addItem(withTitle: subtitleStyle == .float ? "자막: 레트로 픽셀 상자로" : "자막: 떠 있는 글자로", action: #selector(menuSubtitleStyle), keyEquivalent: "").target = self
        m.addItem(withTitle: subtitleScrim ? "자막 배경 끄기" : "자막 배경 켜기", action: #selector(menuScrim), keyEquivalent: "").target = self
        m.addItem(withTitle: idleAurora ? "대기 중 오로라 끄기" : "대기 중 오로라 켜기", action: #selector(menuAurora), keyEquivalent: "").target = self
        // live companion T1 (front app + window title log in the daemon): pause / resume. Plumbed through
        // Holodesk /api/live_pause like mute (token + Origin); the daemon persists the flag and decides.
        if hs.liveOn {
            let li = m.addItem(withTitle: hs.livePaused ? "화면 인식 다시 켜기" : "화면 인식 일시정지", action: #selector(menuLivePause), keyEquivalent: "")
            li.target = self
            li.isEnabled = hs.connected && !liveInFlight
        } else {
            let li = NSMenuItem(title: "화면 인식 꺼짐 (live.enabled 없음)", action: nil, keyEquivalent: "")
            li.isEnabled = false
            m.addItem(li)
        }
        // L2a acting: HUD stop control (always, while an app task acts) and resume (only while paused by the
        // user). Plumbed through Holodesk /api/act_control; the daemon writes the markers and decides.
        if hs.acting {
            let st = m.addItem(withTitle: "앱 조작 멈추기", action: #selector(menuActStop), keyEquivalent: "")
            st.target = self
            st.isEnabled = hs.connected && !actInFlight
            if hs.actPaused {
                let rs = m.addItem(withTitle: "앱 조작 계속", action: #selector(menuActResume), keyEquivalent: "")
                rs.target = self
                rs.isEnabled = hs.connected && !actInFlight
            }
        }
        m.addItem(withTitle: "Holodesk 열기", action: #selector(menuHolo), keyEquivalent: "").target = self
        m.addItem(withTitle: "위치 초기화 (왼쪽 위)", action: #selector(menuReset), keyEquivalent: "").target = self
        m.addItem(.separator())
        m.addItem(withTitle: "끝내기", action: #selector(menuQuit), keyEquivalent: "").target = self
        NSMenu.popUpContextMenu(m, with: e, for: emblem)
    }

    /// Menu: stop / resume L2a acting. No optimistic state: the SSE `global.act` flags reconcile after the
    /// daemon has written (or refused to write) the marker.
    var actInFlight = false
    @objc func menuActStop() { actControl("stop") }
    @objc func menuActResume() { actControl("resume") }
    func actControl(_ action: String) {
        guard hs.connected, hs.acting, !actInFlight else { emblem.nudge(); return }
        actInFlight = true
        holo.actControl(action: action) { [weak self] r in
            guard let self = self else { return }
            self.actInFlight = false
            if r == nil { elog("act_control \(action) failed") }
            self.refresh()
        }
    }

    /// Menu: pause or resume the daemon's live T1 log. Optimistic pill text, then the server answer and
    /// the SSE `global.live` flags reconcile (the daemon owns the state file; the bubble only asks).
    var liveInFlight = false
    @objc func menuLivePause() {
        guard hs.connected, hs.liveOn, !liveInFlight else { emblem.nudge(); return }
        let before = hs.livePaused
        let target = !before
        hs.livePaused = target
        liveInFlight = true
        refresh()
        holo.livePause(paused: target) { [weak self] r in
            guard let self = self else { return }
            self.liveInFlight = false
            if let r = r {
                self.hs.liveOn = r.on
                self.hs.livePaused = r.on && r.paused
            } else {
                elog("live_pause call failed; reverted")
                self.hs.livePaused = before
            }
            self.refresh()
        }
    }

    @objc func menuHolo() {
        let port = HoloEndpoint.load()?.port ?? 8765
        if let u = URL(string: "http://127.0.0.1:\(port)/") { NSWorkspace.shared.open(u) }
    }
    @objc func menuReset() {
        defaults.removeObject(forKey: "orbX")
        defaults.removeObject(forKey: "orbY")
        panel.setFrameOrigin(defaultOrigin())
        statusKey = ""
        syncStatusPill()
    }
    @objc func menuQuit() { NSApp.terminate(nil) }   // exit 0: launchd (KeepAlive on crash only) leaves it off until next login / `haetae bubble start`
}

// MARK: - Probe modes (tests only). Env path overrides are honored only here.

func printJSON(_ o: Any) {
    if let d = try? JSONSerialization.data(withJSONObject: o, options: [.sortedKeys]), let s = String(data: d, encoding: .utf8) {
        print(s)
        fflush(stdout)
    }
}

/// Probe-only HUD knobs: subtitle style, overlay idle time; the mouse-over hold is off (the real
/// mouse could sit anywhere while tests run).
func probeSetup(_ del: AppDelegate) {
    let env = ProcessInfo.processInfo.environment
    if let st = env["HAETAE_BUBBLE_SUBTITLE"], let v = SubtitleStyle(rawValue: st) { del.subtitleStyleOverride = v }
    else { del.subtitleStyleOverride = .float }
    del.idleAuroraOverride = false
    if let s = env["HAETAE_BUBBLE_PROBE_OVERLAY_IDLE"], let v = Double(s) { del.hud.overlay.idle = v }
    del.hud.overlay.hoverCheck = false
}

func probeExtra(_ del: AppDelegate) -> [String: Any] {
    ["status_pill": del.statusPill != nil, "status_chip": del.chip,
     "status_pill_takes_clicks": !(del.statusPill?.ignoresMouseEvents ?? true), "status_pill_key": del.statusPill?.isKeyWindow ?? false,
     "status_line": EmblemView.label(del.hs.orb()) + del.hs.liveSuffix(),
     "live_on": del.hs.liveOn, "live_paused": del.hs.livePaused, "live_watching": del.hs.liveWatching,
     "acting": del.hs.acting, "act_paused": del.hs.actPaused, "act_step": del.hs.actStep,
     "glow_mode": del.hud.glow.mode.rawValue,
     "orb_origin": [del.panel.frame.minX, del.panel.frame.minY]]
}

func probeTimeout(_ s: Double) {
    DispatchQueue.main.asyncAfter(deadline: .now() + s) { print("TIMEOUT"); fflush(stdout); exit(2) }
}

let args = CommandLine.arguments
if args.count >= 2 && args[1].hasPrefix("--probe-") {
    if let s = ProcessInfo.processInfo.environment["HAETAE_BUBBLE_HOLO_STATE"] { Paths.holoState = s }
    if let sc = ProcessInfo.processInfo.environment["HAETAE_BUBBLE_PROBE_SCREEN"] {   // small-screen layout tests only
        let n = sc.split(separator: ",").compactMap { Double($0) }
        if n.count == 2 { HUD_SCREEN_OVERRIDE = NSRect(x: 0, y: 0, width: n[0], height: n[1]) }
    }
    switch args[1] {
    case "--probe-sse":
        let want = args.count > 2 ? (Int(args[2]) ?? 1) : 1
        var hs = HoloStatus()
        var seen = 0
        let hc = HoloClient(statePath: Paths.holoState)
        hc.onConnection = { up in hs.connected = up; printJSON(["conn": up]) }
        hc.onEvent = { ev in
            _ = hs.apply(ev)
            seen += 1
            printJSON(["type": ev["type"] as? String ?? "", "orb": hs.orb().rawValue,
                       "pending": hs.pending, "muted": hs.muted, "state": hs.state,
                       "live_on": hs.liveOn, "live_paused": hs.livePaused, "live_watching": hs.liveWatching,
                       "acting": hs.acting, "act_paused": hs.actPaused, "act_step": hs.actStep])
            if seen >= want { exit(0) }
        }
        hc.start()
        probeTimeout(10)
        RunLoop.main.run()
    case "--probe-estop":
        if args.last == "logic" {
            var shortcut = EmergencyStop()
            let accepted = [0.0, 0.2, 0.999, 1, 1.1, 2].map { shortcut.accept($0) }
            let replies: [[String: Any]?] = [["type": "estop", "ok": true, "count": 2],
                                           ["type": "estop", "ok": true, "count": 0],
                                           ["type": "estop", "ok": false, "count": 1], nil]
            printJSON(["accepted": accepted, "notices": replies.map(EmergencyStop.notice)])
            exit(0)
        }
        if args.count > 2 && args[2] == "hold" {
            // Replay timestamped modifier samples without reading the keyboard or contacting Holodesk.
            let modifiers: [Character: NSEvent.ModifierFlags] = [
                "c": .control, "o": .option, "m": .command, "s": .shift, "f": .function, "l": .capsLock
            ]
            var hold = StopHold()
            var fired: [Int] = [], visible: [Int] = []
            for sample in args.dropFirst(3) {
                let fields = sample.split(separator: ":", omittingEmptySubsequences: false)
                guard fields.count == 2, let ms = Int(fields[0]) else { exit(2) }
                var flags: NSEvent.ModifierFlags = []
                for key in fields[1] {
                    guard let flag = modifiers[key] else { exit(2) }
                    flags.insert(flag)
                }
                let result = hold.sample(flags, at: Double(ms) / 1000)
                if result.fire { fired.append(ms) }
                if result.progress != nil { visible.append(ms) }
            }
            printJSON(["fired": fired, "visible": visible])
            exit(0)
        }
        // Never target the installed server or poll real modifiers in a probe.
        guard ProcessInfo.processInfo.environment["HAETAE_BUBBLE_HOLO_STATE"] != nil else { exit(2) }
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let del = AppDelegate()
        app.delegate = del
        probeSetup(del)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) {
            // Replay two holds back-to-back. The real-time debounce must drop the second request.
            for tick in 0...90 {
                del.pollStop(tick == 61 ? [] : [.control, .option, .command], at: Double(tick) / 20)
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) {
                let label = (del.stopPanel?.contentView?.subviews.first as? NSTextField)?.stringValue ?? ""
                printJSON(["shown": del.stopPanel?.isVisible == true, "label": label,
                           "subtitle": del.hud.pixel.visible, "overlay": del.hud.overlay.isOpen])
                exit(0)
            }
        }
        probeTimeout(10)
        app.run()
    case "--probe-live":
        // POST /api/live_pause {"paused": bool} through the real client code: pause | resume
        let a = args.count > 2 ? args[2] : "pause"
        HoloClient(statePath: Paths.holoState).livePause(paused: a == "pause") { r in
            print(r == nil ? "LIVE null" : "LIVE on=\(r!.on) paused=\(r!.paused)"); fflush(stdout); exit(0)
        }
        probeTimeout(10)
        RunLoop.main.run()
    case "--probe-mute":
        let a = args.count > 2 ? args[2] : "toggle"
        HoloClient(statePath: Paths.holoState).mute(on: a == "on" ? true : a == "off" ? false : nil) { m in
            print(m == nil ? "MUTE null" : "MUTE \(m!)"); fflush(stdout); exit(0)
        }
        probeTimeout(10)
        RunLoop.main.run()
    case "--probe-hud":
        let probeHold = min(120, Double(ProcessInfo.processInfo.environment["HAETAE_BUBBLE_PROBE_HOLD"] ?? "") ?? 0)
        // Real UI against a (fake) Holodesk: print the HUD state at 2.0 s and 4.5 s. Short lingers.
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let del = AppDelegate()
        app.delegate = del
        del.hud.subtitleLinger = Double(ProcessInfo.processInfo.environment["HAETAE_BUBBLE_PROBE_LINGER"] ?? "") ?? 0.6
        del.hud.sideLinger = 1.5
        probeSetup(del)
        func extra() -> [String: Any] {
            probeExtra(del).merging(["taint_chip": (del.taintChip?.contentView?.subviews.first as? NSTextField)?.stringValue ?? ""]) { a, _ in a }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) {
            printJSON(["t": 1] .merging(del.hud.state.merging(extra()) { a, _ in a }) { a, _ in a })
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) {
                printJSON(["t": 2] .merging(del.hud.state) { a, _ in a })
                DispatchQueue.main.asyncAfter(deadline: .now() + probeHold) { exit(0) }   // CPU sampling only
            }
        }
        probeTimeout(15 + probeHold)
        app.run()
    case "--probe-approve":
        // Real UI against a fake Holodesk. HAETAE_BUBBLE_PROBE_SCRIPT = synthetic | twostep | expire | payment
        // | pill (fold the card, then click the approval pill) | summary (click the summary pill) | status.
        let script = ProcessInfo.processInfo.environment["HAETAE_BUBBLE_PROBE_SCRIPT"] ?? "synthetic"
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let del = AppDelegate()
        app.delegate = del
        probeSetup(del)
        func st() -> [String: Any] { del.hud.state.merging(["chip": del.workerChip != nil,
                                                             "chip_text": (del.workerChip?.contentView?.subviews.first as? NSTextField)?.stringValue ?? ""]) { a, _ in a }
                                                  .merging(probeExtra(del)) { a, _ in a } }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
            // pill scripts: a pill click only expands; nothing may reach /api/approve_click
            if script == "pill" || script == "summary" || script == "status" {
                PROBE_TRUST_CLICKS = true
                printJSON(["t": 0].merging(st()) { a, _ in a })
                if script == "pill" { del.hud.approvals?.foldBtn?.probeClick() }   // "접기" on the card
                if script == "summary" { del.hud.overlay.summaryBtn?.probeClick() }
                if script == "status" { del.statusBtn?.probeClick() }
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                    printJSON(["t": 1].merging(st()) { a, _ in a })
                    if script == "pill" { del.hud.overlay.approvalBtn?.probeClick() }
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                        printJSON(["t": 2].merging(st()) { a, _ in a })
                        DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) {
                            printJSON(["t": 3].merging(st()) { a, _ in a })
                            exit(0)
                        }
                    }
                }
                return
            }
            guard let ap = del.hud.approvals, let allow = ap.allow ?? ap.deny ?? nil else {
                printJSON(["t": 1].merging(st()) { a, _ in a }); exit(0)
            }
            switch script {
            case "synthetic":
                // in-process fakes of every kind: zero timestamp, posted into the event stream, direct calls
                let loc = allow.convert(NSPoint(x: 10, y: 10), to: nil)
                let wn = allow.window!.windowNumber
                for (ts, viaQueue) in [(0.0, false), (ProcessInfo.processInfo.systemUptime, false), (ProcessInfo.processInfo.systemUptime, true)] {
                    for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
                        let e = NSEvent.mouseEvent(with: type, location: loc, modifierFlags: [], timestamp: ts, windowNumber: wn,
                                                   context: nil, eventNumber: 0, clickCount: 1, pressure: 1)!
                        if viaQueue { NSApp.postEvent(e, atStart: false) } else if type == .leftMouseDown { allow.mouseDown(with: e) } else { allow.mouseUp(with: e) }
                    }
                }
                _ = allow.accessibilityPerformPress()
                allow.keyDown(with: NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 1, windowNumber: wn,
                                                     context: nil, characters: " ", charactersIgnoringModifiers: " ", isARepeat: false, keyCode: 49)!)
                allow.probeClick()          // PROBE_TRUST_CLICKS is false here: must do nothing
            case "twostep":
                PROBE_TRUST_CLICKS = true
                allow.probeClick()
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) {
                    printJSON(["t": 0].merging(st()) { a, _ in a })
                    allow.probeClick()
                }
            case "expire":
                PROBE_TRUST_CLICKS = true
                ap.armWindow = 0.6
                allow.probeClick()
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) { allow.probeClick() }
            default: break
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.2) {
                printJSON(["t": 1].merging(st()) { a, _ in a })
                exit(0)
            }
        }
        probeTimeout(15)
        app.run()
    case "--probe-flash":
        // Real UI; post the eye's Darwin notification and report whether the indicator showed.
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let del = AppDelegate()
        app.delegate = del
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) {
            CFNotificationCenterPostNotification(CFNotificationCenterGetDarwinNotifyCenter(),
                                                 CFNotificationName("com.haetae.eye.captured" as CFString), nil, nil, true)
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                let label = (del.seenPanel?.contentView?.subviews.first as? NSTextField)?.stringValue ?? ""
                let shown = del.seenPanel?.isVisible ?? false
                DispatchQueue.main.asyncAfter(deadline: .now() + 2.6) {
                    printJSON(["shown": shown, "label": label, "hidden_after": !(del.seenPanel?.isVisible ?? false)])
                    exit(0)
                }
            }
        }
        probeTimeout(15)
        app.run()
    case "--probe-ui", "--probe-click":
        // Real UI. --probe-ui prints frames; --probe-click also clicks once and prints the
        // optimistic and the reconciled state. No TCC-gated API involved.
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let del = AppDelegate()
        app.delegate = del
        let click = args[1] == "--probe-click"
        probeSetup(del)
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) {
            let vf = (NSScreen.screens.first ?? NSScreen.main)!.visibleFrame
            var o: [String: Any] = ["orb": [del.panel.frame.minX, del.panel.frame.minY, del.panel.frame.width, del.panel.frame.height],
                                    "visible": [vf.minX, vf.minY, vf.width, vf.height],
                                    "on_screen": del.panel.isVisible, "level": del.panel.level.rawValue,
                                    "spaces": del.panel.collectionBehavior.contains(.canJoinAllSpaces),
                                    "fullscreen_aux": del.panel.collectionBehavior.contains(.fullScreenAuxiliary),
                                    "state": del.emblem.current.rawValue]
            if !click { printJSON(o); exit(0) }
            del.clicked()
            o["optimistic"] = del.emblem.current.rawValue
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) {
                o["after"] = del.emblem.current.rawValue
                printJSON(o)
                exit(0)
            }
        }
        probeTimeout(15)
        app.run()
    default:
        print("unknown probe"); exit(2)
    }
}

// MARK: - Normal launch: single instance (flock), accessory app (LSUIElement)

let lockDir = HOME + "/.openjarvis/bubble"
try? FileManager.default.createDirectory(atPath: lockDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
let lockFD = open(lockDir + "/bubble.lock", O_RDWR | O_CREAT, 0o600)
if lockFD >= 0 && flock(lockFD, LOCK_EX | LOCK_NB) != 0 {
    elog("another bubble is running; exiting")
    exit(0)
}
signal(SIGPIPE, SIG_IGN)
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
